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
from datetime import datetime, timezone

import httpx
from aiogram import Bot
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from pris.channels.telegram.format import send_admin_notices
from pris.core import db, decision, speculation, status, users
from pris.core.config import Config, VoiceAnnounceConfig, VoiceConfig, load_config, load_prompt, scrub_secrets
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

# The voice client's pipeline starts streaming TTS once the reply text passes this many characters.
_STREAM_START_PADDING = 64
# A finished sentence of the streamed answer: ends at ., !, ? or an ellipsis, then whitespace and more text.
_SENTENCE_SPLIT = re.compile(r"(.*?[.!?\u2026]+[\"')\]]*)\s+(?=\S)", re.S)
_MD_STRIP = re.compile(r"[*#`_~>|]")
# Without a decision model, a voice request continues the last conversation when it was active this recently.
IDLE_SECONDS = 1200
# The answers the decision model picks from when it estimates how many more minutes a late answer needs.
DELAY_MINUTES = (2, 5, 10, 20)
# The answers it picks from when it estimates how many seconds a request takes to answer.
DURATION_SECONDS = (5, 10, 20, 30, 60, 90, 120, 180, 300, 600)
# The latest conversations given to the model with a request, so that it understands what the speaker refers to: how
# far back a new voice conversation looks, how many at most, and how much text of each and of all of them.
RECENT_SOURCES = ("web", "telegram", "voice")
RECENT_SECONDS = 48 * 3600
RECENT_CONVERSATIONS = 12
RECENT_CHARS_EACH = 2500
RECENT_CHARS_TOTAL = 10_000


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
# Late answers being worked on: voice.working hears "on" when the first starts and "off" when the last ends.
_working_count = 0
# Keeps the "on" and "off" posts in the order the count changed.
_working_lock = asyncio.Lock()
_bot: Bot | None = None


@dataclass
class _Slot:
    conversation_id: str
    text: str  # user text of the latest request in this conversation (merged text if merged)
    # Spoken at the start of this request, before the turn runs. None: the decision model expects a quick
    # answer, which is awaited without one.
    opener: str | None
    # How long the answer is awaited before the turn is handed to the late announce (when voice.announce is set).
    wait_seconds: float
    # When the wait runs out, the delay message with the model's estimate is said; otherwise nothing more is.
    delay_on_timeout: bool
    answered_at: float | None  # time.time() when its HTTP reply was produced; None while the request is open
    superseded: bool  # a newer request merged it; its HTTP reply must be empty
    acked: bool = False  # its HTTP reply was only the opener: the turn is still researching
    recent: str = ""  # the latest conversations given to the model with it; a merged request gets the same ones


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
    # Telegram is optional by design: voice notices are sent only when Telegram is configured.
    if out.notices and cfg.telegram is not None:
        if _bot is None:
            raise RuntimeError("voice channel has no Telegram bot for notices")
        await send_admin_notices(_bot, out.notices)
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


def _recent_conversations(cfg: Config, conv_id: str) -> str:
    """The ends of the latest conversations the speaker may refer to, newest first, "" when there are none. A voice
    conversation that goes on gets only those active since its last request: it was given the earlier ones."""
    conv = db.get_conversation(conv_id)
    parts: list[str] = []
    left = RECENT_CHARS_TOTAL
    for c in db.recent_conversations(
        users.voice_history_ids(cfg),
        RECENT_SOURCES,
        since=time.time() - RECENT_SECONDS if conv is None else conv["last_activity_at"],
        limit=RECENT_CONVERSATIONS,
        exclude_conversation_id=conv_id,
    ):
        lines = [
            f"{'Person' if ev['type'] == 'user' else 'You'}: {ev['text']}"
            for ev in db.conversation_events(c["id"])
            if ev["type"] == "user" or (ev["type"] == "text" and ev["agent"] is None)
        ]
        messages = "\n".join(lines)
        size = min(RECENT_CHARS_EACH, left)
        if len(messages) > size:
            messages = "..." + messages[-size:]
        parts.append(load_prompt(
            "voice-recent-conversation",
            title=c["title"],
            source=c["source"],
            when=datetime.fromtimestamp(c["last_activity_at"], tz=cfg.timezone).strftime("%Y-%m-%d %H:%M"),
            messages=messages,
        ))
        left -= len(messages)
        if left <= 0:
            break
    return "\n\n".join(parts)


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


async def _post_voice_hook(hook: VoiceAnnounceConfig, message: str) -> None:
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(hook.url, headers=hook.headers, json=_substitute_message(hook.body, message))
    r.raise_for_status()


async def _expects_reply(cfg: Config, spoken: str) -> bool:
    """Whether a late answer waits for the listener to say something, so the satellite reopens the mic."""
    # The option is optional by design: without it, a reply that ends with a question mark expects one.
    threshold = cfg.channels["voice"].follow_up_probability
    if threshold is None:
        return spoken.endswith("?")
    try:
        probabilities = await decision.ask(
            cfg, "voice-follow-up-route", {"YES": "voice-follow-up-yes", "NO": "voice-follow-up-no"}, reply=spoken
        )
    except decision.Unavailable as e:
        log.warning("%s; falling back to question-mark check for voice follow-up", e)
        return spoken.endswith("?")
    return probabilities["YES"] >= threshold


async def _delay_message(cfg: Config, slot: _Slot, started_at: float) -> str:
    """What is said when an answer expected to be quick is not ready: the delay message with the decision
    model's estimate of the minutes still needed, judged from the request and the steps the turn took."""
    events = db.conversation_events(slot.conversation_id)
    last_user = max(i for i, ev in enumerate(events) if ev["type"] == "user")
    steps = [ev["name"] for ev in events[last_user:] if ev["type"] == "tool_use"]
    state = scrub_secrets(
        load_prompt(
            "voice-delay-route",
            request=slot.text,
            elapsed=str(round(time.monotonic() - started_at)),
            steps=", ".join(steps) if steps else "none",
        ),
        cfg.secret_values(),
    )
    try:
        probabilities = await decision.choose(
            state, {str(m): load_prompt("voice-delay-option", minutes=str(m)) for m in DELAY_MINUTES}
        )
    except decision.Unavailable as e:
        minutes = str(DELAY_MINUTES[0])
        log.warning("%s; using %s-minute fallback delay for %s", e, minutes, slot.conversation_id)
        return cfg.channels["voice"].opener.delay_message.replace("{{minutes}}", minutes)
    minutes = max(probabilities, key=probabilities.__getitem__)
    log.info("Voice answer of %s is late: about %s more minutes %s", slot.conversation_id, minutes, probabilities)
    return cfg.channels["voice"].opener.delay_message.replace("{{minutes}}", minutes)


def _duration(seconds: int) -> str:
    return f"{seconds} seconds" if seconds < 120 else f"{seconds // 60} minutes"


async def _estimate_seconds(cfg: Config, request: str) -> int | None:
    """The decision model's estimate of how many seconds the request takes to answer, of DURATION_SECONDS,
    or None when the model is unavailable so the fixed opener rule applies."""
    state = scrub_secrets(load_prompt("voice-duration-route", request=request), cfg.secret_values())
    try:
        probabilities = await decision.choose(
            state, {str(s): load_prompt("voice-duration-option", duration=_duration(s)) for s in DURATION_SECONDS}
        )
    except decision.Unavailable as e:
        log.warning("%s; falling back to fixed voice opener", e)
        return None
    seconds = int(max(probabilities, key=probabilities.__getitem__))
    log.info("Voice request estimate: %s s %s", seconds, probabilities)
    return seconds


async def _starts_new_session(cfg: Config, conv_id: str, prompt: str, threshold: float) -> bool:
    try:
        return await decision.starts_new_session(cfg, conv_id, prompt, threshold)
    except decision.Unavailable as e:
        log.warning("%s; falling back to %ds idle cutoff for voice session", e, IDLE_SECONDS)
        return time.time() - db.get_conversation(conv_id)["last_activity_at"] > IDLE_SECONDS


def _opening(cfg: Config, estimate: int | None) -> tuple[str | None, float, bool]:
    """(opener, wait_seconds, delay_on_timeout) of a request with the decision model's estimate in seconds,
    or without one (None, when the voice opener use is off)."""
    voice_cfg = cfg.voice
    if estimate is None:
        return random.choice(voice_cfg.openers), voice_cfg.wait_seconds, False
    op = cfg.channels["voice"].opener
    if estimate < op.silent_below_seconds:
        return None, op.wait_up_to_seconds, True
    if estimate <= op.wait_up_to_seconds:
        return random.choice(voice_cfg.openers), op.wait_up_to_seconds, True
    # A long request says how long it will take, and its answer is announced when it is ready.
    text = next(o.text for o in op.long_openers if o.up_to_seconds is None or estimate <= o.up_to_seconds)
    return text, 0.0, False


async def _announce_when_done(cfg: Config, collecting: asyncio.Task[TurnOutput], voice_cfg: VoiceConfig) -> None:
    global _working_count
    # working is optional by design: when set, it hears "on" while late answers are being worked on and "off"
    # once the last of their turns is over, before its answer is announced and also when there is nothing to
    # announce.
    if voice_cfg.working is not None:
        _working_count += 1
    try:
        if voice_cfg.working is not None and _working_count == 1:
            async with _working_lock:
                await _post_voice_hook(voice_cfg.working, "on")
        out = await collecting
    finally:
        if voice_cfg.working is not None:
            _working_count -= 1
            if _working_count == 0:
                async with _working_lock:
                    await _post_voice_hook(voice_cfg.working, "off")
    # A turn ended by a stop or by shutdown has no answer to speak.
    if out.error is None and out.interrupted:
        log.warning("Voice turn interrupted: nothing to announce")
        return
    spoken = _spoken(out)
    # follow_up is optional by design: a reply that expects an answer is sent to it instead of announce so
    # the satellite can reopen the mic.
    hook = voice_cfg.follow_up if voice_cfg.follow_up is not None and await _expects_reply(cfg, spoken) else voice_cfg.announce
    await _post_voice_hook(hook, spoken)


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


def _last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m["role"] == "user":
            c = m["content"]
            # OpenAI message content is a string or a list of typed parts; Ollama's is a string.
            text = " ".join(p["text"] for p in c if p["type"] == "text") if isinstance(c, list) else c
            text = text.strip()
            if not text:
                raise HTTPException(400, "no user message")
            return text
    raise HTTPException(400, "no user message")


async def _begin_turn(cfg: Config, user_text: str, stream_mode: bool):
    """Starts (or merges into) the voice turn for an utterance. Returns its slot, its live text deltas (None when
    the caller does not stream) and the task that collects the turn's final output."""
    global _last_conv_id
    voice_cfg = cfg.voice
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
        expired = False
        channel = cfg.channels["voice"]
        if mergeable:
            prompt = merge_utterances(slot.text, user_text)
            conv_id = _last_conv_id
            # Before any await: block the stopped turn's side-effect gate and mark it superseded so it cannot
            # run side effects or hand off to late announce while it is being stopped.
            speculation.note_request(conv_id)
            slot.superseded = True
            # Stopped before the decision calls, so a failing one cannot leave it running silenced. The merged
            # turn reruns the combined text: side effects the stopped turn already ran after its confirm gate
            # may be repeated.
            await stop_turn(conv_id)
            if is_running(conv_id):
                raise RuntimeError(f"voice turn {conv_id} is still running after stop: cannot restart it merged")
        else:
            # A request that arrives while a late answer is still being worked on gets its own conversation and
            # leaves the session pointer alone, so follow-ups after the announcement still have the research.
            busy = conv_id is not None and is_running(conv_id)
            expired = (
                conv_id is not None
                and not busy
                and channel.new_probability is None
                and time.time() - db.get_conversation(conv_id)["last_activity_at"] > IDLE_SECONDS
            )
        # The decision model's verdicts for this request, asked at once. Each option is optional by design.
        judge_session = not mergeable and conv_id is not None and not busy and channel.new_probability is not None
        effort_conv_id = None if busy or expired else conv_id
        new_session, effort, estimate = await asyncio.gather(
            _starts_new_session(cfg, conv_id, prompt, channel.new_probability) if judge_session else _none(),
            # No /model or /effort for the voice chat: input is speech.
            decision.turn_effort(cfg, "voice", effort_conv_id, prompt, model=None, effort=None),
            _estimate_seconds(cfg, prompt) if channel.opener is not None else _none(),
        )
        if not mergeable:
            # turn_effort reused the prior conversation's frozen effort while starts_new_session ran in parallel.
            split_from_frozen = (
                judge_session
                and new_session
                and channel.efforts is not None
                and db.conversation_effort(conv_id) is not None
            )
            if conv_id is None or busy or expired or (judge_session and new_session):
                conv_id = str(uuid.uuid4())
            if split_from_frozen:
                model_id = cfg.models[channel.main.role].model
                effort = await decision.pick_effort(cfg, None, prompt, model_id, channel.efforts)
            speculation.note_request(conv_id)
        recent = slot.recent if mergeable else _recent_conversations(cfg, conv_id)
        opener, wait_seconds, delay_on_timeout = _opening(cfg, estimate)
        slot = _Slot(
            conversation_id=conv_id,
            text=prompt,
            opener=opener,
            wait_seconds=wait_seconds,
            delay_on_timeout=delay_on_timeout,
            answered_at=None,
            superseded=False,
            recent=recent,
        )
        _slots[conv_id] = slot
        _last_conv_id = conv_id

        started = await start_or_steer(
            cfg,
            conv_id,
            source="voice",
            # The API key authenticates the device, not a person: every request runs as the system user voice,
            # as an admin only when voice.admin is on (admin capabilities follow the wake-name rule in the prompt).
            actor=users.system_actor(users.VOICE_ID, is_admin=cfg.voice.admin),
            prompt=load_prompt("voice-recent", conversations=recent, message=prompt) if recent else prompt,
            images=[],
            user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
            # No /model or /effort for the voice chat: input is speech. The decision model may pick the effort.
            model=None,
            effort=effort,
            title=" ".join(prompt.split())[:120],
        )
        # Subscribed before anything awaits, so no text delta of the new turn is missed.
        deltas = subscribe_deltas(conv_id) if stream_mode else None
        # A merge into a conversation that is not the session pointer's keeps the pointer.
        if not busy and not (mergeable and conv_id != active_id):
            db.set_chat_state("voice", active_conversation_id=conv_id)

    collecting = asyncio.create_task(_collect_and_notify(cfg, started))
    return slot, deltas, collecting


async def _none() -> None:
    return None


async def _reply_text(cfg: Config, slot: _Slot, deltas: asyncio.Queue, collecting: asyncio.Task):
    """The spoken reply as text pieces, ready to stream to the voice client. The opener comes first, then the
    answer one sentence at a time, each followed by a blank line: the voice client's sentence splitter ends a
    sentence at a blank line at once, whereas at punctuation it waits for the next sentence to start with a plain
    letter, which never happens before a [tag]. A turn that outlasts the slot's wait is handed to the late
    announce, unless a block of its text is being spoken by then; with delay_on_timeout the delay message is
    said when it is handed off."""
    voice_cfg = cfg.voice
    started_at = time.monotonic()
    try:
        # The voice client only starts streaming TTS after it has received more than 60 characters of reply
        # text, whitespace included, so the first piece is padded: a short one starts the speech at once.
        padding = " " * _STREAM_START_PADDING
        if slot.opener is not None:
            # The opener is spoken at once, before the turn produces any text.
            yield slot.opener + "\n\n" + padding
            padding = ""
        deadline = started_at + slot.wait_seconds
        buffer = ""
        handed_off = False
        # A sentence of the current text block was said: cutting it off would announce it a second time.
        speaking = False
        while True:
            try:
                if voice_cfg.announce is None or speaking:
                    item = await deltas.get()
                else:
                    item = await asyncio.wait_for(deltas.get(), max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                handed_off = True
                if not slot.superseded:
                    # Handed off before the delay call, so its failure or a client disconnect cannot orphan the
                    # running turn. An acked slot is never merged, so it cannot be superseded after this.
                    late = asyncio.create_task(_announce_when_done(cfg, collecting, voice_cfg))
                    _late_answers.add(late)
                    late.add_done_callback(_late_answers.discard)
                    late.add_done_callback(_log_late_failure)
                    slot.acked = True
                    if slot.delay_on_timeout:
                        yield await _delay_message(cfg, slot, started_at) + "\n\n" + padding
                break
            if item is None:
                break
            # A newer request took over this one: its stopped turn has nothing to say.
            if slot.superseded:
                continue
            if item["new_block"]:
                # A text block of the turn is over (a heads-up, then the answer): speak what is left of it.
                if buffer.strip():
                    yield buffer.strip() + "\n\n" + padding
                    padding = ""
                buffer = ""
                speaking = False
                continue
            buffer += _MD_STRIP.sub("", item["text"])
            while match := _SENTENCE_SPLIT.match(buffer):
                buffer = buffer[match.end():]
                yield match.group(1).strip() + "\n\n" + padding
                padding = ""
                speaking = True
        if not handed_off:
            if buffer.strip() and not slot.superseded:
                yield buffer.strip()
            out = await collecting
            # The answer was already spoken: only a failure is added.
            if not slot.superseded and out.error is not None:
                yield "\n\n" + _spoken(out)
    finally:
        # Also on a failure or a disconnect: a slot without it would stay mergeable forever.
        slot.answered_at = time.time()


@voice_app.post("/v1/chat/completions")
async def voice_completions(request: Request, authorization: str | None = Header(default=None)):
    cfg = _check_voice_auth(authorization)
    voice_cfg = cfg.voice
    body = await request.json()
    user_text = _last_user_text(body["messages"])

    # "stream" is optional in the OpenAI API and defaults to false. The model is only echoed back:
    # the turn runs on the voice agent profile.
    stream_mode = bool(body["stream"]) if "stream" in body else False
    req_model = body["model"]

    slot, deltas, collecting = await _begin_turn(cfg, user_text, stream_mode)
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
        async def sse():
            yield frame({"role": "assistant", "content": ""})
            async for text in _reply_text(cfg, slot, deltas, collecting):
                yield frame({"content": text})
            yield frame({}, "stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    started_at = time.monotonic()
    # An answer expected to be quick is said without an opener.
    lead = "" if slot.opener is None else f"{slot.opener} "
    try:
        # announce is optional by design: when omitted, wait for completion instead of speaking the opener early.
        if voice_cfg.announce is None:
            reply = lead + _spoken(await collecting)
        else:
            done, _ = await asyncio.wait({collecting}, timeout=slot.wait_seconds)
            if done:
                reply = lead + _spoken(collecting.result())
            elif slot.superseded:
                reply = ""
            else:
                # Handed off before the delay call, so its failure cannot orphan the running turn.
                late = asyncio.create_task(_announce_when_done(cfg, collecting, voice_cfg))
                _late_answers.add(late)
                late.add_done_callback(_late_answers.discard)
                late.add_done_callback(_log_late_failure)
                slot.acked = True
                reply = await _delay_message(cfg, slot, started_at) if slot.delay_on_timeout else slot.opener
    finally:
        # Also on a failure: a slot without it would stay mergeable forever.
        slot.answered_at = time.time()
    # A newer request took over this one: its stopped turn has nothing to say. The empty content makes the voice
    # client speak nothing (unverified against the satellite client). The newer request answers.
    if slot.superseded:
        reply = ""

    return JSONResponse({
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": req_model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
    })


# Ollama-compatible API: a voice client's stock Ollama integration streams a reply into text-to-speech
# as it is generated and sends the same bearer key as the OpenAI-style routes.
@voice_app.get("/api/tags")
def voice_ollama_tags(authorization: str | None = Header(default=None)) -> dict:
    _check_voice_auth(authorization)
    details = {"parent_model": "", "format": "", "family": "", "families": [], "parameter_size": "", "quantization_level": ""}
    return {"models": [{"name": "pris", "model": "pris", "modified_at": "2026-01-01T00:00:00Z", "size": 0, "digest": "pris", "details": details}]}


@voice_app.post("/api/chat")
async def voice_ollama_chat(request: Request, authorization: str | None = Header(default=None)):
    cfg = _check_voice_auth(authorization)
    body = await request.json()
    # "stream" defaults to true in the Ollama API; only streaming is served.
    if "stream" in body and not body["stream"]:
        raise HTTPException(400, "only streaming chat is supported")
    user_text = _last_user_text(body["messages"])
    slot, deltas, collecting = await _begin_turn(cfg, user_text, True)

    def line(content: str, done: bool) -> str:
        data = {
            "model": body["model"],
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "message": {"role": "assistant", "content": content},
            "done": done,
        }
        if done:
            data["done_reason"] = "stop"
        return json.dumps(data) + "\n"

    async def ndjson():
        async for text in _reply_text(cfg, slot, deltas, collecting):
            yield line(text, False)
        yield line("", True)

    return StreamingResponse(ndjson(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})
