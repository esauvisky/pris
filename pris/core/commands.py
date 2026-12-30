import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from pris.core import db, restart, users
from pris.core.config import (
    CONVERSATIONS_DIR,
    EFFORTS,
    Config,
    accepted_efforts,
    fetch_models,
    load_prompt,
    model_efforts,
    snap_effort,
)
from pris.core.runtime import (
    RUNS,
    is_running,
    label_images,
    load_event_images,
    rewind_conversation,
    stop_turn,
    wrap_carried,
)
from pris.core.users import Actor

# Matches "/cmd", "/cmd@bot", "/cmd args" without matching filesystem paths like "/root/pris/config.json".
COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@\S+)?(?:\s+(.*))?$", re.DOTALL)

KNOWN_COMMANDS: tuple[tuple[str, str], ...] = (
    ("new", "New session"),
    ("resume", "Find and resume a session"),
    ("stop", "Stop current run"),
    ("retry", "Retry or edit last turn"),
    ("btw", "Ask a side question, not saved"),
    ("fork", "Copy this conversation and prompt the copy"),
    ("model", "Show or switch model"),
    ("effort", "Show or switch effort"),
    ("cron", "List scheduled jobs"),
    ("doctor", "Audit prompts and fix findings"),
    ("status", "Show status"),
    ("restart", "Restart the gateway"),
)
# What a command takes after its name, shown in the web chat's command menu; one that takes nothing is not here.
COMMAND_HINTS: dict[str, str] = {
    "new": "[prompt]",
    "resume": "[search]",
    "retry": "[new text]",
    "btw": "[question]",
    "fork": "[prompt]",
    "model": "[model]",
    "effort": "[level]",
}
ADMIN_COMMANDS: frozenset[str] = frozenset({"model", "effort", "restart", "doctor"})
RESUME_RECENT_SESSIONS = 12
# A /resume search only reads its candidates and asks: it needs little thinking.
RESUME_EFFORT = "low"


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
    # True for /resume: a throwaway turn that searches the earlier sessions; the channel switches to the one picked.
    resume_search: bool = False


@dataclass(frozen=True)
class CommandResult:
    reply: str
    ok: bool = True
    reset_conversation: bool = False
    choices: tuple[Choice, ...] = ()
    # Set by /retry, /new <prompt>, and /resume: channel starts or steers this turn.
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


def _default_model(cfg: Config, source: str, conversation_id: str | None) -> str:
    """The model a conversation's next turn runs on without a /model override: the one a skill set in it, else the
    channel's."""
    skill_model = None if conversation_id is None else db.conversation_model(conversation_id)
    return cfg.models[cfg.channels[source].main.role].model if skill_model is None else skill_model


def _frozen_effort(cfg: Config, source: str, conversation_id: str | None) -> str | None:
    """The effort the decision model's first pick froze for the conversation; None: none applies."""
    if cfg.channels[source].efforts is None or conversation_id is None:
        return None
    return db.conversation_effort(conversation_id)


def _default_effort(cfg: Config, source: str, conversation_id: str | None, accepted: tuple[str, ...]) -> str | None:
    """The effort a conversation's next turn runs on without a /effort override, before snapping to the model's
    `accepted` ones. None: the decision model picks it from that message."""
    channel = cfg.channels[source]
    if channel.efforts is None:
        return channel.main.effort
    frozen = _frozen_effort(cfg, source, conversation_id)
    if frozen is not None:
        return frozen
    # As decision.pick_effort: two or more to choose from are asked, one is taken, none leaves the channel's.
    options = [e for e in channel.efforts if e in accepted]
    if len(options) > 1:
        return None
    return options[0] if options else channel.main.effort


async def model_choices(cfg: Config, *, source: str, chat_key: str, conversation_id: str | None) -> dict:
    """What a model and effort picker shows: what /model and /effort can be set to, the chat's overrides, what the
    conversation's next turn runs on without them, and what its running turn runs on (None: none runs)."""
    st = db.get_chat_state(chat_key)
    model = None if st is None else st["model"]
    effort = None if st is None else st["effort"]
    models = await fetch_models(cfg)
    default_model = _default_model(cfg, source, conversation_id)
    accepted = accepted_efforts(await model_efforts(cfg), default_model if model is None else model)
    running = None
    if conversation_id is not None and is_running(conversation_id):
        profile = RUNS[conversation_id].turn.profile
        running = {"model": profile.model, "effort": profile.effort}
    return {
        # /model also takes an id the gateway does not list; the chat's own one stays on the list.
        "models": models if model is None or model in models else [*models, model],
        "efforts": [{"value": e, "runs_as": e if e in accepted else snap_effort(e, accepted)} for e in EFFORTS],
        "model": {
            "override": model,
            "default": default_model,
            "from_skill": conversation_id is not None and db.conversation_model(conversation_id) is not None,
        },
        "effort": {
            "override": effort,
            "default": _default_effort(cfg, source, conversation_id, accepted),
            "frozen": _frozen_effort(cfg, source, conversation_id) is not None,
        },
        "running": running,
    }


async def active_model(cfg: Config, *, source: str, chat_key: str, conversation_id: str | None) -> dict:
    """What the web chat's header shows. used: the model and effort of the conversation's last or running turn (None:
    it has had none). next: what a new turn would run on, None when that is what `used` ran on; its effort is None
    while the decision model picks it from the message."""
    st = db.get_chat_state(chat_key)
    model = None if st is None else st["model"]
    effort = None if st is None else st["effort"]
    if model is None:
        model = _default_model(cfg, source, conversation_id)
    accepted = accepted_efforts(await model_efforts(cfg), model)
    if effort is None:
        effort = _default_effort(cfg, source, conversation_id, accepted)
    if effort is not None:
        effort = snap_effort(effort, accepted)
    upcoming = {"model": model, "effort": effort}
    running = conversation_id is not None and is_running(conversation_id)
    last = None if conversation_id is None else db.turn_profile(conversation_id)
    if last is None:
        return {"used": None, "next": upcoming, "running": running}
    # Compared by what was asked for: the API's name for it (served_model) can differ from the one set.
    if model == last["model"] and effort in (None, last["effort"]):
        upcoming = None
    served = last["model"] if last["served_model"] is None else last["served_model"]
    return {"used": {"model": served, "effort": last["effort"]}, "next": upcoming, "running": running}


async def execute_command(
    cfg: Config,
    cmd: str,
    args: str,
    *,
    source: str,
    chat_key: str,
    active_conversation_id: str | None,
    actor: Actor,
) -> CommandResult:
    """Executes a slash command shared across integrations (Telegram, Web UI, etc.). `source` is the channel it
    was typed in, whose main role and effort a chat without an override runs on."""
    channel = cfg.channels[source]
    default_model = cfg.models[channel.main.role].model
    default_effort = channel.main.effort

    # A command this person may not run is refused before it does anything. A /model or /effort override
    # stored while the person was an admin keeps applying.
    allowed = {name for name, _ in commands_for(actor)}
    if cmd not in allowed and any(cmd == name for name, _ in KNOWN_COMMANDS):
        return CommandResult(reply="not allowed.", ok=False)

    # The web chat and Telegram answer it beside the conversation (runtime.side_question) and never send it here.
    if cmd == "btw":
        return CommandResult(reply="/btw is not sent as a message.", ok=False)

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

    if cmd == "doctor":
        # Its own session, like /new <prompt>: the report and the fix questions stay out of the current chat.
        return CommandResult(
            reply="",
            turn=CommandTurn(
                conversation_id=str(uuid.uuid4()),
                prompt=load_prompt("doctor"),
                images=[],
                user_event={"type": "user", "text": "/doctor", "images": [], "files": [], "at": time.time()},
                new_session=True,
            ),
        )

    if cmd == "resume":
        query = _strip_prompt_quotes(args)
        recent = db.list_conversations(limit=RESUME_RECENT_SESSIONS, user_id=actor.user_id)
        sessions = "\n".join(
            f"- {c['id']} | {c['title']} | {datetime.fromtimestamp(c['last_activity_at'], tz=cfg.timezone).strftime('%d/%m %H:%M')}"
            for c in recent
        )
        prompt = load_prompt(
            "resume-search",
            query=query,
            query_or_none=query if query else "(none: offer the most recent sessions)",
            sessions=sessions if sessions else "(none)",
        )
        text = f"/resume {query}".rstrip()
        return CommandResult(
            reply="",
            turn=CommandTurn(
                conversation_id=str(uuid.uuid4()),
                prompt=prompt,
                images=[],
                user_event={"type": "user", "text": text, "images": [], "files": [], "at": time.time()},
                resume_search=True,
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
        if "image_numbers" in ev:
            user_event["image_numbers"] = ev["image_numbers"]
            if new_text is not None:
                prompt = label_images(prompt, user_event)
        if "fork" in ev:
            user_event["fork"] = True
        if "btw" in ev:
            user_event["btw"] = ev["btw"]
        if rewound.unanswered:
            user_event["unanswered"] = rewound.unanswered
        if new_text is not None:
            prompt = wrap_carried(prompt, user_event)
        # A message sent again keeps its stored prompt, which may not yet tell a fresh session what went unanswered.
        elif rewound.unanswered and "unanswered" not in ev:
            prompt = load_prompt("unanswered", earlier=rewound.unanswered, text=prompt)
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
            # chat_state.model is NULL until /model sets it; such a chat follows its channel's main role.
            no_override = st is None or st["model"] is None
            cur = default_model if no_override else st["model"]
            choices = tuple(
                Choice(("✓ " if not no_override and m == cur else "") + m, f"/model {m}")
                for m in models
            ) + (Choice(("✓ " if no_override else "") + "default", "/model default"),)
            return CommandResult(reply=f"model: {cur}", choices=choices)
        if args.lower() == "default":
            db.clear_chat_override(chat_key, "model")
            return CommandResult(reply=f"model: {_default_model(cfg, source, active_conversation_id)} (default)")
        db.set_chat_state(chat_key, model=args)
        # The proxy can serve ids omitted from /v1/models, so an unlisted id is stored and the user is notified.
        if args in models:
            return CommandResult(reply=f"model: {args}")
        return CommandResult(
            reply=f"model: {args}\n(not in proxy list; if invalid, next turn will return an error)"
        )

    if cmd == "effort":
        st = db.get_chat_state(chat_key)
        # An effort the chat's model does not accept runs as the nearest one above: the pills and replies say so.
        no_model = st is None or st["model"] is None
        model = _default_model(cfg, source, active_conversation_id) if no_model else st["model"]
        accepted = accepted_efforts(await model_efforts(cfg), model)

        def runs_as(e: str) -> str:
            return e if e in accepted else f"{e} → {snap_effort(e, accepted)}"

        if not args:
            # chat_state.effort is NULL until /effort sets it; such a chat follows its channel's.
            no_override = st is None or st["effort"] is None
            cur = default_effort if no_override else st["effort"]
            choices = tuple(
                Choice(("✓ " if not no_override and e == cur else "") + runs_as(e), f"/effort {e}")
                for e in EFFORTS
            ) + (Choice(("✓ " if no_override else "") + "default", "/effort default"),)
            return CommandResult(reply=f"effort: {runs_as(cur)} on {model}", choices=choices)
        value = args.lower()
        # The level after the chat's own, asked for in one message: the web chat's Alt+T.
        if value == "next":
            now = None if st is None else st["effort"]
            if now is None:
                now = _default_effort(cfg, source, active_conversation_id, accepted)
            # Still None: the decision model picks from the message, and the steps start at the first level.
            value = EFFORTS[0 if now is None else (EFFORTS.index(now) + 1) % len(EFFORTS)]
        if value == "default":
            db.clear_chat_override(chat_key, "effort")
            effort = _default_effort(cfg, source, active_conversation_id, accepted)
            shown = "picked from the next message" if effort is None else runs_as(effort)
            return CommandResult(reply=f"effort: {shown} on {model} (default)")
        if value not in EFFORTS:
            return CommandResult(
                reply=f"unknown effort: {args}\navailable: {', '.join(EFFORTS)}",
                ok=False,
            )
        db.set_chat_state(chat_key, effort=value)
        return CommandResult(reply=f"effort: {runs_as(value)} on {model}")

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
            job_skills = ", ".join(j["skills"]) if j["skills"] else "none"
            lines.append(
                f"[{flag}] {j['id']} | {j['name']} ({j['kind']}: {sched}) next: {nxt} | last: {last}"
                f" | target: {j['deliver_chat_id']} | model: {model} | owner: {owner} | skills: {job_skills}"
            )
        return CommandResult(reply="\n".join(lines))

    if cmd == "status":
        st = db.get_chat_state(chat_key)
        cur_model = default_model if st is None or st["model"] is None else st["model"]
        cur_effort = default_effort if st is None or st["effort"] is None else st["effort"]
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
