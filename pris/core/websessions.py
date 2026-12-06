"""Web chat sessions: one per browser, a guest until a Telegram link code attaches it to an account."""
import hashlib
import secrets
import time
import uuid
from dataclasses import dataclass

from pris.core import db, users
from pris.core.users import Actor, User

LINK_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # 31 characters: no I, L, O, 0, 1
LINK_CODE_LENGTH = 6
LINK_CODE_TTL_SECONDS = 600.0
LINK_MAX_FAILURES = 5          # wrong codes per Telegram id ...
LINK_LOCK_SECONDS = 600.0      # ... within this window; then every attempt is refused until the window ends
TOUCH_INTERVAL_SECONDS = 60.0

# Telegram id -> (wrong codes in the current window, monotonic time of the first one).
_link_failures: dict[str, tuple[int, float]] = {}


@dataclass(frozen=True)
class WebSession:
    id: str
    display_name: str
    user_id: str | None        # None = unlinked guest
    created_at: float
    last_seen_at: float


@dataclass(frozen=True)
class LinkResult:
    status: str                # "linked" | "wrong" | "throttled"
    user: User | None          # set when linked
    created: bool              # True when linking created the account


def _session(row: dict) -> WebSession:
    return WebSession(row["id"], row["display_name"], row["user_id"], row["created_at"], row["last_seen_at"])


def create_session(display_name: str) -> tuple[WebSession, str]:
    """A new guest session and its cookie token. Only the token's SHA-256 is stored. ValueError on a bad name."""
    users.validate_name(display_name)
    token = secrets.token_urlsafe(32)
    row = db.insert_web_session(uuid.uuid4().hex, hashlib.sha256(token.encode()).hexdigest(), display_name)
    return _session(row), token


def session_by_token(token: str) -> WebSession | None:
    """The session of a cookie token. None when no session has it: never issued, or an admin signed it out."""
    row = db.get_web_session_by_token_hash(hashlib.sha256(token.encode()).hexdigest())
    if row is None:
        return None
    # last_seen_at feeds the admin panel's list; one write a minute per session is enough for it.
    if time.time() - row["last_seen_at"] > TOUCH_INTERVAL_SECONDS:
        db.touch_web_session(row["id"])
    return _session(row)


def list_sessions() -> list[WebSession]:
    return [_session(row) for row in db.list_web_sessions()]


def delete_session(session_id: str) -> None:
    if not db.delete_web_session(session_id):
        raise KeyError(session_id)


def actor_for_session(session: WebSession) -> Actor:
    # user_id is None until a Telegram link code attaches the session to an account.
    if session.user_id is None:
        return users.guest_actor(session.id, session.display_name)
    return users.actor_for_user(users.get_user(session.user_id))


def create_link_code(session: WebSession) -> tuple[str, float]:
    """A fresh code for the session and when it expires. The session's earlier code stops working."""
    if session.user_id is not None:
        raise ValueError("session is already linked")
    code = "".join(secrets.choice(LINK_CODE_ALPHABET) for _ in range(LINK_CODE_LENGTH))
    expires_at = time.time() + LINK_CODE_TTL_SECONDS
    db.replace_link_code(session.id, code, expires_at)
    return code, expires_at


def looks_like_code(text: str) -> bool:
    code = text.strip().upper()
    return len(code) == LINK_CODE_LENGTH and all(c in LINK_CODE_ALPHABET for c in code)


def redeem_link_code(text: str, telegram_id: str) -> LinkResult:
    """Links the session that holds this code to the account of the Telegram id, creating the account when
    there is none, and moves the session's guest conversations to it. A wrong code counts against the
    Telegram id: after LINK_MAX_FAILURES of them every attempt is refused until LINK_LOCK_SECONDS have
    passed since the first."""
    now = time.monotonic()
    # A window that has ended no longer counts.
    if telegram_id in _link_failures and now - _link_failures[telegram_id][1] >= LINK_LOCK_SECONDS:
        del _link_failures[telegram_id]
    count, first = _link_failures[telegram_id] if telegram_id in _link_failures else (0, now)
    if count >= LINK_MAX_FAILURES:
        return LinkResult("throttled", None, False)
    session_id = db.take_link_code(text.strip().upper())
    # None: no live code with these characters.
    if session_id is None:
        _link_failures[telegram_id] = (count + 1, first)
        return LinkResult("wrong", None, False)
    display_name = db.get_web_session(session_id)["display_name"]
    user = users.user_by_telegram_id(telegram_id)
    # None: this Telegram id has no account yet, so the session's name becomes one.
    created = user is None
    if created:
        user = users.create_linked_user(display_name, telegram_id)
    db.set_web_session_user(session_id, user.id)
    db.reassign_user_id(f"session:{session_id}", user.id)
    return LinkResult("linked", user, created)
