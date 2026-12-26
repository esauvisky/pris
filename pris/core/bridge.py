"""Requests to run an action on a person's own computer. A helper there (src/companion) fetches them, asks the owner
of the action and runs it. This side asks, relays and shows. It cannot approve: the helper checks each approval with
keys that are not on this server."""
import json
import logging
import secrets
import time
import uuid

import httpx

from pris.core import db, push, users
from pris.core.config import Config, load_config

log = logging.getLogger("pris.bridge")

PROTOCOL = 1
ONLINE_SECONDS = 60
OPEN = ("waiting", "pending", "running")
CLOSED = ("completed", "failed", "denied", "expired", "cancelled")
# What a helper may report, and the statuses it may report it from.
_REPORTS = {
    "pending": ("waiting",),
    "running": ("pending",),
    "completed": ("running",),
    "failed": OPEN,
    "denied": ("pending",),
    "expired": ("pending",),
}
# Of each connected helper, the session it got when it advertised. Not stored: after a restart every helper starts over.
_sessions: dict[str, str] = {}


class Unavailable(Exception):
    """The action cannot be asked for now. The message says why."""


def connect(helper: str, actions: list[dict]) -> str:
    """Stores what a helper can run and returns its new session. Its earlier session ends, with everything open."""
    names = [action["name"] for action in actions]
    if len(set(names)) != len(names):
        raise ValueError("an action name is advertised twice")
    for other in _configured_helpers(load_config()):
        taken = {action["name"] for action in other["actions"]} & set(names)
        if other["name"] != helper and taken:
            raise ValueError(f"helper {other['name']} already has the actions {', '.join(sorted(taken))}")
    db.clear_bridge_messages(helper)
    for row in db.list_bridge_requests(OPEN):
        if row["helper"] == helper:
            _close(row["id"], "cancelled", "the helper restarted")
    db.save_bridge_helper(helper, actions)
    _sessions[helper] = secrets.token_urlsafe(16)
    return _sessions[helper]


def is_connected(helper: str, session: str) -> bool:
    return helper in _sessions and secrets.compare_digest(_sessions[helper].encode(), session.encode())


def _configured_helpers(cfg: Config) -> list[dict]:
    """Helpers that are still in config.json, with what they advertised last."""
    return [row for row in db.list_bridge_helpers() if row["name"] in cfg.bridge]


def helpers(cfg: Config) -> list[dict]:
    """Every configured helper for the admin panel; last_seen_at None for one that never connected."""
    seen = {row["name"]: row for row in _configured_helpers(cfg)}
    return [
        {
            "name": name,
            "online": name in seen and is_online(seen[name]),
            "last_seen_at": seen[name]["last_seen_at"] if name in seen else None,
            "actions": [
                {"name": a["name"], "title": a["title"], "owner": users.display_name(a["owner_user_id"]),
                 "requesters": [users.display_name(u) for u in a["requesters"]]}
                for a in seen[name]["actions"]
            ] if name in seen else [],
        }
        for name in sorted(cfg.bridge)
    ]


def is_online(helper: dict) -> bool:
    return time.time() - helper["last_seen_at"] < ONLINE_SECONDS


def actions_for(cfg: Config, user_id: str) -> dict[str, tuple[dict, dict]]:
    """Action name -> (helper, action) of what somebody may ask for."""
    return {
        action["name"]: (helper, action)
        for helper in _configured_helpers(cfg) for action in helper["actions"] if user_id in action["requesters"]
    }


def create(cfg: Config, *, conversation_id: str, user_id: str, action: str, parameters: dict, reason: str) -> str:
    """Asks for an action and returns the request's id."""
    offered = actions_for(cfg, user_id)
    if action not in offered:
        raise Unavailable(f"no such action: {action}")
    helper, spec = offered[action]
    if not is_online(helper):
        raise Unavailable(f"the computer that runs this is offline ({helper['name']})")
    request = {
        "id": str(uuid.uuid4()), "helper": helper["name"], "conversation_id": conversation_id, "requester_user_id": user_id,
        "owner_user_id": spec["owner_user_id"], "action": action, "parameters": parameters, "reason": reason,
    }
    db.create_bridge_request(request, {
        "type": "request", "id": request["id"], "action": action, "parameters": parameters, "reason": reason,
        "requester_user_id": user_id,
    })
    return request["id"]


def view(row: dict) -> dict:
    """A request as its card shows it, once the helper has asked the owner."""
    return {
        "id": row["id"], "title": row["card"]["title"], "rows": row["card"]["rows"], "reason": row["reason"],
        "requester": users.display_name(row["requester_user_id"]), "owner": users.display_name(row["owner_user_id"]),
        "owner_user_id": row["owner_user_id"], "conversation_id": row["conversation_id"], "expires_at": row["expires_at"],
        "challenge": row["card"]["challenge"], "passkeys": row["card"]["passkeys"],
    }


async def tell_owner(request_id: str) -> None:
    """Sends the owner a Telegram message with a link to the page where they can approve. It has no button that
    approves: a tap reaches this server, which must not be able to answer for them."""
    row, cfg = db.get_bridge_request(request_id), load_config()
    # Telegram and an account's Telegram id are optional: without them the owner finds the request on the page.
    if cfg.telegram is None:
        return
    owner = users.get_user(row["owner_user_id"])
    if owner.telegram_id is None:
        return
    own = db.get_conversation(row["conversation_id"])["user_id"] == owner.id
    # They have its card in front of them.
    if own and push.on_screen(row["conversation_id"]):
        return
    ask = view(row)
    message: dict = {
        "chat_id": owner.telegram_id,
        "text": "\n".join([
            f"Approval needed: {ask['title']}", "", *(f"{r['label']}: {r['value']}" for r in ask["rows"]),
            f"Asked by: {ask['requester']}", f"Reason: {ask['reason']}", "", "Expires in 5 minutes.",
        ]),
    }
    chat_key = db.chat_key_for_conversation(row["conversation_id"]) if own else None
    # The topic it was asked in; a web conversation has none.
    if chat_key is not None and not chat_key.startswith("web:"):
        chat_id, _, topic_id = chat_key.partition(":")
        message["chat_id"] = chat_id
        if topic_id:
            message["message_thread_id"] = int(topic_id)
    # web.url is optional: without it the message has no link.
    if cfg.web.url is not None:
        message["reply_markup"] = {"inline_keyboard": [[{"text": "Review", "url": cfg.web.url.rstrip("/") + "/#approve"}]]}
    token = cfg.telegram.bot_token
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage", json=message)
        except httpx.RequestError as e:
            # The request in the error has the bot token in its address.
            log.error("Could not tell %s of an approval (%s): %s", owner.name, type(e).__name__, str(e).replace(token, "<redacted>"))
            return
    if not r.is_success:
        log.error("Could not tell %s of an approval (HTTP %s): %s", owner.name, r.status_code, r.text[:500])


def _update_event(row: dict) -> dict:
    return {"type": "bridge_update", "id": row["id"], "status": row["status"], "via": row["decided_via"], "summary": row["summary"]}


def _close(request_id: str, status: str, summary: str | None) -> bool:
    now = time.time()
    # A request the helper never answered has no card in the conversation to update.
    asked = db.move_bridge_request(request_id, ("pending", "running"), _update_event, status=status, finished_at=now, summary=summary)
    return asked or db.move_bridge_request(request_id, ("waiting",), None, status=status, finished_at=now, summary=summary)


def report(helper: str, request_id: str, body: dict) -> str | None:
    """Stores what a helper says about its request and returns the conversation to notify; None when it is closed, or
    not in a status the report can follow. KeyError for a request that is not the helper's."""
    row = db.get_bridge_request(request_id)
    if row is None or row["helper"] != helper:
        raise KeyError(request_id)
    status, now = body["status"], time.time()
    if status == "refused":
        # The signature did not count. The request goes on waiting.
        if row["status"] != "pending":
            return None
        db.append_event(row["conversation_id"], _update_event(row) | {"summary": body["summary"]})
        return row["conversation_id"]
    if status not in _REPORTS:
        raise ValueError(f"unknown status: {status}")
    if status == "pending":
        moved = db.move_bridge_request(
            request_id, _REPORTS[status], lambda new: {"type": "bridge_request", **view(new)},
            status=status, card=json.dumps(body["card"]), expires_at=body["card"]["expires_at"],
        )
    elif status == "running":
        moved = db.move_bridge_request(request_id, _REPORTS[status], _update_event, status=status, decided_at=now, decided_via=body["via"])
    elif status in ("denied", "expired"):
        moved = db.move_bridge_request(
            request_id, _REPORTS[status], _update_event, status=status, decided_at=now, decided_via=body["via"], finished_at=now)
    else:
        moved = _finish(row, status, body, now)
    return row["conversation_id"] if moved else None


def _finish(row: dict, status: str, body: dict, now: float) -> bool:
    event = None if row["status"] == "waiting" else _update_event
    return db.move_bridge_request(
        row["id"], (row["status"],) if row["status"] in _REPORTS[status] else (), event,
        status=status, finished_at=now, summary=body["summary"], data=json.dumps(body.get("data", {})),
    )


def answer(request_id: str, user_id: str, message: dict) -> None:
    """Passes the owner's answer on to the helper, which decides whether it counts. KeyError for anybody else's
    request, ValueError when it no longer waits."""
    row = db.get_bridge_request(request_id)
    if row is None or row["owner_user_id"] != user_id:
        raise KeyError(request_id)
    if row["status"] != "pending":
        raise ValueError(f"request already {row['status']}")
    db.add_bridge_message(row["helper"], message | {"id": request_id})


def cancel(request_id: str, summary: str) -> bool:
    """Closes an open request and tells its helper to stop. False when it is closed already."""
    if not _close(request_id, "cancelled", summary):
        return False
    db.add_bridge_message(db.get_bridge_request(request_id)["helper"], {"type": "cancel", "id": request_id})
    return True


def cancel_for_conversation(conversation_id: str) -> None:
    for row in db.list_bridge_requests(OPEN):
        if row["conversation_id"] == conversation_id:
            cancel(row["id"], "the turn ended")


def cancel_all() -> None:
    """At startup: no turn is left to take a result."""
    for row in db.list_bridge_requests(OPEN):
        cancel(row["id"], "Pris restarted")


def pending_for(user_id: str) -> list[dict]:
    """The requests that wait for somebody's approval, the oldest first."""
    rows = [row for row in db.list_bridge_requests(("pending",)) if row["owner_user_id"] == user_id]
    return [view(row) for row in reversed(rows)]
