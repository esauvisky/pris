import base64
import json
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pris.channels.web.admin import install_admin_routes
from pris.channels.web.auth import current_admin, install_admin_auth
from pris.channels.web.bridge import install_bridge_routes
from pris.channels.web.identity import WebIdentity, install_identity_routes, require_session
from pris.channels.web.pages import STATIC, page
from pris.core import db, decision, deep_search, naming, push, status, workflows
from pris.core.commands import COMMAND_HINTS, RESUME_EFFORT, active_model, commands_for, execute_command, model_choices, parse_command
from pris.core.config import CONVERSATIONS_DIR, load_config, load_prompt
from pris.core.runtime import (
    Recovery,
    RecoveryConflict,
    background_task,
    can_ask_aside,
    check_rewind,
    edit_answer,
    enqueue,
    ensure_conv_dirs,
    follow,
    fork_conversation,
    is_running,
    is_starting,
    label_images,
    load_event_images,
    message_view,
    notify_conversation,
    queue_view,
    rewind_conversation,
    running_activity,
    send_queued,
    side_question,
    start_or_steer,
    stop_and_wait,
    stop_task,
    stop_turn,
    suggestion,
    wrap_carried,
)

INDEX = STATIC / "index.html"
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg"}


class ImageIn(BaseModel):
    media_type: Literal["image/png", "image/jpeg"]
    data: str
    number: int | None = None  # of its [Image #n] token in the message


class FileIn(BaseModel):
    name: str = Field(max_length=200)
    data: str
    number: int | None = None  # of its [File #n: name] token in the message


class ChatIn(BaseModel):
    conversation_id: str | None = None
    message: str
    images: list[ImageIn] = Field(default=[], max_length=5)
    files: list[FileIn] = Field(default=[], max_length=10)
    queue: bool = False  # waits for the running turn to end instead of steering it


class ListPrefsIn(BaseModel):
    """How a person arranged the conversation list. A PUT names only the fields it changes."""
    source: Literal["", "web", "telegram", "cron"] = ""  # the channel filter; "" is all of them
    favorites: bool = False
    unread: bool = False
    collapsed: list[Literal["needs", "working", "replies", "favorites", "recent"]] = []  # folded sections


class AnswerIn(BaseModel):
    answer: str


class EditIn(BaseModel):
    seq: int = Field(ge=1)
    message: str


class BtwExchange(BaseModel):
    question: str = Field(max_length=20_000)
    answer: str = Field(max_length=100_000)


class BtwIn(BaseModel):
    question: str = Field(max_length=20_000)  # may be empty when something is attached
    images: list[ImageIn] = Field(default=[], max_length=5)
    files: list[FileIn] = Field(default=[], max_length=10)
    # The exchanges of the dialog so far: the server keeps nothing of a side chat.
    earlier: list[BtwExchange] = Field(default=[], max_length=20)


class BtwForkIn(BaseModel):
    reply: str = Field(max_length=20_000)
    images: list[ImageIn] = Field(default=[], max_length=5)
    files: list[FileIn] = Field(default=[], max_length=10)
    earlier: list[BtwExchange] = Field(default=[], max_length=20)


class ReadIn(BaseModel):
    seq: int = Field(ge=1)


class DeepSearchIn(BaseModel):
    description: str = Field(pattern=r"\S")


class PushKeysIn(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class PushSubscriptionIn(BaseModel):
    # A browser's PushSubscription as JSON; the server posts to the endpoint.
    endpoint: str = Field(pattern=r"^https://", max_length=2000)
    keys: PushKeysIn


class ViewIn(BaseModel):
    page: str = Field(max_length=40)
    visible: bool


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


@asynccontextmanager
async def _lifespan(app: FastAPI):
    status.set_channel_state("web", "up")
    try:
        yield
    finally:
        status.set_channel_state("web", "down")


# Uploads arrive base64-encoded inside the JSON body of /api/chat, which is buffered whole in memory.
web_app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    max_body_size=64 * 1024 * 1024,
    lifespan=_lifespan,
)
install_admin_auth(web_app)
install_admin_routes(web_app)
install_identity_routes(web_app)
install_bridge_routes(web_app)
web_app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")


@web_app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@web_app.get("/")
def index() -> HTMLResponse:
    return page(INDEX)


@web_app.get("/c/{conversation_id}")
def permalink(conversation_id: str) -> HTMLResponse:
    return page(INDEX)


# Where a share to the installed app lands. The worker keeps the posted form; the server only serves the page.
@web_app.get("/share")
def share() -> HTMLResponse:
    return page(INDEX)


@web_app.get("/style.css")
def stylesheet() -> FileResponse:
    return FileResponse(STATIC / "style.css")


@web_app.get("/app.js")
def client_script() -> FileResponse:
    return FileResponse(STATIC / "app.js")


# The installed app. The browser asks for the manifest and the worker before anybody is signed in: neither route
# takes a session, and the icons are under /assets.
@web_app.get("/manifest.webmanifest")
def manifest() -> JSONResponse:
    cfg = load_config()
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    # A manifest holds one colour of each: the light scheme's, the first in theme.css. The open page then paints the
    # app's bar in the scheme it shows (theme.js).
    css = (STATIC / "assets" / "theme.css").read_text(encoding="utf-8")
    coast, water = (re.search(rf"--{name}: (#[0-9a-f]{{6}});", css)[1] for name in ("coast", "water"))
    icons = [("icon-192", 192, "any"), ("icon-512", 512, "any"), ("icon-maskable-512", 512, "maskable")]
    body = {
        "name": cfg.web.title,
        "short_name": cfg.web.title,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": coast,
        "background_color": water,
        "share_target": {
            "action": "/share",
            "method": "POST",
            "enctype": "multipart/form-data",
            "params": {"title": "title", "text": "text", "url": "url", "files": [{"name": "files", "accept": ["*/*"]}]},
        },
        "icons": [
            {"src": f"/assets/icons/{name}.png", "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}
            for name, size, purpose in icons
        ],
    }
    return JSONResponse(body, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


# Served at the root: a worker's scope is the folder it is served from.
@web_app.get("/sw.js")
def service_worker() -> FileResponse:
    return FileResponse(STATIC / "sw.js", headers={"Cache-Control": "no-cache"})


@web_app.get("/api/meta")
def meta() -> dict:
    cfg = load_config()
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    return {
        "title": cfg.web.title,
        "examples": list(cfg.web.examples),
        "admin_url": cfg.web.url,
        "deep_search": cfg.deep_search is not None,
    }


def _owned(conversation_id: str, ident: WebIdentity) -> dict:
    """The conversation's row when it is the caller's. A foreign id answers like an unknown one."""
    conv = db.get_conversation(conversation_id)
    if conv is None or conv["user_id"] != ident.actor.user_id:
        raise HTTPException(404, "conversation not found")
    return conv


@web_app.get("/api/commands")
def commands(ident: WebIdentity = Depends(require_session)) -> list[dict]:
    return [
        # hint is null for a command that takes nothing.
        {"name": name, "description": description, "hint": COMMAND_HINTS.get(name)}
        for name, description in commands_for(ident.actor)
    ]


@web_app.get("/api/model-choices")
async def picker_choices(conversation_id: str | None = None, ident: WebIdentity = Depends(require_session)) -> dict:
    """What the composer's model and effort picker shows. Picking sends /model or /effort to /api/chat."""
    # /model and /effort are admin commands.
    if not ident.actor.is_admin:
        raise HTTPException(403, "not allowed")
    if conversation_id is not None:
        _owned(conversation_id, ident)
    return await model_choices(
        load_config(), source="web", chat_key=f"web:{ident.actor.user_id}", conversation_id=conversation_id
    )


@web_app.get("/api/active-model")
async def header_model(conversation_id: str | None = None, ident: WebIdentity = Depends(require_session)) -> dict:
    """The model and effort the chat's header shows, for everybody; only an admin can change them (the picker)."""
    if conversation_id is not None:
        _owned(conversation_id, ident)
    return await active_model(
        load_config(), source="web", chat_key=f"web:{ident.actor.user_id}", conversation_id=conversation_id
    )


def _notifications_on() -> bool:
    cfg = load_config()
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    return cfg.web.notifications


# Web push: each linked session holds the subscription of its browser. async: the signing key is made on the loop.
@web_app.get("/api/push")
async def push_state(ident: WebIdentity = Depends(require_session)) -> dict:
    # key is null while the admin has notifications off; endpoint is null while this session has none.
    return {
        "key": push.public_key() if _notifications_on() else None,
        "endpoint": db.session_push_endpoint(ident.session.id),
    }


@web_app.put("/api/push/subscription", status_code=204)
def subscribe_push(
    body: PushSubscriptionIn,
    origin: str = Header(),
    ident: WebIdentity = Depends(require_session),
) -> None:
    if not _notifications_on():
        raise HTTPException(409, "notifications are off")
    db.set_push_subscription(
        ident.session.id, body.endpoint, body.keys.p256dh, body.keys.auth, urlsplit(origin).hostname
    )


@web_app.delete("/api/push/subscription", status_code=204)
def unsubscribe_push(ident: WebIdentity = Depends(require_session)) -> None:
    db.delete_session_push_subscription(ident.session.id)


# A page says which conversation it has on screen: nobody is notified of what they are looking at.
@web_app.post("/api/conversations/{conversation_id}/view", status_code=204)
async def view_conversation(
    conversation_id: str,
    body: ViewIn,
    ident: WebIdentity = Depends(require_session),
) -> None:
    _owned(conversation_id, ident)
    push.set_view(ident.session.id, body.page, conversation_id, body.visible)


@web_app.get("/api/conversations")
def conversations(source: str | None = None, q: str = "", ident: WebIdentity = Depends(require_session)) -> list[dict]:
    # Empty query string (?source=) means unfiltered, same as omitted. An empty q lists without searching.
    source_filter = source if source else None

    unread = db.unread_seqs(ident.actor.user_id)

    def newest(**narrow) -> list[dict]:
        return db.list_conversations(source=source_filter, user_id=ident.actor.user_id, **narrow)

    # Both stop at the newest rows; a favorite or an unread conversation is listed however old it is.
    if q.strip():
        keep = db.favorite_markers(ident.actor.user_id).keys() | unread.keys()
        found = db.search_conversations(q, source=source_filter, user_id=ident.actor.user_id, always=keep)
    else:
        found = newest() + newest(favorites_only=True, limit=sys.maxsize) + newest(unread_only=True, limit=sys.maxsize)
    rows = {row["id"]: row for row in found}
    ordered = sorted(rows.values(), key=lambda row: row["last_activity_at"], reverse=True)
    # "unread" is the seq to report as read; None (no entry) when nothing in the conversation is new.
    return _with_state([row | {"unread": unread.get(row["id"])} for row in ordered])


@web_app.post("/api/deep-search")
async def search_deeply(body: DeepSearchIn, ident: WebIdentity = Depends(require_session)) -> list[dict]:
    """The caller's conversations a model finds for the description, the most likely first."""
    cfg = load_config()
    if cfg.deep_search is None:
        raise HTTPException(409, "Deep search is off.")
    found = await deep_search.search(cfg, ident.actor.user_id, body.description.strip())
    unread = db.unread_seqs(ident.actor.user_id)
    return _with_state([row | {"unread": unread.get(row["id"])} for row in found])


@web_app.get("/api/list-prefs")
def list_prefs(ident: WebIdentity = Depends(require_session)) -> dict:
    return ListPrefsIn().model_dump() | db.list_prefs(ident.actor.user_id)


@web_app.put("/api/list-prefs", status_code=204)
def set_list_prefs(body: ListPrefsIn, ident: WebIdentity = Depends(require_session)) -> None:
    db.update_list_prefs(ident.actor.user_id, body.model_dump(exclude_unset=True))


@web_app.get("/api/favorites")
def favorites(markers: bool = False, ident: WebIdentity = Depends(require_session)) -> list[str] | dict[str, str]:
    saved = db.favorite_markers(ident.actor.user_id)
    return saved if markers else list(saved)


@web_app.put("/api/conversations/{conversation_id}/favorite", status_code=204)
def set_favorite(
    conversation_id: str,
    marker: Literal["star", "heart", "fire", "pin", "bulb"] = "star",
    ident: WebIdentity = Depends(require_session),
) -> None:
    _owned(conversation_id, ident)
    db.set_favorite(conversation_id, marker)


@web_app.delete("/api/conversations/{conversation_id}/favorite", status_code=204)
def remove_favorite(conversation_id: str, ident: WebIdentity = Depends(require_session)) -> None:
    _owned(conversation_id, ident)
    db.remove_favorite(conversation_id)


@web_app.post("/api/conversations/{conversation_id}/read", status_code=204)
def mark_conversation_read(conversation_id: str, body: ReadIn, ident: WebIdentity = Depends(require_session)) -> None:
    _owned(conversation_id, ident)
    db.mark_read(conversation_id, body.seq)


def _with_state(rows: list[dict]) -> list[dict]:
    """Adds each conversation's state for the rail: needs_you (a question waits for an answer), running (a turn
    is working) or idle. `question` is the one the rail can answer in place, else None. `waiting_since` is when the
    oldest waiting question was asked, `activity` what a running turn is doing (runtime.running_activity), `agents`
    the subagents and workflow runs its last or running turn started."""
    waiting: dict[str, list[dict]] = {}
    for q in db.list_pending_questions():
        waiting.setdefault(q["conversation_id"], []).append(q)
    forked = db.forked_ids()
    agents = db.list_agents([row["id"] for row in rows])

    def with_state(row: dict) -> dict:
        asked = waiting.get(row["id"], [])
        activity = None if asked else running_activity(row["id"])
        return row | {
            "state": "needs_you" if asked else "idle" if activity is None else "running",
            "question": _rail_question(asked),
            "waiting_since": asked[0]["created_at"] if asked else None,
            "activity": activity,
            "awaiting_title": row["id"] in naming.AWAITING_TITLE,
            "fork": row["id"] in forked,
            "agents": agents.get(row["id"], []),
        }

    return [with_state(row) for row in rows]


def _rail_question(pending: list[dict]) -> dict | None:
    """The conversation's only pending question when pressing one button answers it: one option to pick, with no
    previews to compare. Anything else is answered in the conversation."""
    if len(pending) != 1:
        return None
    q = pending[0]
    if q["options"] is None or q["multi"] or any("preview" in option for option in q["options"]):
        return None
    return {"id": q["id"], "question": q["question"], "options": q["options"]}


@web_app.get("/api/conversations/{conversation_id}")
def conversation(
    conversation_id: str, activity: float | None = None, ident: WebIdentity = Depends(require_session)
) -> Response:
    conv = _owned(conversation_id, ident)
    is_fork, fork_of, forks = db.fork_links(conversation_id, ident.actor.user_id)
    # A copy made elsewhere is news to the original too.
    latest = max([conv["last_activity_at"], *(f["created_at"] for f in forks)])
    # A page that asks with the activity it has drawn is sent nothing while there is nothing new.
    if activity == latest and not is_running(conversation_id) and not is_starting(conversation_id):
        return Response(status_code=204)
    # json.dumps escapes a lone surrogate (tool output can carry one); FastAPI's UTF-8 serialiser raises on it.
    events = [ev | {"seq": seq} for seq, ev in db.conversation_events_with_seq(conversation_id)]
    body = {
        "events": events,
        "running": is_running(conversation_id),
        "queued": queue_view(conversation_id),
        "starting": is_starting(conversation_id),
        # Read before the events: one stored in between is found by the next look.
        "activity": latest,
        "fork": is_fork,
        "fork_of": fork_of,
        "forks": [{"id": f["id"], "title": f["title"]} for f in forks],
    }
    return Response(json.dumps(body), media_type="application/json")


@web_app.get("/api/conversations/{conversation_id}/suggestion")
async def suggested_message(conversation_id: str, ident: WebIdentity = Depends(require_session)) -> dict:
    """The message the CLI expects next, for the empty composer; the answer waits while one may still come."""
    _owned(conversation_id, ident)
    return {"text": await suggestion(conversation_id)}


@web_app.get("/api/conversations/{conversation_id}/events")
def conversation_stream(
    conversation_id: str,
    after: int,
    ident: WebIdentity = Depends(require_session),
) -> StreamingResponse:
    _owned(conversation_id, ident)
    # The 30 s ping keeps a proxy's idle read timeout from cutting the stream during a long tool call.
    return _sse(follow(conversation_id, after, heartbeat=30, queue=True))


@web_app.get("/api/files/{conversation_id}/{kind}/{name}")
def conversation_file(
    conversation_id: str,
    kind: Literal["uploads", "out", "tool-images"],
    name: str,
    request: Request,
) -> FileResponse:
    # Two readers: an admin (the History page shows everybody's files) and the conversation's owner.
    if current_admin(request) is None:
        _owned(conversation_id, require_session(request))
    elif db.get_conversation(conversation_id) is None:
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


def _readable_conversation(conversation_id: str, request: Request) -> dict:
    # Two readers: an admin (the History page shows everybody's conversations) and the conversation's owner.
    if current_admin(request) is None:
        return _owned(conversation_id, require_session(request))
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(404, "conversation not found")
    return conv


@web_app.get("/api/conversations/{conversation_id}/workflows/{run_id}")
def conversation_workflow(conversation_id: str, run_id: str, request: Request) -> Response:
    conv = _readable_conversation(conversation_id, request)
    if not workflows.is_valid_run_id(run_id):
        raise HTTPException(400, f"invalid workflow run id: {run_id}")
    session_dir = workflows.find_session_dir(conv["session_id"], db.conversation_events(conversation_id), run_id)
    if session_dir is None:
        raise HTTPException(404, f"workflow not found: {run_id}")
    data = workflows.read_workflow(session_dir, run_id)
    if data is None:
        raise HTTPException(404, f"workflow not found: {run_id}")
    return Response(json.dumps(data), media_type="application/json")


@web_app.get("/api/conversations/{conversation_id}/workflows/{run_id}/agents/{agent_id}")
def conversation_workflow_agent(conversation_id: str, run_id: str, agent_id: str, request: Request) -> Response:
    conv = _readable_conversation(conversation_id, request)
    if not workflows.is_valid_run_id(run_id):
        raise HTTPException(400, f"invalid workflow run id: {run_id}")
    if not workflows.is_valid_agent_id(agent_id):
        raise HTTPException(400, f"invalid workflow agent id: {agent_id}")
    session_dir = workflows.find_session_dir(conv["session_id"], db.conversation_events(conversation_id), run_id)
    if session_dir is None:
        raise HTTPException(404, f"workflow not found: {run_id}")
    data = workflows.read_workflow_agent(session_dir, run_id, agent_id)
    if data is None:
        raise HTTPException(404, f"workflow agent not found: {agent_id}")
    return Response(json.dumps(data), media_type="application/json")


@web_app.get("/api/conversations/{conversation_id}/agents/{task_id}")
def conversation_subagent(conversation_id: str, task_id: str, ident: WebIdentity = Depends(require_session)) -> dict:
    """A subagent of the conversation's last or running turn, with what it did so far."""
    _owned(conversation_id, ident)
    agent = db.get_agent(conversation_id, task_id)
    if agent is None or agent["kind"] != "subagent":
        raise HTTPException(404, f"subagent not found: {task_id}")
    return {"state": agent["state"], "events": workflows.read_subagent(task_id), "result": None}


@web_app.post("/api/conversations/{conversation_id}/stop", status_code=204)
async def stop(conversation_id: str, ident: WebIdentity = Depends(require_session)) -> None:
    _owned(conversation_id, ident)
    if not await stop_turn(conversation_id):
        raise HTTPException(409, "nothing is running in this conversation")


@web_app.post("/api/conversations/{conversation_id}/tasks/{task_id}/stop", status_code=204)
async def stop_one_task(conversation_id: str, task_id: str, ident: WebIdentity = Depends(require_session)) -> None:
    _owned(conversation_id, ident)
    if not await stop_task(conversation_id, task_id):
        raise HTTPException(409, "this task is not running")


@web_app.post("/api/conversations/{conversation_id}/tasks/{task_id}/background", status_code=204)
async def background_one_task(conversation_id: str, task_id: str, ident: WebIdentity = Depends(require_session)) -> None:
    _owned(conversation_id, ident)
    if not await background_task(conversation_id, task_id):
        raise HTTPException(409, "the turn is not waiting on this task")


@web_app.post("/api/conversations/{conversation_id}/btw")
async def ask_aside(
    conversation_id: str,
    body: BtwIn,
    ident: WebIdentity = Depends(require_session),
) -> StreamingResponse:
    cfg = load_config()
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    _owned(conversation_id, ident)
    question = body.question.strip()
    if not question and not body.images and not body.files:
        raise HTTPException(400, "question must not be empty")
    if not can_ask_aside(conversation_id):
        raise HTTPException(409, "nothing to ask about yet: this conversation has no history")
    numbers = [image.number for image in body.images if image.number is not None]
    question = label_images(question, {"image_numbers": numbers} if numbers else {})
    st = db.get_chat_state(f"web:{ident.actor.user_id}")
    # Closing the request stops the query.
    return _sse(side_question(
        cfg,
        conversation_id,
        source="web",
        own_chat=True,
        actor=ident.actor,
        question=question,
        earlier=[(e.question, e.answer) for e in body.earlier],
        images=[image.model_dump(exclude={"number"}) for image in body.images],
        files=[(file.name, base64.b64decode(file.data, validate=True)) for file in body.files],
        model=None if st is None else st["model"],
        effort=None if st is None else st["effort"],
        heartbeat=30,
    ))


@web_app.post("/api/conversations/{conversation_id}/btw/fork")
async def fork_aside(
    conversation_id: str,
    body: BtwForkIn,
    ident: WebIdentity = Depends(require_session),
) -> dict:
    """Forks the conversation from a /btw window and sends the reply with the side exchanges embedded."""
    cfg = load_config()
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    _owned(conversation_id, ident)
    reply = body.reply.strip()
    if not reply:
        raise HTTPException(400, "reply must not be empty")
    actor = ident.actor
    chat_key = f"web:{actor.user_id}"
    try:
        fork_id = await fork_conversation(
            conversation_id, source="web", actor=actor, prompt=reply, rename=cfg.titles is not None
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    db.ensure_chat_session(chat_key, fork_id)

    uploads = ensure_conv_dirs(fork_id) / "uploads"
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
        files.append({"name": file.name, "stored": name} | ({} if file.number is None else {"number": file.number}))
    numbers = [image.number for image in body.images if image.number is not None]

    prompt = reply
    if files:
        prompt = load_prompt(
            "attached-files",
            text=reply,
            files="\n".join(
                load_prompt("attached-file", path=str(uploads / f["stored"]), name=f["name"]) for f in files
            ),
        )
    user_event: dict = {"type": "user", "text": reply, "images": stored, "files": files, "at": time.time(), "fork": True}
    if numbers:
        user_event["image_numbers"] = numbers
    if body.earlier:
        user_event["btw"] = [e.model_dump() for e in body.earlier]
    prompt = wrap_carried(label_images(prompt, user_event), user_event)

    st = db.get_chat_state(chat_key)
    model = None if st is None else st["model"]
    effort = None if st is None else st["effort"]
    effort = await decision.turn_effort(cfg, "web", fork_id, prompt, model=model, effort=effort)
    await start_or_steer(
        cfg,
        fork_id,
        source="web",
        own_chat=True,
        actor=actor,
        prompt=prompt,
        images=[image.model_dump(exclude={"number"}) for image in body.images],
        user_event=user_event,
        model=model,
        effort=effort,
    )
    db.set_chat_state(chat_key, active_conversation_id=fork_id)
    return {"id": fork_id}


@web_app.post("/api/conversations/{conversation_id}/continue", status_code=204)
async def continue_turn(
    conversation_id: str,
    body: Recovery,
    ident: WebIdentity = Depends(require_session),
) -> None:
    _owned(conversation_id, ident)
    cfg = load_config()
    chat_key = f"web:{ident.actor.user_id}"
    st = db.get_chat_state(chat_key)
    try:
        await start_or_steer(
            cfg, conversation_id, source="web", own_chat=True, actor=ident.actor,
            prompt=load_prompt("continue"), images=[], user_event=body,
            model=None if st is None else st["model"], effort=None if st is None else st["effort"],
        )
    except RecoveryConflict as e:
        raise HTTPException(409, str(e)) from e
    db.ensure_chat_session(chat_key, conversation_id)


@web_app.post("/api/conversations/{conversation_id}/edit")
async def edit_message(
    conversation_id: str,
    body: EditIn,
    ident: WebIdentity = Depends(require_session),
) -> StreamingResponse:
    cfg = load_config()
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    _owned(conversation_id, ident)
    new_text = body.message.strip()
    if not new_text:
        raise HTTPException(400, "message must not be empty")
    try:
        is_first_turn = check_rewind(conversation_id, body.seq)
    except KeyError as e:
        raise HTTPException(404, e.args[0]) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    actor = ident.actor
    chat_key = f"web:{actor.user_id}"
    st = db.get_chat_state(chat_key)
    # Asked before anything is removed: a failing decision call leaves the conversation as it was.
    effort = await decision.turn_effort(
        cfg, "web", None if is_first_turn else conversation_id, new_text,
        model=None if st is None else st["model"],
        effort=None if st is None else st["effort"],
    )
    await stop_and_wait(conversation_id)
    try:
        rewound = rewind_conversation(conversation_id, body.seq)
    except KeyError as e:
        raise HTTPException(404, e.args[0]) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except RuntimeError as e:
        # Another turn (a concurrent edit) started after stop_and_wait returned.
        raise HTTPException(409, str(e)) from e

    ev = rewound.user_event
    images = load_event_images(conversation_id, ev["images"])
    files = list(ev["files"])
    prompt = new_text
    if files:
        uploads = ensure_conv_dirs(conversation_id) / "uploads"
        prompt = load_prompt(
            "attached-files",
            text=prompt,
            files="\n".join(
                load_prompt("attached-file", path=str(uploads / f["stored"]), name=f["name"]) for f in files
            ),
        )
    if rewound.is_first_turn:
        db.set_conversation_title(conversation_id, new_text[:120])
    user_event = {"type": "user", "text": new_text, "images": list(ev["images"]), "files": files, "at": time.time()}
    if "image_numbers" in ev:
        user_event["image_numbers"] = ev["image_numbers"]
    prompt = label_images(prompt, user_event)
    if "fork" in ev:
        user_event["fork"] = True
    if "btw" in ev:
        user_event["btw"] = ev["btw"]
    if rewound.unanswered:
        user_event["unanswered"] = rewound.unanswered
    prompt = wrap_carried(prompt, user_event)

    started = await start_or_steer(
        cfg,
        conversation_id,
        source="web",
        own_chat=True,
        actor=actor,
        prompt=prompt,
        images=images,
        user_event=user_event,
        model=None if st is None else st["model"],
        effort=effort,
    )
    db.ensure_chat_session(chat_key, conversation_id)

    async def events():
        if rewound.note:
            yield {"type": "notice", "text": rewound.note}
        yield {"type": "conversation", "id": conversation_id}
        async for event in follow(conversation_id, started.after, heartbeat=30, queue=True):
            yield event

    return _sse(events())


@web_app.post("/api/conversations/{conversation_id}/edit-answer", status_code=204)
async def rewrite_answer(
    conversation_id: str,
    body: EditIn,
    ident: WebIdentity = Depends(require_session),
) -> None:
    _owned(conversation_id, ident)
    new_text = body.message.strip()
    if not new_text:
        raise HTTPException(400, "message must not be empty")
    try:
        await edit_answer(conversation_id, body.seq, new_text)
    except KeyError as e:
        raise HTTPException(404, e.args[0]) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e


def _queued(conversation_id: str, queued_id: int, ident: WebIdentity) -> dict:
    """The waiting message of the caller's conversation."""
    _owned(conversation_id, ident)
    queued = db.get_queued(queued_id)
    if queued is None or queued["conversation_id"] != conversation_id:
        raise HTTPException(404, "queued message not found")
    return queued


# async def: notify_conversation, and a turn a queued message starts, belong to the event loop.
@web_app.delete("/api/conversations/{conversation_id}/queue/{queued_id}")
async def remove_queued(conversation_id: str, queued_id: int, ident: WebIdentity = Depends(require_session)) -> dict:
    queued = _queued(conversation_id, queued_id, ident)
    db.delete_queued(queued_id)
    notify_conversation(conversation_id)
    # What was removed goes back to the page, which puts it in the composer to edit.
    removed = message_view(queued["user_event"])
    return {"removed": removed, "items": queue_view(conversation_id)}


@web_app.post("/api/conversations/{conversation_id}/queue/{queued_id}/send")
async def send_queued_now(conversation_id: str, queued_id: int, ident: WebIdentity = Depends(require_session)) -> dict:
    queued = _queued(conversation_id, queued_id, ident)
    event = queued["user_event"]
    # As a message typed now: while a question waits, plain text answers it.
    if not event["images"] and not event["files"] and is_running(conversation_id):
        pending_q = db.active_pending_question(conversation_id)
        if pending_q is not None:
            try:
                db.answer_pending_question(pending_q["id"], event["text"])
            except ValueError:
                # Resolved concurrently on another surface; fall through to steer the running turn.
                pass
            else:
                db.delete_queued(queued_id)
                notify_conversation(conversation_id)
                return {"items": queue_view(conversation_id), "steered": True}
    # Waits, like a typed message, while another person's turn runs. None: removed, or sent by the queue meanwhile.
    started = await send_queued(queued, send_now=True)
    if started is None:
        raise HTTPException(404, "queued message not found")
    return {"items": queue_view(conversation_id), "steered": started.steered}


@web_app.post("/api/questions/{question_id}/answer")
async def answer_question(
    question_id: str,
    body: AnswerIn,
    ident: WebIdentity = Depends(require_session),
) -> dict:
    question = db.get_pending_question(question_id)
    # A question of somebody else's conversation answers like an unknown one.
    if question is None or db.get_conversation(question["conversation_id"])["user_id"] != ident.actor.user_id:
        raise HTTPException(404, "question not found")
    answer = body.answer.strip()
    if not answer:
        raise HTTPException(400, "answer must not be empty")
    try:
        row = db.answer_pending_question(question_id, answer)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    notify_conversation(row["conversation_id"])
    return {"ok": True, "id": question_id, "answer": answer}


@web_app.post("/api/chat")
async def chat(body: ChatIn, ident: WebIdentity = Depends(require_session)) -> Response:
    cfg = load_config()
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    actor = ident.actor
    chat_key = f"web:{actor.user_id}"
    if body.conversation_id is not None:
        _owned(body.conversation_id, ident)
    elif body.queue:
        raise HTTPException(400, "nothing to queue behind")

    # /fork [prompt] copies the conversation; the prompt and what is attached then go to the copy as a message.
    parsed = parse_command(body.message)
    fork = parsed is not None and parsed[0] == "fork"
    if fork:
        if body.conversation_id is None:
            raise HTTPException(400, "nothing to fork yet: send a message first")
        args = parsed[1]
        try:
            body.conversation_id = await fork_conversation(
                body.conversation_id, source="web", actor=actor, prompt=args, rename=cfg.titles is not None
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        db.ensure_chat_session(chat_key, body.conversation_id)
        if not args and not body.images and not body.files:

            async def fork_events():
                yield {"type": "conversation", "id": body.conversation_id}

            return _sse(fork_events())
        # With attachments and no words, the command stands as the message's text.
        body.message = args or body.message

    # A forked prompt is for the model, even one that starts like a command.
    if not fork and not body.images and not body.files:
        parsed = parse_command(body.message)
        if parsed is not None:
            cmd, args = parsed
            res = await execute_command(
                cfg,
                cmd,
                args,
                source="web",
                chat_key=chat_key,
                active_conversation_id=body.conversation_id,
                actor=actor,
            )
            if not res.ok:
                raise HTTPException(400, res.reply)

            if res.turn is not None and res.turn.resume_search:
                turn = res.turn
                # A throwaway turn, not a session of this chat: it never becomes the conversation on screen. Its
                # events show under the /resume line; the picked session then replaces the thread.
                started = await start_or_steer(
                    cfg,
                    turn.conversation_id,
                    source="web",
                    actor=actor,
                    prompt=turn.prompt,
                    images=turn.images,
                    user_event=turn.user_event,
                    model=None,
                    effort=RESUME_EFFORT,
                    own_chat=False,  # It only searches the earlier sessions.
                )
                db.start_resume_search(turn.conversation_id)

                async def resume_events():
                    async for event in follow(turn.conversation_id, started.after, heartbeat=30):
                        # Its user event would make the /resume line an editable turn of the conversation on screen.
                        if event["type"] == "user":
                            continue
                        # The page takes a seq as one of the conversation on screen, which this turn's are not.
                        yield {key: value for key, value in event.items() if key != "seq"}
                    target = db.finish_resume_search(turn.conversation_id)
                    if target is not None:
                        db.move_chat_session(chat_key, target)
                        db.set_chat_state(chat_key, active_conversation_id=target)
                        yield {"type": "conversation", "id": target}

                return _sse(resume_events())

            if res.turn is not None:
                # No chat_state row until the first command; None means follow the web channel's roles.
                st = db.get_chat_state(chat_key)
                turn = res.turn
                model = None if st is None else st["model"]
                effort = None if st is None else st["effort"]
                if not is_running(turn.conversation_id) and (not turn.undone or turn.edited):
                    history_conv = None if turn.new_session else turn.conversation_id
                    effort = await decision.turn_effort(
                        cfg, "web", history_conv, turn.prompt, model=model, effort=effort
                    )
                started = await start_or_steer(
                    cfg,
                    turn.conversation_id,
                    source="web",
                    own_chat=True,
                    actor=actor,
                    prompt=turn.prompt,
                    images=turn.images,
                    user_event=turn.user_event,
                    model=model,
                    effort=effort,
                )
                db.ensure_chat_session(chat_key, turn.conversation_id)
                db.set_chat_state(chat_key, active_conversation_id=turn.conversation_id)

                async def turn_events():
                    if turn.undone:
                        yield {"type": "undone"}
                    if res.reply:
                        yield {"type": "notice", "text": res.reply}
                    yield {"type": "conversation", "id": turn.conversation_id}
                    async for event in follow(turn.conversation_id, started.after, heartbeat=30, queue=True):
                        yield event

                return _sse(turn_events())

            async def cmd_events():
                if res.reset_conversation:
                    yield {"type": "conversation", "id": None}
                yield {"type": "text", "agent": None, "text": res.reply, "at": time.time()}
                if res.choices:
                    yield {
                        "type": "choices",
                        "items": [{"label": c.label, "command": c.command} for c in res.choices],
                    }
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

        if body.conversation_id is not None and is_running(body.conversation_id) and not body.queue:
            pending_q = db.active_pending_question(body.conversation_id)
            if pending_q is not None:
                answer = body.message.strip()
                if not answer:
                    raise HTTPException(400, "answer must not be empty")
                try:
                    db.answer_pending_question(pending_q["id"], answer)
                except ValueError:
                    # Resolved concurrently on another surface; fall through to steer the running turn.
                    pass
                else:
                    notify_conversation(body.conversation_id)

                    async def answered_events():
                        yield {
                            "type": "question_answered",
                            "id": pending_q["id"],
                            "answer": answer,
                            "status": "answered",
                        }

                    return _sse(answered_events())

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
        files.append({"name": file.name, "stored": name} | ({} if file.number is None else {"number": file.number}))
    numbers = [image.number for image in body.images if image.number is not None]

    prompt = body.message
    # An image sent with no words still needs some for the model. Files name themselves.
    if body.images and not body.files and not prompt:
        prompt = load_prompt("photo-no-caption")
    if files:
        prompt = load_prompt(
            "attached-files",
            text=body.message,
            files="\n".join(
                load_prompt("attached-file", path=str(uploads / f["stored"]), name=f["name"]) for f in files
            ),
        )

    user_event = {"type": "user", "text": body.message, "images": stored, "files": files, "at": time.time()}
    if numbers:
        user_event["image_numbers"] = numbers
    prompt = label_images(prompt, user_event)
    if fork:
        prompt = load_prompt("fork", text=prompt)
        user_event["fork"] = True
    if body.queue:
        # Read before the message is stored: a page whose turn has ended has to load the conversation again to
        # follow the message, which goes at once.
        idle = not is_running(conversation_id)
        enqueue(
            conversation_id,
            source="web",
            actor=actor,
            chat_key=chat_key,
            own_chat=True,
            prompt=prompt,
            user_event=user_event,
        )
        return JSONResponse({"items": queue_view(conversation_id), "idle": idle})

    # No chat_state row until the first command; model and effort are NULL until /model and /effort set them.
    # None means no override: the turn runs on the web channel's roles.
    st = db.get_chat_state(chat_key)
    model = None if st is None else st["model"]
    effort = None if st is None else st["effort"]
    # A message steered into a running turn keeps that turn's model and effort.
    if not is_running(conversation_id):
        effort = await decision.turn_effort(
            cfg, "web", body.conversation_id, body.message if body.message else prompt, model=model, effort=effort
        )

    started = await start_or_steer(
        cfg,
        conversation_id,
        source="web",
        own_chat=True,
        actor=actor,
        prompt=prompt,
        images=[image.model_dump(exclude={"number"}) for image in body.images],
        user_event=user_event,
        model=model,
        effort=effort,
    )
    db.ensure_chat_session(chat_key, conversation_id)

    async def events():
        yield {"type": "conversation", "id": conversation_id}
        # A steered message is shown by the stream that already follows the running turn.
        if started.steered:
            return
        async for event in follow(conversation_id, started.after, heartbeat=30, queue=True):
            yield event

    return _sse(events())
