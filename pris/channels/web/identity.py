"""Who a web chat visitor is: the pris_session cookie, the session dependency of the chat routes, and the
routes about the visitor's own session."""
from dataclasses import dataclass

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel

from pris.channels.web.auth import _is_secure_request
from pris.core import permissions, websessions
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


def _current_session(request: Request) -> WebSession | None:
    # The cookie is absent on a first visit.
    if SESSION_COOKIE_NAME not in request.cookies:
        return None
    return websessions.session_by_token(request.cookies[SESSION_COOKIE_NAME])


def require_session(request: Request) -> WebIdentity:
    """FastAPI dependency of every web chat route: the caller's session and the actor its turns run as."""
    session = _current_session(request)
    if session is None:
        raise HTTPException(401, "no session")
    return WebIdentity(session, websessions.actor_for_session(session))


def me_view(cfg: Config, ident: WebIdentity) -> dict:
    perms = ident.actor.permissions
    return {
        "name": ident.actor.name,
        "linked": ident.session.user_id is not None,
        "uploads": permissions.allows(perms, "uploads"),
        "browser": permissions.allows(perms, "logged_in_browser") and cfg.browser is not None,
    }


def install_identity_routes(app: FastAPI) -> None:
    @app.get("/api/me")
    def me(ident: WebIdentity = Depends(require_session)) -> dict:
        return me_view(load_config(), ident)

    @app.post("/api/session", status_code=201)
    def create_session(body: SessionIn, request: Request, response: Response) -> dict:
        if _current_session(request) is not None:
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
            secure=_is_secure_request(request),
        )
        return me_view(load_config(), WebIdentity(session, websessions.actor_for_session(session)))

    @app.post("/api/link-code")
    def link_code(ident: WebIdentity = Depends(require_session)) -> dict:
        if ident.session.user_id is not None:
            raise HTTPException(409, "already linked")
        # The code is redeemed by the Telegram bot: without the telegram section nobody could use one.
        if load_config().telegram is None:
            raise HTTPException(409, "telegram is not configured")
        code, expires_at = websessions.create_link_code(ident.session)
        return {"code": code, "expires_at": expires_at}

    @app.get("/api/browser")
    def browser(ident: WebIdentity = Depends(require_session)) -> dict:
        if not permissions.allows(ident.actor.permissions, "logged_in_browser"):
            raise HTTPException(403, "missing permission: logged_in_browser")
        # The browser section is optional: a server without the remote browser has no view to open.
        cfg = load_config()
        if cfg.browser is None:
            raise HTTPException(404, "browser is not configured")
        return {"url": cfg.browser.novnc_url, "password": cfg.browser.vnc_password}
