import asyncio
import html
import logging
import re
from collections.abc import Callable, Iterator
from functools import partial

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendDocument, SendMessage, TelegramMethod
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, LinkPreviewOptions, Message

from pris.core import users

log = logging.getLogger("pris.telegram.format")

# Bot API: a message text is "1-4096 characters after entities parsing".
MAX_TG_LEN = 4096
MAX_INLINE_DIFF_CHARS = 3500

# A fenced block: an opening line of three backticks with an optional language, then the lines up to a
# line that holds only the closing fence. Groups: language (its first 40 characters, so the tag that
# carries it always leaves room for code), code.
FENCE = re.compile(r"^[ \t]*```([^\s`]{0,40})[^\n`]*\n(.*?)^[ \t]*```[ \t]*$", re.MULTILINE | re.DOTALL)
INLINE_CODE = re.compile(r"`([^`\n]+)`")
_TAG_RE = re.compile(r"<[^>]+>")


async def send_api[T](bot: Bot, method: TelegramMethod[T]) -> T:
    """Calls the Bot API. Flood control ("retry after N seconds") is honoured: wait N, then call again."""
    while True:
        try:
            return await bot(method)
        except TelegramRetryAfter as e:
            log.warning("Telegram flood control on %s: waiting %s s", type(method).__name__, e.retry_after)
            await asyncio.sleep(e.retry_after)


def tg_len(text: str) -> int:
    """Length in UTF-16 code units, the unit of Telegram's entity offsets: a character outside the BMP
    (most emoji) counts as two. Whichever unit the 4096 limit uses, a text that fits by this count fits."""
    return len(text) + sum(ord(ch) > 0xFFFF for ch in text)


def rendered_tg_len(markup: str) -> int:
    """Length Telegram counts against MAX_TG_LEN: visible characters after HTML tag and entity parsing."""
    return tg_len(html.unescape(_TAG_RE.sub("", markup)))


def pieces(text: str, render: Callable[[str], str]) -> Iterator[str]:
    """Cuts text into non-empty pieces whose rendered form fits in one Telegram message. A piece ends at
    a line break when its second half has one, otherwise where the limit falls."""
    text = text.rstrip()
    while text:
        n = min(len(text), MAX_TG_LEN)
        # `_prose_html` can expand 3 chars (`&`) to 18 chars (`<code>&amp;</code>`), a 6x ratio, so
        # shrinking by over // 6 never overshoots past the largest prefix that fits.
        while (over := tg_len(render(text[:n])) - MAX_TG_LEN) > 0:
            n = max(1, n - max(1, over // 6))
        if n == len(text):
            if text.strip():
                yield text
            return
        line_end = text.rfind("\n", n // 2, n + 1)
        if line_end <= 0:
            chunk, text = text[:n], text[n:]
        else:
            chunk, text = text[:line_end], text[line_end + 1 :]
        if chunk.strip():
            yield chunk


def _prose_html(text: str) -> str:
    """Text as Telegram HTML: everything escaped, `inline code` as a <code> entity, nothing else converted."""
    # Splitting on a pattern with one group alternates plain text and the code of an inline span.
    return "".join(
        html.escape(part, quote=False) if i % 2 == 0 else f"<code>{html.escape(part, quote=False)}</code>"
        for i, part in enumerate(INLINE_CODE.split(text))
    )


def _code_html(language: str, code: str) -> str:
    """A fenced block as a Telegram <pre> entity; `language` is empty when the fence names none."""
    attr = f' class="language-{html.escape(language)}"' if language else ""
    return f"<pre><code{attr}>{html.escape(code, quote=False)}</code></pre>"


def answer_html(text: str) -> list[str]:
    """An answer of the model as Telegram HTML, one string per message. No tag is left open: a block
    that does not fit in one message becomes several closed blocks."""
    text = text.replace("\r\n", "\n")
    # Splitting on a pattern with two groups gives: prose, language, code, prose, language, code, ..., prose.
    parts = FENCE.split(text)
    blocks: list[tuple[Callable[[str], str], str]] = []
    for i in range(0, len(parts), 3):
        prose = parts[i].strip("\n")
        if prose.strip():
            blocks.append((_prose_html, prose))
        if i + 2 < len(parts) and parts[i + 2].strip():
            blocks.append((partial(_code_html, parts[i + 1]), parts[i + 2].strip("\n")))

    messages: list[str] = []
    for render, raw in blocks:
        for piece in pieces(raw, render):
            rendered = render(piece)
            if messages and tg_len(messages[-1]) + 1 + tg_len(rendered) <= MAX_TG_LEN:
                messages[-1] += "\n" + rendered
            else:
                messages.append(rendered)
    return messages


async def send_answer(bot: Bot, chat_id: int, topic_id: int | None, text: str) -> None:
    """Sends an answer of the model. Fenced code blocks and inline code become Telegram entities; the
    rest is sent as written."""
    for message in answer_html(text):
        await send_api(bot, SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=message, parse_mode="HTML"))


async def send_brain_notice(bot: Bot, chat_id: int, topic_id: int | None, event: dict) -> None:
    """Sends a brain commit notice: file list + diff as a code block in a collapsed quote,
    or as a .diff document when len(diff) > 3500 or the rendered HTML exceeds MAX_TG_LEN."""
    short = event["commit"][:7]
    files = ", ".join(event["files"])
    diff = event["diff"]
    inline = (
        f"<b>brain</b> <code>{short}</code>: {html.escape(files, quote=False)}\n"
        f'<blockquote expandable><pre><code class="language-diff">{html.escape(diff, quote=False)}</code></pre></blockquote>'
    )
    if len(diff) > MAX_INLINE_DIFF_CHARS or rendered_tg_len(inline) > MAX_TG_LEN:
        await send_api(bot, SendDocument(
            chat_id=chat_id,
            message_thread_id=topic_id,
            document=BufferedInputFile(diff.encode("utf-8"), filename=f"brain-{short}.diff"),
            caption=clip(f"brain {short}: {files}", 1024),
        ))
        return
    await send_api(bot, SendMessage(
        chat_id=chat_id,
        message_thread_id=topic_id,
        text=inline,
        parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    ))


async def send_admin_notices(bot: Bot, brain_events: list[dict], notices: list[str]) -> None:
    """Sends what a turn without a chat of its own has to report (brain commits, then plain notices) to the
    DM of every admin with a Telegram id. RuntimeError when there is no such admin."""
    for chat_id in users.admin_telegram_ids():
        for event in brain_events:
            await send_brain_notice(bot, chat_id, None, event)
        for text in notices:
            for piece in pieces(text, str):
                await send_api(bot, SendMessage(chat_id=chat_id, text=piece))


async def reply_plain(
    bot: Bot,
    msg: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """A plain-text reply of the bot itself, in as many messages as it needs."""
    chunks = list(pieces(text, str))
    for i, piece in enumerate(chunks):
        # reply_markup is optional by design; when present, attach it to the final chunk.
        markup = reply_markup if i == len(chunks) - 1 else None
        await send_api(bot, msg.answer(piece, reply_markup=markup))


def scrub_secrets(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, "<REDACTED>")
    return text


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def one_line(text: str, limit: int = 700) -> str:
    return clip(" ".join(text.split()), limit)
