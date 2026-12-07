"""Admin panel auth: a linked web session of an admin account."""

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from pris.channels.web.identity import SESSION_COOKIE_NAME, current_session, is_secure_request
from pris.core import users, websessions
from pris.core.users import User


def _resolve_admin(request: Request) -> tuple[User | None, int]:
    """Returns (user, 200) when the caller has a linked session of an admin;
    (None, 401) with no session or an unlinked one; (None, 403) when linked to a non-admin."""
    session = current_session(request)
    if session is None or session.user_id is None:
        return None, 401
    user = users.get_user(session.user_id)
    if not user.is_admin:
        return None, 403
    return user, 200


def current_admin(request: Request) -> User | None:
    """Returns the linked User if it is an admin, else None."""
    user, _ = _resolve_admin(request)
    return user


def require_admin(request: Request) -> User:
    """FastAPI dependency for /api/admin/* routes: 401 without a linked session, 403 for a non-admin."""
    user, status = _resolve_admin(request)
    if user is None:
        detail = "admin authentication required" if status == 401 else "admins only"
        raise HTTPException(status, detail)
    return user


class _AdminAuthMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope["path"]
            if path == "/api/admin" or path.startswith("/api/admin/"):
                user, status = _resolve_admin(Request(scope))
                if user is None:
                    detail = "admin authentication required" if status == 401 else "admins only"
                    response = JSONResponse({"detail": detail}, status_code=status)
                    await response(scope, receive, send)
                    return
            elif (path == "/admin" or path.startswith("/admin/")) and path != "/admin/logout":
                user, status = _resolve_admin(Request(scope))
                if user is None:
                    if status == 401:
                        response = RedirectResponse("/", status_code=303)
                    else:
                        response = PlainTextResponse("Forbidden: admins only.", status_code=403)
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def install_admin_auth(app: FastAPI) -> None:
    """Installs the /admin and /api/admin/* auth middleware and registers logout and /api/admin/me."""
    app.add_middleware(_AdminAuthMiddleware)

    @app.post("/admin/logout")
    def admin_logout(request: Request) -> RedirectResponse:
        session = current_session(request)
        if session is not None:
            websessions.delete_session(session.id)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(
            SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=is_secure_request(request),
        )
        return response

    @app.get("/api/admin/me")
    def admin_me(user: User = Depends(require_admin)) -> dict:
        return {"id": user.id, "name": user.name}
