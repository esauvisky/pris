"""Notifications on this computer's desktop."""
import asyncio
import html


async def notify(title: str, text: str, replaces: str | None) -> str:
    """Shows a notification, in place of an earlier one when `replaces` has its id, and returns its id."""
    process = await asyncio.create_subprocess_exec(
        "notify-send", "--app-name=Pris", "--icon=dialog-password", "--print-id",
        *([] if replaces is None else [f"--replace-id={replaces}"]),
        # The text may be read as markup.
        "--", title, html.escape(text, quote=False),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"notify-send failed: {err.decode(errors='replace').strip()}")
    return out.decode().strip()
