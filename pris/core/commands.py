import re
from dataclasses import dataclass
from datetime import datetime

import httpx

from pris.core import db
from pris.core.config import EFFORTS, Config
from pris.core.runtime import is_running, stop_turn

# Matches "/cmd", "/cmd@bot", "/cmd args" without matching filesystem paths like "/root/pris/config.json".
COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@\S+)?(?:\s+(.*))?$", re.DOTALL)

KNOWN_COMMANDS: tuple[tuple[str, str], ...] = (
    ("new", "New session"),
    ("stop", "Stop current run"),
    ("model", "Show or switch model"),
    ("effort", "Show or switch effort"),
    ("cron", "List scheduled jobs"),
    ("status", "Show status"),
)


@dataclass(frozen=True)
class Choice:
    label: str
    command: str


@dataclass(frozen=True)
class CommandResult:
    reply: str
    ok: bool = True
    reset_conversation: bool = False
    choices: tuple[Choice, ...] = ()


def parse_command(text: str) -> tuple[str, str] | None:
    """Returns (command_name_lower, args) when `text` is a slash command, else None."""
    m = COMMAND_RE.match(text.strip())
    if m is None:
        return None
    name = m.group(1).lower()
    args = "" if m.group(2) is None else m.group(2).strip()
    return name, args


async def execute_command(
    cfg: Config,
    cmd: str,
    args: str,
    *,
    chat_key: str,
    active_conversation_id: str | None,
) -> CommandResult:
    """Executes a slash command shared across integrations (Telegram, Web UI, etc.)."""
    # Slash commands exist only on web and Telegram, and both run the chat agent.
    profile = cfg.agents["chat"]

    if cmd == "new":
        if active_conversation_id is not None:
            await stop_turn(active_conversation_id)
        db.set_chat_state(chat_key, clear_conversation=True)
        return CommandResult(reply="new session.", reset_conversation=True)

    if cmd == "stop":
        if active_conversation_id is None or not await stop_turn(active_conversation_id):
            return CommandResult(reply="nothing running.")
        return CommandResult(reply="stopped.")

    if cmd == "model":
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{cfg.llm.base_url}/v1/models",
                headers={"Authorization": f"Bearer {cfg.llm.api_key}"},
            )
        r.raise_for_status()
        models = [m["id"] for m in r.json()["data"]]
        if not args:
            st = db.get_chat_state(chat_key)
            # chat_state.model is NULL until /model sets it; such a chat follows the chat profile.
            cur = profile.model if st is None or st["model"] is None else st["model"]
            choices = tuple(
                Choice(("✓ " if m == cur else "") + m, f"/model {m}")
                for m in models
            )
            return CommandResult(reply=f"model: {cur}", choices=choices)
        db.set_chat_state(chat_key, model=args)
        # The proxy can serve ids omitted from /v1/models, so an unlisted id is stored and the user is notified.
        if args in models:
            return CommandResult(reply=f"model: {args}")
        return CommandResult(
            reply=f"model: {args}\n(not in proxy list; if invalid, next turn will return an error)"
        )

    if cmd == "effort":
        if not args:
            st = db.get_chat_state(chat_key)
            # chat_state.effort is NULL until /effort sets it; such a chat follows the chat profile.
            cur = profile.effort if st is None or st["effort"] is None else st["effort"]
            choices = tuple(
                Choice(("✓ " if e == cur else "") + e, f"/effort {e}")
                for e in EFFORTS
            )
            return CommandResult(reply=f"effort: {cur}", choices=choices)
        value = args.lower()
        if value not in EFFORTS:
            return CommandResult(
                reply=f"unknown effort: {args}\navailable: {', '.join(EFFORTS)}",
                ok=False,
            )
        db.set_chat_state(chat_key, effort=value)
        return CommandResult(reply=f"effort: {value}")

    if cmd == "cron":
        jobs = db.list_cron_jobs()
        if not jobs:
            return CommandResult(reply="no scheduled jobs.")
        lines = []
        for j in jobs:
            flag = "ON" if j["enabled"] else "OFF"
            sched = j["run_at"] if j["kind"] == "once" else j["schedule_expr"]
            nxt = (
                "-"
                if j["next_run_at"] is None
                else datetime.fromtimestamp(j["next_run_at"], tz=cfg.timezone).strftime("%Y-%m-%d %H:%M")
            )
            last = "-" if j["last_status"] is None else j["last_status"]
            model = "default" if j["model"] is None else j["model"]
            lines.append(
                f"[{flag}] {j['id']} | {j['name']} ({j['kind']}: {sched}) next: {nxt} | last: {last}"
                f" | target: {j['deliver_chat_id']} | model: {model}"
            )
        return CommandResult(reply="\n".join(lines))

    if cmd == "status":
        st = db.get_chat_state(chat_key)
        cur_model = profile.model if st is None or st["model"] is None else st["model"]
        cur_effort = profile.effort if st is None or st["effort"] is None else st["effort"]
        running = active_conversation_id is not None and is_running(active_conversation_id)
        sess_label = "(new)" if active_conversation_id is None else active_conversation_id
        return CommandResult(
            reply=f"online\nmodel: {cur_model}\neffort: {cur_effort}\nsession: {sess_label}\nrunning: {running}"
        )

    available = ", ".join(f"/{name}" for name, _ in KNOWN_COMMANDS)
    return CommandResult(
        reply=f"unknown command: /{cmd}\navailable: {available}",
        ok=False,
    )
