import asyncio
import base64
import hmac
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pris import db
from pris.agent import Turn
from pris.config import CONVERSATIONS_DIR, load_config, load_prompt
from pris.runtime import RUNS, Run, _drive, _log_failure, collect_turn_output, ensure_conv_dirs, start_or_steer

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
    model: str | None = None
    images: list[ImageIn] = Field(default=[], max_length=5)
    files: list[FileIn] = Field(default=[], max_length=10)


async def _tail(conversation_id: str, after: int):
    while True:
        run = RUNS.get(conversation_id)
        changed = None if run is None else run.changed
        for event in db.conversation_events(conversation_id, after):
            after += 1
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        if changed is None:
            return
        await changed.wait()


# Uploads arrive base64-encoded inside the JSON body of /api/chat, which is buffered whole in memory.
web_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, max_body_size=64 * 1024 * 1024)
if (STATIC / "assets").is_dir():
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


@web_app.get("/api/models")
async def list_models() -> dict:
    cfg = load_config()
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{cfg.cpa_base_url}/v1/models",
            headers={"Authorization": f"Bearer {cfg.cpa_api_key}"},
        )
    r.raise_for_status()
    return {"default": cfg.default_model, "models": [m["id"] for m in r.json().get("data", [])]}


@web_app.get("/api/conversations")
def conversations() -> list[dict]:
    return db.list_conversations()


@web_app.get("/api/conversations/{conversation_id}")
def conversation(conversation_id: str) -> dict:
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(404, "conversation not found")
    running = conversation_id in RUNS
    return {
        "events": db.conversation_events(conversation_id),
        "running": running,
        "mine": True,
        "model": conv["model"],
    }


@web_app.get("/api/conversations/{conversation_id}/events")
def conversation_stream(conversation_id: str, after: int) -> StreamingResponse:
    if db.get_conversation(conversation_id) is None:
        raise HTTPException(404, "conversation not found")
    return StreamingResponse(_tail(conversation_id, after), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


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
    run = RUNS.get(conversation_id)
    if run is None or run.turn.finished:
        raise HTTPException(409, "nothing is running in this conversation")
    await run.turn.stop()


@web_app.post("/api/chat")
async def chat(body: ChatIn) -> StreamingResponse:
    cfg = load_config()
    is_new = body.conversation_id is None
    if is_new:
        conversation_id = str(uuid.uuid4())
        model = body.model or cfg.default_model
        db.create_conversation(conversation_id, source="web", user_id=cfg.dashboard_username, title=body.message[:120], model=model)
    else:
        conversation_id = body.conversation_id
        conv = db.get_conversation(conversation_id)
        if conv is None:
            raise HTTPException(404, "conversation not found")
        model = body.model or conv["model"]

    conv_dir = ensure_conv_dirs(conversation_id)
    stored = []
    for image in body.images:
        name = f"{uuid.uuid4().hex}.{EXTENSIONS[image.media_type]}"
        (conv_dir / "uploads" / name).write_bytes(base64.b64decode(image.data, validate=True))
        stored.append(name)
    images = [image.model_dump() for image in body.images]
    files = []
    for file in body.files:
        suffix = Path(file.name).suffix
        name = uuid.uuid4().hex + (suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix) else "")
        (conv_dir / "uploads" / name).write_bytes(base64.b64decode(file.data, validate=True))
        files.append({"name": file.name, "stored": name})

    prompt = body.message
    if files:
        prompt += "\n\nAttached files:\n" + "\n".join(
            f"- {conv_dir / 'uploads' / f['stored']} (uploaded as {json.dumps(f['name'])})" for f in files
        )

    user_event = {"type": "user", "text": body.message, "images": stored, "files": files, "at": time.time()}

    run = RUNS.get(conversation_id)
    if run is not None and run.turn.finished:
        if run.task is not None:
            await asyncio.wait({run.task})
        run = None

    after = db.event_count(conversation_id)
    if run is not None:
        await run.turn.steer(prompt, images, user_event)
        return StreamingResponse(
            iter([f"data: {json.dumps({'type': 'conversation', 'id': conversation_id})}\n\n"]),
            media_type="text/event-stream",
        )

    db.append_event(conversation_id, user_event)
    turn = Turn(
        cfg=cfg,
        conversation_id=conversation_id,
        user_name=cfg.dashboard_username,
        channel="web",
        model=model,
        prompt=prompt,
        images=images,
        conversation=conv_dir,
        resume=not is_new,
        enable_browser=True,
    )
    run = RUNS[conversation_id] = Run(turn)
    run.task = asyncio.create_task(_drive(conversation_id, run))
    run.task.add_done_callback(_log_failure)

    async def stream():
        yield f"data: {json.dumps({'type': 'conversation', 'id': conversation_id})}\n\n"
        async for frame in _tail(conversation_id, after):
            yield frame

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


# --- Nabu Voice OpenAI-compatible API (:8645) ---

voice_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_voice_lock = asyncio.Lock()
# asyncio keeps only weak references to tasks: a late answer must stay referenced until it is announced.
_late_answers: set[asyncio.Task] = set()


def _clean_tts(text: str) -> str:
    return _MD_STRIP.sub("", text).strip()


async def _announce_when_done(collecting: asyncio.Task, conversation_id: str, after: int) -> None:
    cfg = load_config()
    text, _, error = await collecting
    # A turn that did not fail ends with its result event. One interrupted by shutdown or a stop has no answer.
    if not error and db.conversation_events(conversation_id, after)[-1]["interrupted"]:
        log.warning("Voice turn %s interrupted: nothing to announce", conversation_id)
        return
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            f"{cfg.ha_url}/api/services/assist_satellite/announce",
            headers={"Authorization": f"Bearer {cfg.ha_token}"},
            json={"entity_id": cfg.nabu_satellite_entity, "message": _clean_tts(f"Erro: {error}" if error else text)},
        )
    r.raise_for_status()


def _check_voice_auth(authorization: str | None) -> None:
    cfg = load_config()
    if not cfg.nabu_api_key:
        return
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token, cfg.nabu_api_key):
        raise HTTPException(401, "invalid api key")


@voice_app.get("/healthz")
def voice_healthz() -> dict:
    return {"ok": True}


@voice_app.get("/v1/models")
def voice_models(authorization: str | None = Header(default=None)) -> dict:
    _check_voice_auth(authorization)
    return {"object": "list", "data": [{"id": "hermes-agent", "object": "model"}, {"id": "pris", "object": "model"}]}


@voice_app.post("/v1/chat/completions")
async def voice_completions(request: Request, authorization: str | None = Header(default=None)):
    _check_voice_auth(authorization)
    cfg = load_config()
    body = await request.json()
    msgs = body.get("messages") or []
    user_text = ""
    for m in reversed(msgs):
        if m.get("role") == "user":
            c = m.get("content", "")
            if isinstance(c, list):
                user_text = " ".join(p.get("text", "") for p in c if p.get("type") == "text")
            else:
                user_text = str(c)
            break
    if not user_text.strip():
        raise HTTPException(400, "no user message")

    prompt = f"{load_prompt('voice')} {user_text.strip()}"
    stream_mode = bool(body.get("stream", False))
    req_model = body.get("model", "pris")

    # The lock covers only picking the conversation and starting the turn, so two requests cannot both
    # resume the same session; the wait for the answer happens outside it.
    async with _voice_lock:
        st = db.get_chat_state("voice:nabu")  # None until the first voice request
        conv_id = st["active_conversation_id"] if st else None
        # A request that arrives while a late answer is still being worked on gets its own conversation and
        # leaves the session pointer alone, so follow-ups after the announcement still have the research.
        busy = conv_id in RUNS
        if conv_id is not None and (busy or time.time() - db.get_conversation(conv_id)["last_activity_at"] > 1200):
            conv_id = None

        user_event = {"type": "user", "text": user_text.strip(), "images": [], "files": [], "at": time.time()}
        actual_id, after, _, _ = await start_or_steer(
            cfg=cfg,
            conversation_id=conv_id,
            source="voice",
            user_name="emi",
            prompt=prompt,
            images=[],
            user_event=user_event,
            model=cfg.voice_model,
            enable_browser=True,
        )
        if not busy:
            db.set_chat_state("voice:nabu", active_conversation_id=actual_id, model=cfg.voice_model)

    collecting = asyncio.create_task(collect_turn_output(actual_id, after))
    done, _ = await asyncio.wait({collecting}, timeout=cfg.nabu_wait_seconds)
    if done:
        text, _, error = collecting.result()
        reply = _clean_tts(f"Erro: {error}" if error else text)
    else:
        late = asyncio.create_task(_announce_when_done(collecting, actual_id, after))
        _late_answers.add(late)
        late.add_done_callback(_late_answers.discard)
        late.add_done_callback(_log_failure)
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
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            done = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": req_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    return JSONResponse({
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": req_model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
    })
