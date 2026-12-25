import asyncio
import json
import logging
import re
from collections.abc import Callable, Iterator

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage, SendRichMessage, TelegramMethod
from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichMessage,
    Message,
    ReplyParameters,
)

from pris.core import users

log = logging.getLogger("pris.telegram.format")

# Bot API: a message text is "1-4096 characters after entities parsing".
MAX_TG_LEN = 4096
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
# Bot API: CopyTextButton.text holds 1-256 characters.
COPY_TEXT_MAX = 256
# The fence language that marks a block as text to copy (a draft to send someone).
COPY_LANGUAGE = "text"
# Characters of a draft shown on its copy button.
COPY_LABEL_CHARS = 40
INLINE_CODE = re.compile(r"`([^`\n]+)`")
# What prose can hold that changes how Telegram reads it: a Markdown link, an HTML tag (an autolink
# is one), a bare URL, a dollar sign.
_PROSE_TOKEN = re.compile(r"\[[^\]\n]*\]\([^)\n]*\)|<[^>\n]*>|https?://[^\s<>]+|\$")
# The <...> spans of prose that reach Telegram as markup: its formatting tags and an autolink.
_PROSE_TAG = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|blockquote|tg-spoiler|tg-emoji)(?:\s[^>]*)?>"
    r'|<span class="tg-spoiler">|</span>|<https?://[^\s<>]+>',
    re.IGNORECASE,
)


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
        if _PROSE_TAG.fullmatch(token):
            return token
        # Any other span is text, shown as written: a placeholder such as <automation_id>.
        return "\\<" + _PROSE_TOKEN.sub(_prose_token, token[1:])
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
                if not piece.strip():
                    continue
                if parts[i + 1] == COPY_LANGUAGE:
                    # Text to copy has its own button; shown as a quote, it wraps instead of scrolling.
                    quote = "  \n".join("> " + _prose_markdown(line) for line in piece.split("\n"))
                    units.append((quote, piece.count("\n") + 1))
                else:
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


# The CLI's form of a request the API refused: "API Error: 400 <detail>", "API Error: Request rejected (429) · <detail>".
_API_ERROR = re.compile(r"^API Error: (?:Request rejected \()?(\d{3})\)?(?: ·)? (.*)$", re.DOTALL)
# The advice the CLI adds to a 5xx; the Retry button is the way to try again.
_SERVER_ADVICE = re.compile(r"\s*This is a server-side issue, usually temporary.*$", re.DOTALL)
ERROR_DETAIL_CHARS = 1500


def _error_headline(status: int) -> str:
    if status == 429:
        return "Rate limited"
    if status >= 500:
        return "Model unavailable"
    return "Request refused"


def error_markdown(error: str) -> str:
    """A failed turn's error as Telegram Rich Markdown: a bold headline, with the HTTP status when the model
    API refused the request, over the detail as a quote."""
    match = _API_ERROR.match(error.strip())
    if match is None:
        head = "**⚠️ Failed**"
        detail = error.strip()
    else:
        status = int(match.group(1))
        head = f"**⚠️ {_error_headline(status)}** · {status}"
        detail = _SERVER_ADVICE.sub("", match.group(2))
        # The API's own JSON error body, as the CLI passes it on when the gateway does not reword it.
        if detail.startswith('{"type":"error"'):
            detail = json.loads(detail)["error"]["message"]
    quote = "  \n".join("> " + _prose_markdown(line) for line in clip(detail, ERROR_DETAIL_CHARS).split("\n"))
    return f"{head}\n\n{quote}"


def copy_blocks(text: str) -> tuple[InlineKeyboardMarkup | None, list[str]]:
    """The fenced blocks of an answer tagged COPY_LANGUAGE: a keyboard with one copy button per block
    that fits in one (None when none does), and the blocks too long for a button, each to be sent as a
    plain message of its own."""
    parts = FENCE.split(text.replace("\r\n", "\n"))
    rows: list[list[InlineKeyboardButton]] = []
    long: list[str] = []
    for i in range(1, len(parts), 3):
        block = parts[i + 1].strip("\n")
        if parts[i] != COPY_LANGUAGE or not block.strip():
            continue
        if len(block) > COPY_TEXT_MAX:
            long.extend(pieces(block, str))
            continue
        label = clip(one_line(block, COPY_LABEL_CHARS * 2), COPY_LABEL_CHARS)
        rows.append([InlineKeyboardButton(text=label, copy_text=CopyTextButton(text=block))])
    return (InlineKeyboardMarkup(inline_keyboard=rows) if rows else None), long


async def send_copy_messages(bot: Bot, chat_id: int, topic_id: int | None, blocks: list[str]) -> list[int]:
    """Sends each block too long for a copy button as a plain message, which copies whole on a long press.
    Returns the ids of the messages sent."""
    return [
        (await send_api(bot, SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=block))).message_id
        for block in blocks
    ]


async def send_answer(
    bot: Bot, chat_id: int, topic_id: int | None, text: str, reply_to: int | None = None
) -> list[int]:
    """Sends an answer of the model as Rich Markdown, in as many messages as it needs, with copy buttons
    under its last message and a plain message after it for every long block to copy. reply_to is the message
    the first one answers. Returns the ids of the messages sent."""
    markup, long = copy_blocks(text)
    messages = answer_markdown(text)
    sent = []
    for i, markdown in enumerate(messages):
        message = await send_api(bot, SendRichMessage(
            chat_id=chat_id,
            message_thread_id=topic_id,
            rich_message=InputRichMessage(markdown=markdown, skip_entity_detection=True),
            reply_markup=markup if i == len(messages) - 1 else None,
            reply_parameters=(
                ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
                if i == 0 and reply_to is not None
                else None
            ),
        ))
        sent.append(message.message_id)
    return sent + await send_copy_messages(bot, chat_id, topic_id, long)


async def send_admin_notices(bot: Bot, notices: list[str]) -> None:
    """Sends what a turn without a chat of its own has to report to the DM of every admin with a Telegram id.
    Brain changes are not among it: they wait in the admin inbox. RuntimeError when there is no such admin."""
    for chat_id in users.admin_telegram_ids():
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
