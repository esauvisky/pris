import asyncio
import contextlib
import hmac
import json
import logging
import time
import uuid

from aiogram import Bot
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from pris.channels.telegram.format import send_admin_notices, send_answer
from pris.core import db, decision, status, users
from pris.core.config import Config, load_config
from pris.core.runtime import Started, collect_turn_output, start_or_steer

log = logging.getLogger("pris.webhook")


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    status.set_channel_state("webhook", "up")
    try:
        yield
    finally:
        status.set_channel_state("webhook", "down")


webhook_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
# asyncio keeps only weak references to tasks: a delivery must stay referenced until it finishes.
_tasks: set[asyncio.Task] = set()
_bot: Bot | None = None


def set_bot(bot: Bot | None) -> None:
    global _bot
    _bot = bot


async def _deliver(cfg: Config, started: Started, announce_to_telegram: bool) -> None:
    out = await collect_turn_output(started)
    # Telegram is optional by design: notices and replies go to the admins' DMs only when it is configured.
    if cfg.telegram is None:
        return
    if _bot is None:
        raise RuntimeError("webhook channel has no Telegram bot")
    if out.notices:
        await send_admin_notices(_bot, out.notices)
    if not announce_to_telegram:
        return
    # A turn ended by a stop or by shutdown has no answer to send.
    if out.error is None and out.interrupted:
        log.warning("Webhook turn interrupted: nothing to deliver")
        return
    owner = users.get_user(db.get_conversation(started.conversation_id)["user_id"])
    for chat_id in users.admin_telegram_ids():
        await send_answer(_bot, chat_id, None, out.text if out.error is None else f"Error: {out.error}")
        # Only an owner the answer went to has it on Telegram.
        if str(chat_id) == owner.telegram_id:
            db.mark_read(started.conversation_id)


def _log_failure(task: asyncio.Task) -> None:
    # Cancelled is a real end state: shutdown cancels a delivery still pending.
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Webhook delivery failed", exc_info=exc)


@webhook_app.get("/healthz")
def webhook_healthz() -> dict:
    return {"ok": True}


@webhook_app.post("/hook/{name}")
async def webhook_post(name: str, request: Request, authorization: str | None = Header(default=None)):
    cfg = load_config()
    if cfg.webhook is None:
        raise RuntimeError("webhook is not configured")
    hook = cfg.webhook.hooks.get(name)
    # An unknown name compares against an empty token and fails like a wrong token. Bytes, because
    # compare_digest raises on a non-ASCII str.
    expected = "" if hook is None else hook.token
    token = "" if authorization is None else authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token.encode(), expected.encode()) or hook is None:
        raise HTTPException(401, "invalid token")
    try:
        parsed = json.loads(await request.body())
    except ValueError:
        raise HTTPException(400, "body must be valid JSON")
    prompt = hook.prompt_template.replace("{{body}}", json.dumps(parsed, ensure_ascii=False))
    # The hook names an account; it is looked up now, so a rename or a delete shows here.
    user = users.user_by_name(hook.user)
    if user is None:
        raise RuntimeError(f"webhook hook {name!r} names unknown user {hook.user!r}")
    conv_id = str(uuid.uuid4())
    # A webhook has no /model or /effort: only the channel's options choose.
    effort = await decision.turn_effort(cfg, "webhook", None, prompt, model=None, effort=None)
    started = await start_or_steer(
        cfg,
        conv_id,
        source="webhook",
        # The reply goes to the admins' DMs: an admin's own hook is not notified twice.
        told_in_telegram=(
            hook.announce_to_telegram and cfg.telegram is not None and user.is_admin and user.telegram_id is not None
        ),
        actor=users.actor_for_user(user),
        prompt=prompt,
        images=[],
        user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
        model=None,
        effort=effort,
        title=f"hook {name}",
    )
    task = asyncio.create_task(_deliver(cfg, started, hook.announce_to_telegram))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    task.add_done_callback(_log_failure)
    return JSONResponse({"conversation_id": conv_id}, status_code=202)
