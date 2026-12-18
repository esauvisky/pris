import re
from pathlib import Path

from fastapi.responses import HTMLResponse

STATIC = Path(__file__).parent / "static"

# A stylesheet or script a page loads from this app: href="/style.css", src="/assets/theme.js".
_LOCAL_FILE = re.compile(r'(?P<attr>href|src)="(?P<url>/[^"?]+\.(?:css|js))"')


def page(index: Path) -> HTMLResponse:
    """The HTML of a page, with every stylesheet and script it loads from STATIC named by its modification time
    (/style.css?v=<mtime>). A browser keeps a file it was served without a lifetime for a share of the file's age,
    which is days for a stylesheet last changed weeks ago: under a fixed name a new page would then run on the
    old copy. The page itself is never stored. A url maps to the file of the same path under STATIC."""

    def versioned(m: re.Match) -> str:
        path = STATIC / m["url"].lstrip("/")
        return f'{m["attr"]}="{m["url"]}?v={path.stat().st_mtime_ns}"'

    html = _LOCAL_FILE.sub(versioned, index.read_text(encoding="utf-8"))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})
