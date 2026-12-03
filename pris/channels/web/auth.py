import asyncio
import base64
import hashlib
import hmac
import html
import json
import time

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from pris.core.config import Config, User, load_config, verify_password

ADMIN_COOKIE_NAME: str = "pris_admin"
SESSION_MAX_AGE: int = 180 * 24 * 60 * 60  # 180 days
THROTTLE_BASE_SECONDS: float = 0.5
THROTTLE_MAX_SECONDS: float = 15.0
THROTTLE_RESET_SECONDS: float = 900.0

_THROTTLE_MAX_ENTRIES = 4096
# Per-IP failed login tracker: ip -> (consecutive_count, last_monotonic).
_login_failures: dict[str, tuple[int, float]] = {}

_AUTH_STYLE = """
  body { display: grid; place-items: center; padding: 1.5rem; background: var(--band); }
  .auth-card {
    width: min(24rem, 100%);
    background: var(--card);
    border: 1px solid var(--line-soft);
    border-radius: 14px;
    padding: 1.75rem;
    box-shadow: var(--shadow-card);
  }
  .auth-head { text-align: center; margin-bottom: 1.5rem; }
  .auth-mark { display: block; font-size: 1.8rem; line-height: 1; color: var(--accent); margin-bottom: .5rem; }
  .auth-head h1 { margin: 0; font-family: var(--display); font-weight: 300; font-size: 1.65rem; color: var(--ink); }
  .auth-error {
    margin: 0 0 1rem; padding: 10px 12px; border-radius: 8px;
    background: var(--accent-tint); color: var(--failure-ink); font-size: .9rem;
  }
  .auth-form { display: grid; gap: .95rem; }
  .auth-field { display: grid; gap: .35rem; }
  .auth-field label { font-size: .88rem; color: var(--ink-soft); }
  .auth-field input {
    width: 100%; padding: .6rem .75rem; border-radius: 9px;
    border: 1px solid var(--line); background: var(--code-bg); color: var(--ink);
    font: inherit; outline: none;
  }
  .auth-field input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--focus-ring); }
  .auth-submit {
    margin-top: .35rem; padding: .65rem 1rem; border: 0; border-radius: 9px;
    background: var(--accent); color: var(--band); font-weight: 600;
    transition: background-color .15s var(--ease-out);
  }
  .auth-submit:hover { background: var(--accent-press); }
  .auth-status { margin: 0; text-align: center; color: var(--muted); font-size: .95rem; }
  .auth-actions { display: flex; align-items: center; justify-content: space-between; gap: .75rem; margin-top: 1.5rem; }
  .auth-actions .auth-submit { margin-top: 0; }
  .auth-link { color: var(--accent); text-decoration: none; font-size: .95rem; }
  .auth-link:hover { text-decoration: underline; text-underline-offset: 3px; }
"""


def _password_fingerprint(password_hash: str) -> str:
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def sign_session_cookie(cfg: Config, user: User) -> str:
    """Signs an admin session cookie with cfg.web.session_secret.
    Raises RuntimeError if cfg.web is None, cfg.web.session_secret is None,
    or user is not an admin with a password_hash."""
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    if cfg.web.session_secret is None:
        raise RuntimeError("web.session_secret is not configured")
    if user.role != "admin" or user.password_hash is None:
        raise RuntimeError(f"user {user.name!r} is not an admin with a password")
    payload = {
        "u": user.name,
        "exp": int(time.time()) + SESSION_MAX_AGE,
        "pw": _password_fingerprint(user.password_hash),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode("ascii")
    sig = hmac.new(
        cfg.web.session_secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{payload_b64}.{sig_b64}"


def verify_session_cookie(cfg: Config, token: str) -> User | None:
    """Verifies signature, expiry, current admin role, and password_hash fingerprint.
    Returns the current User if valid, else None."""
    if cfg.web is None:
        raise RuntimeError("web is not configured")
    # session_secret is optional until pris init or pris passwd sets it; no cookie is valid without one.
    if cfg.web.session_secret is None:
        return None
    payload_b64, sep, sig_b64 = token.partition(".")
    if not sep or not payload_b64 or not sig_b64 or "." in sig_b64:
        return None
    try:
        payload_ascii = payload_b64.encode("ascii")
        sig_ascii = sig_b64.encode("ascii")
        expected_sig = hmac.new(
            cfg.web.session_secret.encode("utf-8"),
            payload_ascii,
            hashlib.sha256,
        ).digest()
        expected_sig_b64 = base64.urlsafe_b64encode(expected_sig).rstrip(b"=")
        if not hmac.compare_digest(sig_ascii, expected_sig_b64):
            return None
        pad = "=" * (-len(payload_b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload_b64 + pad).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        username = data["u"]
        exp = data["exp"]
        pw = data["pw"]
    except (ValueError, KeyError, TypeError):
        return None

    if not isinstance(username, str) or type(exp) is not int or not isinstance(pw, str):
        return None
    if exp <= int(time.time()):
        return None
    user = cfg.user_by_name(username)
    if user is None or user.role != "admin" or user.password_hash is None:
        return None
    if not hmac.compare_digest(pw.encode("utf-8"), _password_fingerprint(user.password_hash).encode("ascii")):
        return None
    return user


def current_admin(request: Request, cfg: Config) -> User | None:
    """Reads ADMIN_COOKIE_NAME from request.cookies and verifies it against cfg."""
    # Cookie is absent on unauthenticated requests.
    if ADMIN_COOKIE_NAME not in request.cookies:
        return None
    return verify_session_cookie(cfg, request.cookies[ADMIN_COOKIE_NAME])


def require_admin(request: Request) -> User:
    """FastAPI dependency for /api/admin/* routes. Raises HTTPException(401) if unauthenticated."""
    user = current_admin(request, load_config())
    if user is None:
        raise HTTPException(401, "admin authentication required")
    return user


def _is_secure_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    # Reverse proxies forward the original scheme in X-Forwarded-Proto.
    if "x-forwarded-proto" in request.headers:
        return request.headers["x-forwarded-proto"].split(",", 1)[0].strip().lower() == "https"
    return False


def _render_page(title: str, body: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        f"<title>{title}</title>\n"
        '<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 '
        'viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>✦</text></svg>">\n'
        '<link rel="stylesheet" href="/style.css">\n'
        f"<style>{_AUTH_STYLE}</style>\n"
        "</head>\n"
        f"<body>\n{body}\n</body>\n"
        "</html>\n"
    )


def _render_login_page(error: str | None = None, username: str = "") -> str:
    error_block = f'<p class="auth-error" role="alert">{html.escape(error)}</p>\n' if error is not None else ""
    escaped_user = html.escape(username, quote=True)
    body = (
        '  <section class="auth-card">\n'
        '    <div class="auth-head">\n'
        '      <span class="auth-mark" aria-hidden="true">✦</span>\n'
        "      <h1>Admin</h1>\n"
        "    </div>\n"
        f"    {error_block}"
        '    <form class="auth-form" method="post" action="/admin/login">\n'
        '      <div class="auth-field">\n'
        '        <label for="username">Username</label>\n'
        f'        <input id="username" name="username" type="text" autocomplete="username" value="{escaped_user}" required autofocus>\n'
        "      </div>\n"
        '      <div class="auth-field">\n'
        '        <label for="password">Password</label>\n'
        '        <input id="password" name="password" type="password" autocomplete="current-password" required>\n'
        "      </div>\n"
        '      <button class="auth-submit" type="submit">Sign in</button>\n'
        "    </form>\n"
        "  </section>"
    )
    return _render_page("Admin sign in - Pris ✦", body)


class _AdminAuthMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope["path"]
            if path == "/api/admin" or path.startswith("/api/admin/"):
                if current_admin(Request(scope), load_config()) is None:
                    response = JSONResponse({"detail": "admin authentication required"}, status_code=401)
                    await response(scope, receive, send)
                    return
            elif (path == "/admin" or path.startswith("/admin/")) and path not in ("/admin/login", "/admin/logout"):
                if current_admin(Request(scope), load_config()) is None:
                    response = RedirectResponse("/admin/login", status_code=303)
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def install_admin_auth(app: FastAPI) -> None:
    """Installs the /admin and /api/admin/* auth middleware and registers auth routes."""
    app.add_middleware(_AdminAuthMiddleware)

    @app.get("/admin/login")
    def admin_login_page(request: Request) -> Response:
        if current_admin(request, load_config()) is not None:
            return RedirectResponse("/admin", status_code=303)
        return HTMLResponse(_render_login_page(), headers={"Cache-Control": "no-store"})

    @app.post("/admin/login")
    async def admin_login_submit(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
    ) -> Response:
        cfg = load_config()
        clean_name = username.strip()
        user = cfg.user_by_name(clean_name)
        # request.client is None only in synthetic ASGI scopes without a peer address.
        if request.client is None:
            ip = "unknown"
        else:
            ip = request.client.host
            # Trust X-Forwarded-For only when the immediate peer is a local reverse proxy.
            if ip in ("127.0.0.1", "::1") and "x-forwarded-for" in request.headers:
                forwarded = request.headers["x-forwarded-for"].split(",", 1)[0].strip()
                if forwarded:
                    ip = forwarded
        if (
            user is None
            or user.role != "admin"
            or user.password_hash is None
            or not verify_password(password, user.password_hash)
        ):
            now = time.monotonic()
            if len(_login_failures) > _THROTTLE_MAX_ENTRIES:
                cutoff = now - THROTTLE_RESET_SECONDS
                stale = [addr for addr, (_, ts) in _login_failures.items() if ts <= cutoff]
                for addr in stale:
                    del _login_failures[addr]
                if len(_login_failures) > _THROTTLE_MAX_ENTRIES:
                    oldest = sorted(_login_failures, key=lambda addr: _login_failures[addr][1])
                    for addr in oldest[: len(_login_failures) - _THROTTLE_MAX_ENTRIES]:
                        del _login_failures[addr]

            if ip in _login_failures and (now - _login_failures[ip][1]) < THROTTLE_RESET_SECONDS:
                count = _login_failures[ip][0] + 1
            else:
                count = 1
            _login_failures[ip] = (count, now)
            delay = min(THROTTLE_MAX_SECONDS, THROTTLE_BASE_SECONDS * (2 ** min(count - 1, 20)))
            await asyncio.sleep(delay)
            return HTMLResponse(
                _render_login_page(error="Invalid username or password.", username=clean_name),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        if ip in _login_failures:
            del _login_failures[ip]
        token = sign_session_cookie(cfg, user)
        response = RedirectResponse("/admin", status_code=303)
        response.set_cookie(
            ADMIN_COOKIE_NAME,
            token,
            max_age=SESSION_MAX_AGE,
            path="/",
            httponly=True,
            samesite="lax",
            secure=_is_secure_request(request),
        )
        return response

    @app.post("/admin/logout")
    def admin_logout(request: Request) -> RedirectResponse:
        response = RedirectResponse("/admin/login", status_code=303)
        response.delete_cookie(
            ADMIN_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=_is_secure_request(request),
        )
        return response

    @app.get("/admin")
    def admin_home(request: Request) -> Response:
        user = current_admin(request, load_config())
        if user is None:
            return RedirectResponse("/admin/login", status_code=303)
        body = (
            '  <section class="auth-card">\n'
            '    <div class="auth-head">\n'
            '      <span class="auth-mark" aria-hidden="true">✦</span>\n'
            "      <h1>Admin</h1>\n"
            "    </div>\n"
            f'    <p class="auth-status">Signed in as {html.escape(user.name)}</p>\n'
            '    <div class="auth-actions">\n'
            '      <a class="auth-link" href="/">Chat</a>\n'
            '      <form method="post" action="/admin/logout">\n'
            '        <button class="auth-submit" type="submit">Log out</button>\n'
            "      </form>\n"
            "    </div>\n"
            "  </section>"
        )
        return HTMLResponse(_render_page("Admin - Pris ✦", body), headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/me")
    def admin_me(user: User = Depends(require_admin)) -> dict:
        return {"name": user.name, "role": user.role, "full_access": user.full_access}
