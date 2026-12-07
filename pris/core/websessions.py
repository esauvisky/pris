"""Web chat sessions: one per browser. A session can chat once a Telegram link code attaches it to an account."""
import hashlib
import secrets
import time
import uuid
from dataclasses import dataclass

from pris.core import db, users
from pris.core.users import User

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
    user_id: str | None        # None = not linked yet
    created_at: float
    last_seen_at: float


@dataclass(frozen=True)
class LinkResult:
    status: str                # "linked" | "wrong" | "throttled"
    user: User | None          # set when linked


def _session(row: dict) -> WebSession:
    return WebSession(row["id"], row["display_name"], row["user_id"], row["created_at"], row["last_seen_at"])


def create_session(display_name: str) -> tuple[WebSession, str]:
    """A new unlinked session and its cookie token. Only the token's SHA-256 is stored. ValueError on a bad name."""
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


def redeem_link_code(text: str, user: User) -> LinkResult:
    """Links the session that holds this code to the account that sent it. A wrong code counts against the
    account's Telegram id: after LINK_MAX_FAILURES of them every attempt is refused until LINK_LOCK_SECONDS have
    passed since the first."""
    telegram_id = user.telegram_id
    now = time.monotonic()
    # A window that has ended no longer counts.
    if telegram_id in _link_failures and now - _link_failures[telegram_id][1] >= LINK_LOCK_SECONDS:
        del _link_failures[telegram_id]
    count, first = _link_failures[telegram_id] if telegram_id in _link_failures else (0, now)
    if count >= LINK_MAX_FAILURES:
        return LinkResult("throttled", None)
    session_id = db.take_link_code(text.strip().upper())
    # None: no live code with these characters.
    if session_id is None:
        _link_failures[telegram_id] = (count + 1, first)
        return LinkResult("wrong", None)
    db.set_web_session_user(session_id, user.id)
    return LinkResult("linked", user)
