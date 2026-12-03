import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from pris import db
from pris.config import Config
from pris.runtime import is_running, stop_turn

TZ = ZoneInfo("America/Sao_Paulo")

# Matches "/cmd", "/cmd@bot", "/cmd args" without matching filesystem paths like "/root/pris/config.json".
COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@\S+)?(?:\s+(.*))?$", re.DOTALL)

KNOWN_COMMANDS: tuple[tuple[str, str], ...] = (
    ("new", "Nova sessão"),
    ("stop", "Parar execução atual"),
    ("model", "Ver ou trocar modelo"),
    ("mode", "Trocar modo (grupo de modelos)"),
    ("cron", "Listar agendamentos"),
    ("status", "Status da Pris"),
)

# Short aliases for the proxy's LiteLLM model groups. A bare name ("quality-first") maps to the group id;
# a full id ("groups/uncensored" or a concrete model) passes through unchanged.
MODE_ALIASES: dict[str, str] = {
    "quality-first": "groups/quality-first",
    "speed-first": "groups/speed-first",
    "heavy-thinkers": "groups/heavy-thinkers",
    "helpers": "groups/helpers",
    "uncensored": "groups/uncensored",
    "quality": "groups/quality-first",
    "speed": "groups/speed-first",
    "heavy": "groups/heavy-thinkers",
}


@dataclass(frozen=True)
class CommandResult:
    reply: str
    ok: bool = True
    reset_conversation: bool = False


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
    if cmd == "new":
        if active_conversation_id is not None:
            await stop_turn(active_conversation_id)
        db.set_chat_state(chat_key, clear_conversation=True)
        return CommandResult(reply="nova sessão.", reset_conversation=True)

    if cmd == "stop":
        if active_conversation_id is None or not await stop_turn(active_conversation_id):
            return CommandResult(reply="nada rodando.")
        return CommandResult(reply="parado.")

    if cmd == "mode":
        st = db.get_chat_state(chat_key)
        cur = cfg.default_model if st is None or st["model"] is None else st["model"]
        if not args:
            aliases = "\n".join(f"- {a} -> {g}" for a, g in MODE_ALIASES.items())
            return CommandResult(reply=f"atual: {cur}\n\nmodos:\n{aliases}\n\nuso: /mode <modo|id>")
        chosen = MODE_ALIASES.get(args, args)
        db.set_chat_state(chat_key, model=chosen)
        if chosen == args:
            return CommandResult(reply=f"modo: {chosen}")
        return CommandResult(reply=f"modo: {args} -> {chosen}")

    if cmd == "model":
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{cfg.cpa_base_url}/v1/models",
                headers={"Authorization": f"Bearer {cfg.cpa_api_key}"},
            )
        r.raise_for_status()
        models = [m["id"] for m in r.json()["data"]]
        if not args:
            st = db.get_chat_state(chat_key)
            # chat_state.model is NULL until /model sets it; such a chat follows the config default.
            cur = cfg.default_model if st is None or st["model"] is None else st["model"]
            listing = "\n".join(f"- {m}" for m in models)
            return CommandResult(reply=f"atual: {cur}\n\ndisponíveis:\n{listing}\n\nuso: /model <id>")
        db.set_chat_state(chat_key, model=args)
        # The proxy serves ids that its /v1/models leaves out (claude-haiku-5-5 is one), so the listing
        # cannot reject an id: an unlisted one is stored and the user is told.
        if args in models:
            return CommandResult(reply=f"modelo: {args}")
        return CommandResult(
            reply=f"modelo: {args}\n(não está na lista do proxy: se ele não existir, o próximo turno responde com o erro)"
        )

    if cmd == "cron":
        jobs = db.list_cron_jobs()
        if not jobs:
            return CommandResult(reply="nenhum cron.")
        lines = []
        for j in jobs:
            flag = "ON" if j["enabled"] else "OFF"
            sched = j["run_at"] if j["kind"] == "once" else j["schedule_expr"]
            nxt = "-" if j["next_run_at"] is None else datetime.fromtimestamp(j["next_run_at"], tz=TZ).strftime("%d/%m %H:%M")
            last = "-" if j["last_status"] is None else j["last_status"]
            model = "padrão" if j["model"] is None else j["model"]
            lines.append(
                f"[{flag}] {j['id']} | {j['name']} ({j['kind']}: {sched}) próx: {nxt} | último: {last}"
                f" | alvo: {j['deliver_chat_id']} | modelo: {model}"
            )
        return CommandResult(reply="\n".join(lines))

    if cmd == "status":
        st = db.get_chat_state(chat_key)
        cur_model = cfg.default_model if st is None or st["model"] is None else st["model"]
        running = active_conversation_id is not None and is_running(active_conversation_id)
        sess_label = "(nova)" if active_conversation_id is None else active_conversation_id
        return CommandResult(reply=f"pris online\nmodelo: {cur_model}\nsessão: {sess_label}\nrodando: {running}")

    available = ", ".join(f"/{name}" for name, _ in KNOWN_COMMANDS)
    return CommandResult(
        reply=f"erro: comando /{cmd} não existe.\ncomandos disponíveis: {available}",
        ok=False,
    )
