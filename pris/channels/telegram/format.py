import asyncio
import html
import logging
import re
from collections.abc import Callable, Iterator

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendDocument, SendMessage, SendRichMessage, TelegramMethod
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InputRichMessage, LinkPreviewOptions, Message

from pris.core import users

log = logging.getLogger("pris.telegram.format")

# Bot API: a message text is "1-4096 characters after entities parsing".
MAX_TG_LEN = 4096
MAX_INLINE_DIFF_CHARS = 3500
# Bot API: a rich message holds "up to 32768 UTF-8 characters" and 500 blocks, nested ones included.
RICH_BYTES = 30000
# One paragraph or code block of an answer holds at most this many characters, so that it fits in a
# message even when every character takes four bytes.
RICH_BLOCK_CHARS = 6000
# Lines of prose in one message of an answer: a line can be a list item, which counts as two blocks.
ANSWER_LINES = 150

# A fenced block: an opening line of three backticks with an optional language, then the lines up to a
# line that holds only the closing fence. Groups: language (its first 40 characters, so the tag that
# carries it always leaves room for code), code.
FENCE = re.compile(r"^[ \t]*```([^\s`]{0,40})[^\n`]*\n(.*?)^[ \t]*```[ \t]*$", re.MULTILINE | re.DOTALL)
INLINE_CODE = re.compile(r"`([^`\n]+)`")
# What prose can hold that changes how Telegram reads it: a Markdown link, an HTML tag (an autolink
# is one), a bare URL, a dollar sign.
_PROSE_TOKEN = re.compile(r"\[[^\]\n]*\]\([^)\n]*\)|<[^>\n]*>|https?://[^\s<>]+|\$")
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
        # Shrinking by a sixth of the excess never overshoots past the largest prefix that fits, for a
        # render that grows a text at most sixfold.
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


def _prose_token(match: re.Match[str]) -> str:
    token = match.group()
    # Telegram reads $...$ as a formula, which swallows prices: every dollar sign is literal.
    if token == "$":
        return "\\$"
    if token.startswith("["):
        # A link: its destination is taken as written, backslash included.
        label, destination = token.split("](", 1)
        return label.replace("$", "\\$") + "](" + destination
    if token.startswith("<"):
        return token
    # A bare URL. Entity detection is off, so that an address or a number in a step is not a link;
    # the autolink form is what makes a URL one. Punctuation after it belongs to the sentence.
    url = token.rstrip(".,;:!?*_~'\"")
    if url.endswith(")") and "(" not in url:
        url = url[:-1]
    return f"<{url}>{token[len(url):]}"


def _prose_markdown(text: str) -> str:
    """Prose of an answer as Telegram reads it best: bare URLs linked, dollar signs literal, and every
    line break kept (two spaces before it make it a hard break; Markdown joins the lines otherwise)."""
    # Splitting on a pattern with one group alternates plain text and the code of an inline span.
    parts = INLINE_CODE.split(text)
    return "".join(
        _PROSE_TOKEN.sub(_prose_token, part) if i % 2 == 0 else f"`{part}`" for i, part in enumerate(parts)
    ).replace("\n", "  \n")


def _chunks(text: str, max_lines: int) -> Iterator[str]:
    """Cuts text into pieces of at most RICH_BLOCK_CHARS characters and `max_lines` lines. A piece ends
    at a line break; a line longer than a piece is cut where the limit falls."""
    lines = [
        line[i : i + RICH_BLOCK_CHARS]
        for line in text.split("\n")
        for i in range(0, max(len(line), 1), RICH_BLOCK_CHARS)
    ]
    chunk: list[str] = []
    size = 0
    for line in lines:
        if chunk and (size + len(line) > RICH_BLOCK_CHARS or len(chunk) == max_lines):
            yield "\n".join(chunk)
            chunk = []
            size = 0
        chunk.append(line)
        size += len(line) + 1
    yield "\n".join(chunk)


def answer_markdown(text: str) -> list[str]:
    """An answer of the model as Telegram Rich Markdown, one string per message. A message ends between
    two paragraphs or code blocks; one that is too long for a message becomes several."""
    # Splitting on a pattern with two groups gives: prose, language, code, prose, language, code, ..., prose.
    parts = FENCE.split(text.replace("\r\n", "\n"))
    # Each unit: its Markdown, and the lines of prose it holds (a code block is one block).
    units: list[tuple[str, int]] = []
    for i in range(0, len(parts), 3):
        for paragraph in re.split(r"\n\s*\n", parts[i]):
            for piece in _chunks(paragraph.strip("\n"), ANSWER_LINES):
                if piece.strip():
                    units.append((_prose_markdown(piece), piece.count("\n") + 1))
        if i + 2 < len(parts):
            for piece in _chunks(parts[i + 2].strip("\n"), RICH_BLOCK_CHARS):
                if piece.strip():
                    units.append((f"```{parts[i + 1]}\n{piece}\n```", 1))

    messages: list[str] = []
    size = 0
    lines = 0
    for markdown, unit_lines in units:
        unit_size = len(markdown.encode("utf-8")) + 2
        if messages and size + unit_size <= RICH_BYTES and lines + unit_lines <= ANSWER_LINES:
            messages[-1] += "\n\n" + markdown
        else:
            messages.append(markdown)
            size = 0
            lines = 0
        size += unit_size
        lines += unit_lines
    return messages


async def send_answer(bot: Bot, chat_id: int, topic_id: int | None, text: str) -> None:
    """Sends an answer of the model as Rich Markdown, in as many messages as it needs."""
    for markdown in answer_markdown(text):
        await send_api(bot, SendRichMessage(
            chat_id=chat_id,
            message_thread_id=topic_id,
            rich_message=InputRichMessage(markdown=markdown, skip_entity_detection=True),
        ))


async def send_brain_notice(bot: Bot, chat_id: int, topic_id: int | None, event: dict) -> None:
    """Sends what a turn changed in the brain: file list + diff as a code block in a collapsed quote,
    or as a .diff document when len(diff) > 3500 or the rendered HTML exceeds MAX_TG_LEN."""
    files = ", ".join(event["files"])
    diff = event["diff"]
    inline = (
        f"<b>brain</b> (uncommitted): {html.escape(files, quote=False)}\n"
        f'<blockquote expandable><pre><code class="language-diff">{html.escape(diff, quote=False)}</code></pre></blockquote>'
    )
    if len(diff) > MAX_INLINE_DIFF_CHARS or rendered_tg_len(inline) > MAX_TG_LEN:
        await send_api(bot, SendDocument(
            chat_id=chat_id,
            message_thread_id=topic_id,
            document=BufferedInputFile(diff.encode("utf-8"), filename="brain.diff"),
            caption=clip(f"brain (uncommitted): {files}", 1024),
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
    """Sends what a turn without a chat of its own has to report (brain changes, then plain notices) to the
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
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def one_line(text: str, limit: int = 700) -> str:
    return clip(" ".join(text.split()), limit)
