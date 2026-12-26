"""A practice shop on this computer, to try the whole bridge without a real account."""
import contextlib
import html
import secrets
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

from pris_bridge.browser import temporary_page, type_secret
from pris_bridge.parts import Action, Result, Secret

# Not secrets: the LastPass entry for the practice shop has to hold these.
USERNAME = "demo"
PASSWORD = "bridge-demo-password"
ORDERS = {"1001": "Delivered", "1002": "Out for delivery"}


@contextlib.contextmanager
def shop() -> Iterator[str]:
    """Serves the shop on a free loopback port while the block runs. Yields its origin."""
    session = secrets.token_urlsafe(16)

    class Handler(BaseHTTPRequestHandler):
        def _page(self, body: str, status: int = 200, cookie: str | None = None) -> None:
            data = f"<!doctype html><title>Practice shop</title>{body}".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            if cookie is not None:
                self.send_header("Set-Cookie", f"session={cookie}; HttpOnly; SameSite=Strict")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/":
                self._page('<form method="post" action="/login"><input name="username"><input name="password" '
                           'type="password"><button>Sign in</button></form>')
            elif self.headers.get("Cookie") != f"session={session}":
                self._page("<p>Sign in first</p>", 403)
            else:
                order = self.path.removeprefix("/orders/")
                self._page(f'<p id="status">{html.escape(ORDERS.get(order, "No such order"))}</p>')

        def do_POST(self) -> None:
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            if form == {"username": [USERNAME], "password": [PASSWORD]}:
                self._page('<p id="welcome">Signed in</p>', cookie=session)
            else:
                self._page('<p id="refused">Wrong username or password</p>', 403)

        def log_message(self, *args: Any) -> None:
            """Requests are not logged."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


async def _run(parameters: dict[str, Any], secrets_: dict[str, Secret]) -> Result:
    login = secrets_["login"]
    with shop() as origin:
        async with temporary_page() as page:
            await page.goto(origin)
            await type_secret(page.locator("[name=username]"), login["username"], origin)
            await type_secret(page.locator("[name=password]"), login["password"], origin)
            await page.get_by_role("button", name="Sign in").click()
            await page.locator("#welcome, #refused").wait_for()
            if await page.locator("#refused").count():
                raise RuntimeError("the practice shop refused the login")
            await page.goto(f"{origin}/orders/{parameters['order']}")
            status = await page.locator("#status").inner_text()
    return Result(f"Order {parameters['order']}: {status}", {"order": parameters["order"], "status": status})


ORDER_STATUS = Action(
    title="Check an order in the practice shop",
    description="Signs in to a practice shop on the owner's computer and reads an order's status. Orders: 1001, 1002.",
    parameters={
        "type": "object",
        "properties": {"order": {"type": "string", "pattern": "^[0-9]{1,10}$"}},
        "required": ["order"],
        "additionalProperties": False,
    },
    slots=frozenset({"login"}),
    rows=lambda parameters: [("Website", "Practice shop (this computer)"), ("Order", parameters["order"])],
    run=_run,
)
