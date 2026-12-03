import asyncio
import contextlib
import hmac
import json
import logging
import re
import time
import uuid

import httpx
from aiogram import Bot
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from pris.channels.telegram.format import send_brain_notice
from pris.core import db, status
from pris.core.config import Config, VoiceAnnounceConfig, load_config, load_prompt
from pris.core.runtime import Started, TurnOutput, collect_turn_output, is_running, start_or_steer

log = logging.getLogger("pris.voice")

_MD_STRIP = re.compile(r"[*#`_~>|]")


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    status.set_channel_state("voice", "up")
    try:
        yield
    finally:
        status.set_channel_state("voice", "down")


voice_app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    max_body_size=64 * 1024 * 1024,
    lifespan=_lifespan,
)
_voice_lock = asyncio.Lock()
# asyncio keeps only weak references to tasks: a late answer must stay referenced until it is announced.
_late_answers: set[asyncio.Task] = set()
_bot: Bot | None = None


def set_bot(bot: Bot | None) -> None:
    global _bot
    _bot = bot


async def _collect_and_notify(cfg: Config, started: Started) -> TurnOutput:
    out = await collect_turn_output(started)
    # Telegram is optional by design: voice diff notices are sent only when Telegram is configured.
    if out.brain and cfg.telegram is not None:
        if _bot is None:
            raise RuntimeError("voice channel has no Telegram bot for brain diff notices")
        admin_id = cfg.admin_telegram_id()
        for ev in out.brain:
            await send_brain_notice(_bot, admin_id, None, ev)
    return out


def _spoken(out: TurnOutput) -> str:
    """What the speaker says for a finished turn: its final answer, or its failure, without markdown."""
    return _MD_STRIP.sub("", out.text if out.error is None else f"Error: {out.error}").strip()


def _substitute_message(obj, message: str):
    if isinstance(obj, str):
        return obj.replace("{{message}}", message)
    if isinstance(obj, list):
        return [_substitute_message(item, message) for item in obj]
    if isinstance(obj, dict):
        return {k: _substitute_message(v, message) for k, v in obj.items()}
    return obj


def _check_voice_auth(authorization: str | None) -> Config:
    cfg = load_config()
    if cfg.voice is None:
        raise RuntimeError("voice is not configured")
    key = cfg.voice.api_key
    if not key:
        raise RuntimeError("voice.api_key is empty: the voice API is not served without a key")
    # A request without the header is a real state and gets the 401. Bytes, because compare_digest
    # raises on a non-ASCII str and header bytes above 0x7f arrive decoded as latin-1.
    token = "" if authorization is None else authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token.encode(), key.encode()):
        raise HTTPException(401, "invalid api key")
    return cfg


async def _announce_when_done(
    collecting: asyncio.Task[TurnOutput],
    announce: VoiceAnnounceConfig,
) -> None:
    out = await collecting
    # A turn ended by a stop or by shutdown has no answer to speak.
    if out.error is None and out.interrupted:
        log.warning("Voice turn interrupted: nothing to announce")
        return
    payload = _substitute_message(announce.body, _spoken(out))
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(announce.url, headers=announce.headers, json=payload)
    r.raise_for_status()


def _log_late_failure(task: asyncio.Task) -> None:
    # Cancelled is a real end state: the loop cancels a late answer still pending when the process exits.
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Late voice answer failed", exc_info=exc)


@voice_app.get("/healthz")
def voice_healthz() -> dict:
    return {"ok": True}


@voice_app.get("/v1/models")
def voice_models(authorization: str | None = Header(default=None)) -> dict:
    _check_voice_auth(authorization)
    return {"object": "list", "data": [{"id": "pris", "object": "model"}]}


@voice_app.post("/v1/chat/completions")
async def voice_completions(request: Request, authorization: str | None = Header(default=None)):
    cfg = _check_voice_auth(authorization)
    voice_cfg = cfg.voice
    body = await request.json()
    user_text = ""
    for m in reversed(body["messages"]):
        if m["role"] == "user":
            c = m["content"]
            # OpenAI message content is a string or a list of typed parts.
            user_text = " ".join(p["text"] for p in c if p["type"] == "text") if isinstance(c, list) else c
            break
    user_text = user_text.strip()
    if not user_text:
        raise HTTPException(400, "no user message")

    # "stream" is optional in the OpenAI API and defaults to false. The model is only echoed back:
    # the turn runs on the voice agent profile.
    stream_mode = bool(body["stream"]) if "stream" in body else False
    req_model = body["model"]

    # The lock covers only picking the conversation and starting the turn, so two requests cannot both
    # start in the same session; the wait for the answer happens outside it.
    async with _voice_lock:
        st = db.get_chat_state("voice")  # None until the first voice request
        conv_id = None if st is None else st["active_conversation_id"]
        # A request that arrives while a late answer is still being worked on gets its own conversation and
        # leaves the session pointer alone, so follow-ups after the announcement still have the research.
        busy = conv_id is not None and is_running(conv_id)
        if conv_id is None or busy or time.time() - db.get_conversation(conv_id)["last_activity_at"] > 1200:
            conv_id = str(uuid.uuid4())

        started = await start_or_steer(
            cfg,
            conv_id,
            source="voice",
            user_name="voice",
            # Voice is a system channel authenticated by API key and runs with full access.
            full_access=True,
            prompt=f"{load_prompt('voice')} {user_text}",
            images=[],
            user_event={"type": "user", "text": user_text, "images": [], "files": [], "at": time.time()},
            # No override: input is speech, so there is no /model or /effort for the voice chat.
            model=None,
            effort=None,
            title=" ".join(user_text.split())[:120],
        )
        if not busy:
            db.set_chat_state("voice", active_conversation_id=conv_id)

    collecting = asyncio.create_task(_collect_and_notify(cfg, started))
    # announce is optional by design: when omitted, wait for completion instead of returning ack early.
    if voice_cfg.announce is None:
        reply = _spoken(await collecting)
    else:
        done, _ = await asyncio.wait({collecting}, timeout=voice_cfg.wait_seconds)
        if done:
            reply = _spoken(collecting.result())
        else:
            late = asyncio.create_task(_announce_when_done(collecting, voice_cfg.announce))
            _late_answers.add(late)
            late.add_done_callback(_late_answers.discard)
            late.add_done_callback(_log_late_failure)
            reply = voice_cfg.ack

    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    if stream_mode:
        async def sse():
            chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": req_model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            done_chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": req_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(done_chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    return JSONResponse({
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": req_model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
    })
