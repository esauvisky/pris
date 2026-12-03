import asyncio
import base64
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pris import db
from pris.commands import execute_command, parse_command
from pris.config import CONVERSATIONS_DIR, load_config, load_prompt
from pris.runtime import (
    TurnOutput,
    collect_turn_output,
    ensure_conv_dirs,
    follow,
    is_running,
    start_or_steer,
    stop_turn,
)

log = logging.getLogger("pris.app")

STATIC = Path(__file__).parent / "static"
INDEX = STATIC / "index.html"
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg"}
_MD_STRIP = re.compile(r"[*#`_~>|]")


class ImageIn(BaseModel):
    media_type: Literal["image/png", "image/jpeg"]
    data: str


class FileIn(BaseModel):
    name: str = Field(max_length=200)
    data: str


class ChatIn(BaseModel):
    conversation_id: str | None = None
    message: str
    images: list[ImageIn] = Field(default=[], max_length=5)
    files: list[FileIn] = Field(default=[], max_length=10)


def _sse(events: AsyncIterator[dict]) -> StreamingResponse:
    async def frames():
        async for event in events:
            yield f"data: {json.dumps(event)}\n\n"

    # X-Accel-Buffering keeps a reverse proxy from holding frames back.
    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


# Uploads arrive base64-encoded inside the JSON body of /api/chat, which is buffered whole in memory.
web_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, max_body_size=64 * 1024 * 1024)
web_app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")


@web_app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@web_app.get("/")
def index() -> FileResponse:
    return FileResponse(INDEX)


@web_app.get("/c/{conversation_id}")
def permalink(conversation_id: str) -> FileResponse:
    return FileResponse(INDEX)


@web_app.get("/api/conversations")
def conversations() -> list[dict]:
    return db.list_conversations()


@web_app.get("/api/conversations/{conversation_id}")
def conversation(conversation_id: str) -> Response:
    if db.get_conversation(conversation_id) is None:
        raise HTTPException(404, "conversation not found")
    # json.dumps escapes a lone surrogate (tool output can carry one); FastAPI's UTF-8 serialiser raises on it.
    body = {"events": db.conversation_events(conversation_id), "running": is_running(conversation_id)}
    return Response(json.dumps(body), media_type="application/json")


@web_app.get("/api/conversations/{conversation_id}/events")
def conversation_stream(conversation_id: str, after: int) -> StreamingResponse:
    if db.get_conversation(conversation_id) is None:
        raise HTTPException(404, "conversation not found")
    # The 30 s ping keeps a proxy's idle read timeout from cutting the stream during a long tool call.
    return _sse(follow(conversation_id, after, heartbeat=30))


@web_app.get("/api/files/{conversation_id}/{kind}/{name}")
def conversation_file(
    conversation_id: str,
    kind: Literal["uploads", "out"],
    name: str,
) -> FileResponse:
    if db.get_conversation(conversation_id) is None:
        raise HTTPException(404, "conversation not found")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise HTTPException(400, "not a plain file name")
    path = CONVERSATIONS_DIR / conversation_id / kind / name
    if not path.is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(
        path,
        headers={
            "Content-Security-Policy": "sandbox allow-scripts allow-popups",
            "X-Content-Type-Options": "nosniff",
        },
    )


@web_app.post("/api/conversations/{conversation_id}/stop", status_code=204)
async def stop(conversation_id: str) -> None:
    if db.get_conversation(conversation_id) is None:
        raise HTTPException(404, "conversation not found")
    if not await stop_turn(conversation_id):
        raise HTTPException(409, "nothing is running in this conversation")


@web_app.post("/api/chat")
async def chat(body: ChatIn) -> StreamingResponse:
    cfg = load_config()
    if body.conversation_id is not None and db.get_conversation(body.conversation_id) is None:
        raise HTTPException(404, "conversation not found")

    if not body.images and not body.files:
        parsed = parse_command(body.message)
        if parsed is not None:
            cmd, args = parsed
            res = await execute_command(
                cfg,
                cmd,
                args,
                chat_key="web",
                active_conversation_id=body.conversation_id,
            )
            if not res.ok:
                raise HTTPException(400, res.reply)

            async def cmd_events():
                if res.reset_conversation:
                    yield {"type": "conversation", "id": None}
                yield {"type": "text", "agent": None, "text": res.reply}
                yield {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "errors": None,
                    "result": res.reply,
                    "duration_ms": 0,
                    "num_turns": 0,
                    "interrupted": False,
                }

            return _sse(cmd_events())

    conversation_id = str(uuid.uuid4()) if body.conversation_id is None else body.conversation_id

    # Uploads are decoded before start_or_steer creates the conversation row: a rejected one leaves no row.
    uploads = ensure_conv_dirs(conversation_id) / "uploads"
    stored = []
    for image in body.images:
        name = f"{uuid.uuid4().hex}.{EXTENSIONS[image.media_type]}"
        (uploads / name).write_bytes(base64.b64decode(image.data, validate=True))
        stored.append(name)
    files = []
    for file in body.files:
        suffix = Path(file.name).suffix
        name = uuid.uuid4().hex + (suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix) else "")
        (uploads / name).write_bytes(base64.b64decode(file.data, validate=True))
        files.append({"name": file.name, "stored": name})

    prompt = body.message
    if files:
        prompt = load_prompt(
            "attached-files",
            text=body.message,
            files="\n".join(
                load_prompt("attached-file", path=str(uploads / f["stored"]), name=f["name"]) for f in files
            ),
        )

    web_state = db.get_chat_state("web")
    model = cfg.default_model if web_state is None or web_state["model"] is None else web_state["model"]

    started = await start_or_steer(
        cfg,
        conversation_id,
        source="web",
        user_name=cfg.dashboard_username,
        prompt=prompt,
        images=[image.model_dump() for image in body.images],
        user_event={"type": "user", "text": body.message, "images": stored, "files": files, "at": time.time()},
        model=model,
    )

    async def events():
        yield {"type": "conversation", "id": conversation_id}
        # A steered message is shown by the stream that already follows the running turn.
        if started.steered:
            return
        async for event in follow(conversation_id, started.after, heartbeat=30):
            yield event

    return _sse(events())


# --- Nabu Voice OpenAI-compatible API (:8645) ---

voice_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_voice_lock = asyncio.Lock()
# asyncio keeps only weak references to tasks: a late answer must stay referenced until it is announced.
_late_answers: set[asyncio.Task] = set()


def _spoken(out: TurnOutput) -> str:
    """What the speaker says for a finished turn: its final answer, or its failure, without markdown."""
    return _MD_STRIP.sub("", out.text if out.error is None else f"Erro: {out.error}").strip()


def _check_voice_auth(authorization: str | None) -> None:
    key = load_config().nabu_api_key
    if not key:
        raise RuntimeError("nabu_voice.api_key is empty: the voice API is not served without a key")
    # A request without the header is a real state and gets the 401. Bytes, because compare_digest
    # raises on a non-ASCII str and header bytes above 0x7f arrive decoded as latin-1.
    token = "" if authorization is None else authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token.encode(), key.encode()):
        raise HTTPException(401, "invalid api key")


@voice_app.get("/healthz")
def voice_healthz() -> dict:
    return {"ok": True}


@voice_app.get("/v1/models")
def voice_models(authorization: str | None = Header(default=None)) -> dict:
    _check_voice_auth(authorization)
    return {"object": "list", "data": [{"id": "pris", "object": "model"}]}


@voice_app.post("/v1/chat/completions")
async def voice_completions(request: Request, authorization: str | None = Header(default=None)):
    _check_voice_auth(authorization)
    cfg = load_config()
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
    # the turn always runs on cpa.voice_model.
    stream_mode = bool(body.get("stream", False))
    req_model = body["model"]

    # The lock covers only picking the conversation and starting the turn, so two requests cannot both
    # start in the same session; the wait for the answer happens outside it.
    async with _voice_lock:
        st = db.get_chat_state("voice:nabu")  # None until the first voice request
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
            user_name="emi",
            prompt=f"{load_prompt('voice')} {user_text}",
            images=[],
            user_event={"type": "user", "text": user_text, "images": [], "files": [], "at": time.time()},
            model=cfg.voice_model,
        )
        if not busy:
            db.set_chat_state("voice:nabu", active_conversation_id=conv_id)

    collecting = asyncio.create_task(collect_turn_output(started))
    done, _ = await asyncio.wait({collecting}, timeout=cfg.nabu_wait_seconds)
    if done:
        reply = _spoken(collecting.result())
    else:
        async def _announce_when_done() -> None:
            out = await collecting
            # A turn ended by a stop or by shutdown has no answer to speak.
            if out.error is None and out.interrupted:
                log.warning("Voice turn %s interrupted: nothing to announce", conv_id)
                return
            late_cfg = load_config()
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.post(
                    f"{late_cfg.ha_url}/api/services/assist_satellite/announce",
                    headers={"Authorization": f"Bearer {late_cfg.ha_token}"},
                    json={"entity_id": late_cfg.nabu_satellite_entity, "message": _spoken(out)},
                )
            r.raise_for_status()

        def _log_late_failure(task: asyncio.Task) -> None:
            # Cancelled is a real end state: the loop cancels a late answer still pending when the process exits.
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                log.error("Late voice answer failed", exc_info=exc)

        late = asyncio.create_task(_announce_when_done())
        _late_answers.add(late)
        late.add_done_callback(_late_answers.discard)
        late.add_done_callback(_log_late_failure)
        reply = cfg.nabu_ack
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
            done = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": req_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(done)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    return JSONResponse({
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": req_model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
    })
