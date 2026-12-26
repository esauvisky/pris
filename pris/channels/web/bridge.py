"""HTTP for the bridge: what a helper calls with its token, and what the owner's page calls with its session."""
import asyncio
import json
import logging
import secrets
import time
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response

from pris.channels.web.identity import WebIdentity, require_session
from pris.core import bridge, db
from pris.core.config import load_config
from pris.core.runtime import notify_conversation

log = logging.getLogger("pris.bridge")

POLL_SECONDS = 25.0
_LOOK_SECONDS = 0.2
_tasks: set[asyncio.Task] = set()  # messages to owners on their way


def _told(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("Telling an owner of an approval failed", exc_info=task.exception())


def _helper(request: Request) -> str:
    """The configured helper whose token the request carries."""
    helpers = load_config().bridge
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    # The bridge section is optional: without it there is no helper to accept.
    if helpers is not None and scheme == "Bearer":
        for name, expected in helpers.items():
            if secrets.compare_digest(expected.encode(), token.encode()):
                return name
    raise HTTPException(401, "unknown helper")


def install_bridge_routes(app: FastAPI) -> None:
    @app.post("/api/bridge/helper/actions")
    def helper_actions(body: dict[str, Any] = Body(...), helper: str = Depends(_helper)) -> dict:
        if body["protocol"] != bridge.PROTOCOL:
            raise HTTPException(400, f"this server speaks bridge protocol {bridge.PROTOCOL}")
        try:
            return {"session": bridge.connect(helper, body["actions"])}
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/bridge/helper/next")
    async def helper_next(session: str, request: Request, helper: str = Depends(_helper)) -> Response:
        """The next message for the helper; 204 after a while without one. The poll is also its sign of life."""
        db.touch_bridge_helper(helper)
        deadline = time.monotonic() + POLL_SECONDS
        while bridge.is_connected(helper, session):
            # A message taken for a helper that has hung up would be lost.
            if await request.is_disconnected():
                return Response(status_code=204)
            message = db.take_bridge_message(helper)
            if message is not None:
                return Response(json.dumps(message), media_type="application/json")
            if time.monotonic() >= deadline:
                return Response(status_code=204)
            await asyncio.sleep(_LOOK_SECONDS)
        raise HTTPException(409, "unknown session")

    # Async, on the event loop: followers are woken through asyncio events.
    @app.post("/api/bridge/helper/requests/{request_id}", status_code=204)
    async def helper_report(request_id: str, body: dict[str, Any] = Body(...), helper: str = Depends(_helper)) -> None:
        if not bridge.is_connected(helper, body["session"]):
            raise HTTPException(409, "unknown session")
        try:
            conversation_id = bridge.report(helper, request_id, body)
        except KeyError as e:
            raise HTTPException(404, "request not found") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if conversation_id is None:
            raise HTTPException(409, "the request is closed")
        notify_conversation(conversation_id)
        if body["status"] == "pending":
            # In the background: the helper does not wait for Telegram.
            task = asyncio.create_task(bridge.tell_owner(request_id))
            _tasks.add(task)
            task.add_done_callback(_told)

    @app.get("/api/bridge/requests")
    def requests(ident: WebIdentity = Depends(require_session)) -> list[dict]:
        return bridge.pending_for(ident.actor.user_id)

    def _answer(request_id: str, ident: WebIdentity, message: dict) -> None:
        try:
            bridge.answer(request_id, ident.actor.user_id, message)
        except KeyError as e:
            raise HTTPException(404, "request not found") from e
        except ValueError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/api/bridge/requests/{request_id}/approve", status_code=202)
    def approve(request_id: str, credential: dict[str, Any] = Body(...), ident: WebIdentity = Depends(require_session)) -> None:
        _answer(request_id, ident, {"type": "approve", "credential": credential})

    @app.post("/api/bridge/requests/{request_id}/deny", status_code=202)
    def deny(request_id: str, ident: WebIdentity = Depends(require_session)) -> None:
        _answer(request_id, ident, {"type": "deny"})
