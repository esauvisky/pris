"""Who a web chat visitor is: the pris_session cookie, the session dependency of the chat routes, and the
routes about the visitor's own session."""
from dataclasses import dataclass

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel

from pris.core import users, websessions
from pris.core.config import Config, load_config
from pris.core.users import Actor
from pris.core.websessions import WebSession

SESSION_COOKIE_NAME = "pris_session"
SESSION_COOKIE_MAX_AGE = 365 * 24 * 60 * 60


@dataclass(frozen=True)
class WebIdentity:
    session: WebSession
    actor: Actor


class SessionIn(BaseModel):
    name: str


def is_secure_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    # Reverse proxies forward the original scheme in X-Forwarded-Proto.
    if "x-forwarded-proto" in request.headers:
        return request.headers["x-forwarded-proto"].split(",", 1)[0].strip().lower() == "https"
    return False


def current_session(request: Request) -> WebSession | None:
    # The cookie is absent on a first visit.
    if SESSION_COOKIE_NAME not in request.cookies:
        return None
    return websessions.session_by_token(request.cookies[SESSION_COOKIE_NAME])


def _require_any_session(request: Request) -> WebSession:
    session = current_session(request)
    if session is None:
        raise HTTPException(401, "no session")
    return session


def require_session(request: Request) -> WebIdentity:
    """FastAPI dependency of every web chat route: the caller's linked session and the actor its turns run as.
    403 until a Telegram link code attaches the session to an account."""
    session = _require_any_session(request)
    if session.user_id is None:
        raise HTTPException(403, "link Telegram first")
    return WebIdentity(session, users.actor_for_user(users.get_user(session.user_id)))


def me_view(cfg: Config, session: WebSession) -> dict:
    # user_id is None until a Telegram link code attaches the session to an account.
    if session.user_id is None:
        return {"name": session.display_name, "linked": False, "browser": False, "admin": False}
    user = users.get_user(session.user_id)
    # The browser section is optional in config.json.
    return {"name": user.name, "linked": True, "browser": cfg.browser is not None, "admin": user.is_admin}


def install_identity_routes(app: FastAPI) -> None:
    @app.get("/api/me")
    def me(session: WebSession = Depends(_require_any_session)) -> dict:
        return me_view(load_config(), session)

    @app.post("/api/session", status_code=201)
    def create_session(body: SessionIn, request: Request, response: Response) -> dict:
        if current_session(request) is not None:
            raise HTTPException(409, "session exists")
        try:
            session, token = websessions.create_session(body.name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=SESSION_COOKIE_MAX_AGE,
            path="/",
            httponly=True,
            samesite="lax",
            secure=is_secure_request(request),
        )
        return me_view(load_config(), session)

    @app.post("/api/link-code")
    def link_code(session: WebSession = Depends(_require_any_session)) -> dict:
        if session.user_id is not None:
            raise HTTPException(409, "already linked")
        # The code is redeemed by the Telegram bot: without the telegram section nobody could use one.
        if load_config().telegram is None:
            raise HTTPException(409, "telegram is not configured")
        code, expires_at = websessions.create_link_code(session)
        return {"code": code, "expires_at": expires_at}

    @app.get("/api/browser")
    def browser(ident: WebIdentity = Depends(require_session)) -> dict:
        # The browser section is optional: a server without the remote browser has no view to open.
        cfg = load_config()
        if cfg.browser is None:
            raise HTTPException(404, "browser is not configured")
        return {"url": cfg.browser.novnc_url, "password": cfg.browser.vnc_password}
