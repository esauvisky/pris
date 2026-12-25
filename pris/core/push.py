"""Web push notifications to the devices of the web chat: a conversation of their account waits for an answer
or a turn of it ended. runtime says when; here it is decided whether anybody has to be told, and it is sent."""
import asyncio
import json
import logging
import os
import re
import time

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid02
from py_vapid.utils import b64urlencode
from pywebpush import WebPushException, webpush

from pris.core import db
from pris.core.config import DATA_DIR, load_config

log = logging.getLogger("pris.push")

VAPID_PATH = DATA_DIR / "vapid.pem"
GONE_STATUS = (404, 410)  # the push service no longer knows the subscription
TTL_SECONDS = 28 * 24 * 60 * 60  # how long the push service keeps a notification for a device that is offline
SEND_TIMEOUT_SECONDS = 10
VIEW_SECONDS = 40.0  # a page that shows a conversation says so again every 15 s
LINE_CHARS = 120
# What a line is made from, of a whole answer: the patterns of one_line slow down with the square of the length, on
# the server's event loop.
HEAD_CHARS = 2000
# Words between a pair of italic, underline or strikethrough marks. A lone * or _ of a glob, a sum or a name is no
# pair. Bold's ** needs no pair: one_line drops it wherever it stands outside code.
_EMPHASIS = re.compile(r"(?<![\w*~])(\*|_{1,3}|~{1,2})(?=\S)(.+?)(?<=\S)\1(?![\w*~]|\.\w)")

# (web session id, page id) -> (the conversation that page has on screen, monotonic time it stops counting).
_views: dict[tuple[str, str], tuple[str, float]] = {}
# Running senders: the event loop keeps only weak references to tasks.
_TASKS: set[asyncio.Task] = set()


def _vapid() -> Vapid02:
    """The server's signing key, made on first use. A browser's subscription only takes messages signed by it.
    Call it from the event loop only, so the first use cannot run twice."""
    if not VAPID_PATH.exists():
        key = Vapid02()
        key.generate_keys()
        fd = os.open(VAPID_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key.private_pem())
    return Vapid02.from_file(str(VAPID_PATH))


def public_key() -> str:
    """The applicationServerKey a browser subscribes with."""
    point = _vapid().public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return b64urlencode(point)


def set_view(session_id: str, page: str, conversation_id: str, visible: bool) -> None:
    now = time.monotonic()
    # A page that was closed without a last word stops counting by itself.
    for key in [key for key, (_, until) in _views.items() if until <= now]:
        del _views[key]
    if visible:
        _views[(session_id, page)] = (conversation_id, now + VIEW_SECONDS)
    else:
        # Nothing to forget when the page's entry has just lapsed.
        _views.pop((session_id, page), None)


def on_screen(conversation_id: str) -> bool:
    now = time.monotonic()
    return any(shown == conversation_id and until > now for shown, until in _views.values())


def one_line(text: str) -> str:
    """Text for one line of a notification: markdown marks dropped, the first sentence, cut to fit."""
    plain = re.sub(r"^\s*```.*$", " ", text[:HEAD_CHARS], flags=re.M)
    plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", plain)
    plain = re.sub(r"^\s*(?:#+|>|[-*+]|\d+\.)\s+", "", plain, flags=re.M)
    # Code keeps its own stars and underscores: its spans wait outside while the marks around them go.
    code: list[str] = []

    def hold(span: re.Match) -> str:
        code.append(span[1])
        return "\0"

    plain = " ".join(re.sub(r"`+([^`]*)`+", hold, plain).replace("`", "").replace("**", "").split())
    for _ in range(2):  # the second pass takes the inner pair of two that are nested
        plain = _EMPHASIS.sub(r"\2", plain)
    plain = re.sub("\0", lambda _: code.pop(0), plain)
    sentence = re.match(r".*?[.!?](?=\s|$)", plain)
    line = plain if sentence is None else sentence[0]
    return line if len(line) <= LINE_CHARS else line[: LINE_CHARS - 1].rstrip() + "…"


def notify(conversation_id: str, body: str) -> None:
    """Tells the owner's devices about the conversation, in the background: a turn neither waits for a push
    service nor fails with it."""
    task = asyncio.create_task(_notify(conversation_id, body))
    _TASKS.add(task)
    task.add_done_callback(_finished)


def _finished(task: asyncio.Task) -> None:
    _TASKS.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("Sending a notification failed", exc_info=task.exception())


async def _notify(conversation_id: str, body: str) -> None:
    web = load_config().web
    # The web section is optional in config.json. A /resume search is no conversation anybody can open.
    if web is None or not web.notifications or on_screen(conversation_id) or db.is_resume_search(conversation_id):
        return
    chat_key = db.chat_key_for_conversation(conversation_id)
    # A session of a Telegram chat is told there.
    if chat_key is not None and not chat_key.startswith("web:"):
        return
    conversation = db.get_conversation(conversation_id)
    subscriptions = db.push_subscriptions_of_user(conversation["user_id"])
    if not subscriptions:
        return
    key = _vapid()
    payload = json.dumps({"title": conversation["title"], "body": body, "url": f"/c/{conversation_id}"})
    results = await asyncio.gather(*(_send(key, s, payload) for s in subscriptions), return_exceptions=True)
    for subscription, result in zip(subscriptions, results):
        if isinstance(result, BaseException):
            log.error("Notification to web session %s failed", subscription["session_id"], exc_info=result)


async def _send(key: Vapid02, subscription: dict, payload: str) -> None:
    try:
        await asyncio.to_thread(
            webpush,
            {"endpoint": subscription["endpoint"], "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]}},
            payload,
            vapid_private_key=key,
            # The contact the push service gets: the address the device subscribed at.
            vapid_claims={"sub": f"https://{subscription['host']}"},
            ttl=TTL_SECONDS,
            timeout=SEND_TIMEOUT_SECONDS,
        )
    except WebPushException as e:
        # A browser that dropped its subscription is an expected end; any other refusal is a failure.
        # response is None for an error that is not the push service's answer.
        if e.response is None or e.response.status_code not in GONE_STATUS:
            raise
        db.delete_push_subscription(subscription["endpoint"])
