import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from pris.core import db, restart, users
from pris.core.config import CONVERSATIONS_DIR, EFFORTS, Config, fetch_models, load_prompt
from pris.core.runtime import RUNS, is_running, load_event_images, rewind_conversation, stop_turn
from pris.core.users import Actor

# Matches "/cmd", "/cmd@bot", "/cmd args" without matching filesystem paths like "/root/pris/config.json".
COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@\S+)?(?:\s+(.*))?$", re.DOTALL)

KNOWN_COMMANDS: tuple[tuple[str, str], ...] = (
    ("new", "New session"),
    ("resume", "Resume a session"),
    ("stop", "Stop current run"),
    ("retry", "Retry or edit last turn"),
    ("model", "Show or switch model"),
    ("effort", "Show or switch effort"),
    ("cron", "List scheduled jobs"),
    ("status", "Show status"),
    ("restart", "Restart the gateway"),
)
ADMIN_COMMANDS: frozenset[str] = frozenset({"model", "effort", "restart"})


def _strip_prompt_quotes(text: str) -> str:
    """Strips one pair of outer double quotes when the whole argument is a quoted prompt, leaving inner quotes alone."""
    s = text.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"' and '"' not in s[1:-1]:
        return s[1:-1].strip()
    return s


@dataclass(frozen=True)
class Choice:
    label: str
    command: str


@dataclass(frozen=True)
class CommandTurn:
    conversation_id: str
    prompt: str
    images: list[dict]
    user_event: dict  # fresh {"type": "user", "text", "images", "files", "at"}
    undone: bool = False  # True for /retry (web UI removes the replaced turn)
    edited: bool = False  # True for /retry <new text> (prompt text was replaced)
    new_session: bool = False  # True for /new <prompt>
    switched_session: bool = False  # True for /resume <#> <prompt> targeting another session


@dataclass(frozen=True)
class CommandResult:
    reply: str
    ok: bool = True
    reset_conversation: bool = False
    # Set by /resume <#> without a prompt: the chat switches to this conversation.
    conversation_id: str | None = None
    choices: tuple[Choice, ...] = ()
    # Set by /retry, /new <prompt>, and /resume <#> <prompt>: channel starts or steers this turn.
    turn: CommandTurn | None = None


def parse_command(text: str) -> tuple[str, str] | None:
    """Returns (command_name_lower, args) when `text` is a slash command, else None."""
    m = COMMAND_RE.match(text.strip())
    if m is None:
        return None
    name = m.group(1).lower()
    args = "" if m.group(2) is None else m.group(2).strip()
    return name, args


def commands_for(actor: Actor) -> tuple[tuple[str, str], ...]:
    """The slash commands this person may run: for the command menu, the "available" list and the lock."""
    if actor.is_admin:
        return KNOWN_COMMANDS
    return tuple((name, description) for name, description in KNOWN_COMMANDS if name not in ADMIN_COMMANDS)


async def execute_command(
    cfg: Config,
    cmd: str,
    args: str,
    *,
    chat_key: str,
    active_conversation_id: str | None,
    actor: Actor,
) -> CommandResult:
    """Executes a slash command shared across integrations (Telegram, Web UI, etc.)."""
    # Slash commands exist only on web and Telegram, and both run the chat agent.
    profile = cfg.agents["chat"]

    # A command this person may not run is refused before it does anything. A /model or /effort override
    # stored while the person was an admin keeps applying.
    allowed = {name for name, _ in commands_for(actor)}
    if cmd not in allowed and any(cmd == name for name, _ in KNOWN_COMMANDS):
        return CommandResult(reply="not allowed.", ok=False)

    if cmd == "new":
        prompt = _strip_prompt_quotes(args)
        if not prompt:
            # Running sessions keep running and stay selectable via /resume or by replying to them.
            db.set_chat_state(chat_key, clear_conversation=True)
            return CommandResult(reply="new session.", reset_conversation=True)
        conversation_id = str(uuid.uuid4())
        return CommandResult(
            reply="",
            turn=CommandTurn(
                conversation_id=conversation_id,
                prompt=prompt,
                images=[],
                user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
                new_session=True,
            ),
        )

    if cmd == "resume":
        if not args:
            sessions = db.recent_chat_sessions(chat_key, limit=10)
            if not sessions:
                return CommandResult(reply="no sessions to resume.")
            choices = tuple(
                Choice(
                    ("✓ " if s["conversation_id"] == active_conversation_id else "")
                    + ("● " if is_running(s["conversation_id"]) else "")
                    + f"#{s['seq']} · {s['title'][:36]}",
                    f"/resume {s['seq']}",
                )
                for s in sessions
            )
            return CommandResult(reply="sessions:", choices=choices)
        match = re.fullmatch(r"#?(\d+)(?:\s+(.*))?", args, re.DOTALL)
        if match is None or int(match.group(1)) < 1:
            return CommandResult(reply="usage: /resume <number> [prompt]", ok=False)
        seq = int(match.group(1))
        prompt = _strip_prompt_quotes("" if match.group(2) is None else match.group(2))
        row = db.chat_session_by_number(chat_key, seq)
        if row is None:
            return CommandResult(reply=f"session {seq} not found.", ok=False)
        target_id = row["conversation_id"]
        db.set_chat_state(chat_key, active_conversation_id=target_id)
        if not prompt:
            return CommandResult(
                reply=f"resumed session {seq}: {row['title']}",
                conversation_id=target_id,
            )
        return CommandResult(
            reply="",
            turn=CommandTurn(
                conversation_id=target_id,
                prompt=prompt,
                images=[],
                user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
                switched_session=target_id != active_conversation_id,
            ),
        )

    if cmd == "stop":
        if active_conversation_id is None or not await stop_turn(active_conversation_id):
            return CommandResult(reply="nothing running.")
        return CommandResult(reply="stopped.")

    if cmd == "retry":
        if active_conversation_id is None:
            return CommandResult(reply="nothing to retry.", ok=False)
        new_text = _strip_prompt_quotes(args) if args else None
        if args and not new_text:
            return CommandResult(reply="prompt must not be empty.", ok=False)
        try:
            rewound = rewind_conversation(active_conversation_id)
        except RuntimeError:
            return CommandResult(reply="cannot retry while a turn is running; /stop first.", ok=False)
        except ValueError as e:
            return CommandResult(reply=f"cannot retry: {e}.", ok=False)

        ev = rewound.user_event
        images = load_event_images(active_conversation_id, ev["images"])
        files = list(ev["files"])
        if new_text is None:
            text = ev["text"]
            # "prompt" is stored only when wrapped differently from "text".
            prompt = ev["prompt"] if "prompt" in ev else ev["text"]
        else:
            text = new_text
            prompt = new_text
            if files:
                uploads_dir = CONVERSATIONS_DIR / active_conversation_id / "uploads"
                prompt = load_prompt(
                    "attached-files",
                    text=prompt,
                    files="\n".join(
                        load_prompt("attached-file", path=str(uploads_dir / f["stored"]), name=f["name"]) for f in files
                    ),
                )
            if rewound.is_first_turn:
                db.set_conversation_title(active_conversation_id, text[:120])

        user_event: dict = {
            "type": "user",
            "text": text,
            "images": list(ev["images"]),
            "files": files,
            "at": time.time(),
        }
        if new_text is None and "tg_message_id" in ev:
            user_event["tg_message_id"] = ev["tg_message_id"]
        # A Telegram prompt that replied to something keeps that quote.
        if "quoted" in ev:
            user_event["quoted"] = ev["quoted"]

        return CommandResult(
            reply=rewound.note,
            turn=CommandTurn(
                conversation_id=active_conversation_id,
                prompt=prompt,
                images=images,
                user_event=user_event,
                undone=True,
                edited=new_text is not None,
            ),
        )

    if cmd == "model":
        models = await fetch_models(cfg)
        if not args:
            st = db.get_chat_state(chat_key)
            # chat_state.model is NULL until /model sets it; such a chat follows the chat profile.
            no_override = st is None or st["model"] is None
            cur = profile.model if no_override else st["model"]
            choices = tuple(
                Choice(("✓ " if not no_override and m == cur else "") + m, f"/model {m}")
                for m in models
            ) + (Choice(("✓ " if no_override else "") + "default", "/model default"),)
            return CommandResult(reply=f"model: {cur}", choices=choices)
        if args.lower() == "default":
            db.clear_chat_override(chat_key, "model")
            return CommandResult(reply=f"model: {profile.model} (default)")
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
            no_override = st is None or st["effort"] is None
            cur = profile.effort if no_override else st["effort"]
            choices = tuple(
                Choice(("✓ " if not no_override and e == cur else "") + e, f"/effort {e}")
                for e in EFFORTS
            ) + (Choice(("✓ " if no_override else "") + "default", "/effort default"),)
            return CommandResult(reply=f"effort: {cur}", choices=choices)
        value = args.lower()
        if value == "default":
            db.clear_chat_override(chat_key, "effort")
            return CommandResult(reply=f"effort: {profile.effort} (default)")
        if value not in EFFORTS:
            return CommandResult(
                reply=f"unknown effort: {args}\navailable: {', '.join(EFFORTS)}",
                ok=False,
            )
        db.set_chat_state(chat_key, effort=value)
        return CommandResult(reply=f"effort: {value}")

    if cmd == "cron":
        # An admin sees every job, anybody else their own.
        jobs = db.list_cron_jobs(None if actor.is_admin else actor.user_id)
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
            owner = "none" if j["owner_user_id"] is None else users.display_name(j["owner_user_id"])
            lines.append(
                f"[{flag}] {j['id']} | {j['name']} ({j['kind']}: {sched}) next: {nxt} | last: {last}"
                f" | target: {j['deliver_chat_id']} | model: {model} | owner: {owner}"
            )
        return CommandResult(reply="\n".join(lines))

    if cmd == "status":
        st = db.get_chat_state(chat_key)
        cur_model = profile.model if st is None or st["model"] is None else st["model"]
        cur_effort = profile.effort if st is None or st["effort"] is None else st["effort"]
        running = active_conversation_id is not None and is_running(active_conversation_id)
        if active_conversation_id is None:
            sess_label = "(new)"
        else:
            seq = db.chat_session_number(active_conversation_id)
            sess_label = f"#{seq} ({active_conversation_id})" if seq is not None else active_conversation_id
        reply = f"online\nmodel: {cur_model}\neffort: {cur_effort}\nsession: {sess_label}\nrunning: {running}"
        req = restart.load_request()
        if req is not None:
            reply += f"\nrestart: {req.status}"
        return CommandResult(reply=reply)

    if cmd == "restart":
        busy = bool(RUNS)
        try:
            restart.request_restart(
                requested_by=actor.name,
                conversation_id=None,
                continue_prompt=None,
            )
        except FileExistsError:
            return CommandResult(reply="restart already pending.", ok=False)
        return CommandResult(reply="restarting when idle." if busy else "restarting now.")

    available = ", ".join(f"/{name}" for name, _ in commands_for(actor))
    return CommandResult(
        reply=f"unknown command: /{cmd}\navailable: {available}",
        ok=False,
    )
