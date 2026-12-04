import asyncio
import contextlib
import hmac
import json
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass

import httpx
from aiogram import Bot
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from pris.channels.telegram.format import send_brain_notice
from pris.core import db, speculation, status
from pris.core.config import Config, VoiceConfig, load_config
from pris.core.runtime import (
    Started,
    TurnOutput,
    collect_turn_output,
    is_running,
    start_or_steer,
    stop_turn,
    subscribe_deltas,
)

log = logging.getLogger("pris.voice")

# Home Assistant's assist pipeline starts streaming TTS once the reply text passes this many characters.
_STREAM_START_PADDING = 64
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


@dataclass
class _Slot:
    text: str  # user text of the latest request in this conversation (merged text if merged)
    opener: str  # opener spoken at the start of this request, before the turn runs
    answered_at: float | None  # time.time() when its HTTP reply was produced; None while the request is open
    superseded: bool  # a newer request merged it; its HTTP reply must be empty
    acked: bool = False  # its HTTP reply was only the opener: the turn is still researching


# Key = conversation id. Entries are never pruned: one small object per voice conversation.
_slots: dict[str, _Slot] = {}
# Conversation of the latest voice request. Not chat_state.active_conversation_id: a request that arrives while a
# late answer is working gets its own conversation and leaves that pointer alone.
_last_conv_id: str | None = None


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


def merge_utterances(prev: str, new: str) -> str:
    """Joins a request with its restart: ASR often resends the same words with more appended."""
    if new.startswith(prev):
        return new
    prev_words = prev.split()
    new_words = new.split()
    for n in range(min(len(prev_words), len(new_words)), 0, -1):
        if prev_words[-n:] == new_words[:n]:
            return " ".join(prev_words + new_words[n:])
    return f"{prev} {new}"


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


async def _announce_when_done(collecting: asyncio.Task[TurnOutput], voice_cfg: VoiceConfig) -> None:
    out = await collecting
    # A turn ended by a stop or by shutdown has no answer to speak.
    if out.error is None and out.interrupted:
        log.warning("Voice turn interrupted: nothing to announce")
        return
    spoken = _spoken(out)
    # follow_up is optional by design: a reply that ends with a question is sent to it instead of announce so
    # the satellite can reopen the mic.
    hook = voice_cfg.follow_up if voice_cfg.follow_up is not None and spoken.endswith("?") else voice_cfg.announce
    payload = _substitute_message(hook.body, spoken)
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(hook.url, headers=hook.headers, json=payload)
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
    global _last_conv_id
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
        active_id = conv_id
        slot = None if _last_conv_id is None else _slots[_last_conv_id]
        # Merge: the previous request's reply is still pending or was returned less than merge_seconds ago, so
        # the new text is the same utterance restarted or continued. A request that returned the late ack is
        # never merged: its research keeps running and announces itself. Merging after a real reply makes the
        # satellite speak that reply and then the merged one (the repeat is accepted).
        mergeable = slot is not None and not slot.acked and (
            slot.answered_at is None or time.time() - slot.answered_at < voice_cfg.merge_seconds
        )
        prompt = user_text
        busy = False
        if mergeable:
            prompt = merge_utterances(slot.text, user_text)
            conv_id = _last_conv_id
        else:
            # A request that arrives while a late answer is still being worked on gets its own conversation and
            # leaves the session pointer alone, so follow-ups after the announcement still have the research.
            busy = conv_id is not None and is_running(conv_id)
            if conv_id is None or busy or time.time() - db.get_conversation(conv_id)["last_activity_at"] > 1200:
                conv_id = str(uuid.uuid4())
        # Before the stop, so the side-effect gate of the turn being stopped already sees the newer request.
        speculation.note_request(conv_id)
        if mergeable:
            slot.superseded = True
            # The merged turn reruns the combined text: side effects the stopped turn already ran after its
            # confirm gate may be repeated.
            await stop_turn(conv_id)
            if is_running(conv_id):
                raise RuntimeError(f"voice turn {conv_id} is still running after stop: cannot restart it merged")
        slot = _Slot(text=prompt, opener=random.choice(voice_cfg.openers), answered_at=None, superseded=False)
        _slots[conv_id] = slot
        _last_conv_id = conv_id

        started = await start_or_steer(
            cfg,
            conv_id,
            source="voice",
            user_name="voice",
            # Voice is a system channel authenticated by API key and runs with full access.
            full_access=True,
            prompt=prompt,
            images=[],
            user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
            # No override: input is speech, so there is no /model or /effort for the voice chat.
            model=None,
            effort=None,
            title=" ".join(prompt.split())[:120],
        )
        # Subscribed before anything awaits, so no text delta of the new turn is missed.
        deltas = subscribe_deltas(conv_id) if stream_mode else None
        # A merge into a conversation that is not the session pointer's keeps the pointer.
        if not busy and not (mergeable and conv_id != active_id):
            db.set_chat_state("voice", active_conversation_id=conv_id)

    collecting = asyncio.create_task(_collect_and_notify(cfg, started))
    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    def frame(delta: dict, finish: str | None = None) -> str:
        chunk = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": req_model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return f"data: {json.dumps(chunk)}\n\n"

    if stream_mode:
        # The reply is spoken while it is generated: the voice client splits the streamed text into sentences and
        # starts the speech on the first one. A turn that outlasts wait_seconds is handed to the late announce.
        async def sse():
            yield frame({"role": "assistant", "content": ""})
            # The opener is spoken at once, before the turn produces any text. The voice client only starts streaming
            # TTS after it has received more than 60 characters of reply text, whitespace included, so the padding
            # makes any short opener start the speech immediately instead of waiting for the answer.
            yield frame({"content": slot.opener + " " * _STREAM_START_PADDING})
            streamed = True
            handed_off = False
            deadline = time.monotonic() + voice_cfg.wait_seconds
            while True:
                try:
                    if voice_cfg.announce is None:
                        item = await deltas.get()
                    else:
                        item = await asyncio.wait_for(deltas.get(), max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    handed_off = True
                    break
                if item is None:
                    break
                # A newer request took over this one: its stopped turn has nothing to say.
                if slot.superseded:
                    continue
                if item["new_block"]:
                    # A separator between two text blocks of one turn (a heads-up, then the answer).
                    if streamed:
                        yield frame({"content": " "})
                    continue
                text = _MD_STRIP.sub("", item["text"])
                if text:
                    streamed = True
                    yield frame({"content": text})
            if handed_off:
                if not slot.superseded:
                    late = asyncio.create_task(_announce_when_done(collecting, voice_cfg))
                    _late_answers.add(late)
                    late.add_done_callback(_late_answers.discard)
                    late.add_done_callback(_log_late_failure)
                    slot.acked = True
            else:
                out = await collecting
                reply = _spoken(out)
                # The opener was already spoken: append the answer, or the failure, when the turn produced none.
                if not slot.superseded and reply and out.error is not None:
                    yield frame({"content": " " + reply})
            slot.answered_at = time.time()
            yield frame({}, "stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    # announce is optional by design: when omitted, wait for completion instead of speaking the opener early.
    if voice_cfg.announce is None:
        reply = f"{slot.opener} {_spoken(await collecting)}"
    else:
        done, _ = await asyncio.wait({collecting}, timeout=voice_cfg.wait_seconds)
        if done:
            reply = f"{slot.opener} {_spoken(collecting.result())}"
        elif slot.superseded:
            reply = ""
        else:
            late = asyncio.create_task(_announce_when_done(collecting, voice_cfg))
            _late_answers.add(late)
            late.add_done_callback(_late_answers.discard)
            late.add_done_callback(_log_late_failure)
            reply = slot.opener
            slot.acked = True
    # A newer request took over this one: its stopped turn has nothing to say. The empty content makes the voice
    # client speak nothing (unverified against the satellite client). The newer request answers.
    if slot.superseded:
        reply = ""
    slot.answered_at = time.time()

    return JSONResponse({
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": req_model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
    })
