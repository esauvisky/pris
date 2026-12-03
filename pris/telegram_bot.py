import asyncio
import base64
import html
import logging
import re
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.methods import EditMessageText, SendMessage, TelegramMethod
from aiogram.types import BotCommand, ErrorEvent, FSInputFile, LinkPreviewOptions, Message

from pris import db
from pris.config import Config, load_config, load_prompt
from pris.runtime import collect_turn_output, ensure_conv_dirs, is_running, start_or_steer, stop_turn
from pris.voice import transcribe_groq

log = logging.getLogger("pris.telegram")
TZ = ZoneInfo("America/Sao_Paulo")

# Bot API: a message text is "1-4096 characters after entities parsing".
MAX_TG_LEN = 4096
# Seconds between two writes of a progress message: Telegram rate-limits edits.
EDIT_INTERVAL = 2.0
# Character cap per thinking paragraph or narration block inside the progress quote.
THOUGHT_CHARS = 700
LINE_CHARS = 500
# Room kept in a progress message for the summary line and omitted-paragraphs note.
HEADER_ROOM = 160

QUOTE_EXPANDED = "<blockquote>"
QUOTE_COLLAPSED = "<blockquote expandable>"
QUOTE_CLOSE = "</blockquote>"

# A fenced block: an opening line of three backticks with an optional language, then the lines up to a
# line that holds only the closing fence. Groups: language (its first 40 characters, so the tag that
# carries it always leaves room for code), code.
FENCE = re.compile(r"^[ \t]*```([^\s`]{0,40})[^\n`]*\n(.*?)^[ \t]*```[ \t]*$", re.MULTILINE | re.DOTALL)
INLINE_CODE = re.compile(r"`([^`\n]+)`")


def _topic_id(msg: Message) -> int | None:
    # A plain reply in a non-forum supergroup also carries message_thread_id; only is_topic_message marks a topic.
    return msg.message_thread_id if msg.is_topic_message else None


def _chat_key(msg: Message) -> str:
    tid = _topic_id(msg)
    return f"{msg.chat.id}:{tid}" if tid else str(msg.chat.id)


def _allowed(cfg: Config, msg: Message) -> str | None:
    """The name of the allow-listed user who sent the message; None for anybody else."""
    # The Bot API leaves the sender out of messages sent on behalf of a channel.
    if msg.from_user is None:
        return None
    return cfg.telegram_allowed_users.get(str(msg.from_user.id))


# --- Sending: flood control, message size, HTML for answers ---


async def _send[T](bot: Bot, method: TelegramMethod[T]) -> T:
    """Calls the Bot API. Flood control ("retry after N seconds") is honoured: wait N, then call again."""
    while True:
        try:
            return await bot(method)
        except TelegramRetryAfter as e:
            log.warning("Telegram flood control on %s: waiting %s s", type(method).__name__, e.retry_after)
            await asyncio.sleep(e.retry_after)


def _tg_len(text: str) -> int:
    """Length in UTF-16 code units, the unit of Telegram's entity offsets: a character outside the BMP
    (most emoji) counts as two. Whichever unit the 4096 limit uses, a text that fits by this count fits."""
    return len(text) + sum(ch > "\uffff" for ch in text)


def _pieces(text: str, render: Callable[[str], str]) -> Iterator[str]:
    """Cuts text into non-empty pieces whose rendered form fits in one Telegram message. A piece ends at
    a line break when its second half has one, otherwise where the limit falls."""
    text = text.rstrip()
    while text:
        n = min(len(text), MAX_TG_LEN)
        # `_prose_html` can expand 3 chars (`&`) to 18 chars (`<code>&amp;</code>`), a 6x ratio, so
        # shrinking by over // 6 never overshoots past the largest prefix that fits.
        while (over := _tg_len(render(text[:n])) - MAX_TG_LEN) > 0:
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


def _answer_html(text: str) -> list[str]:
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
        for piece in _pieces(raw, render):
            rendered = render(piece)
            if messages and _tg_len(messages[-1]) + 1 + _tg_len(rendered) <= MAX_TG_LEN:
                messages[-1] += "\n" + rendered
            else:
                messages.append(rendered)
    return messages


async def send_answer(bot: Bot, chat_id: int, topic_id: int | None, text: str) -> None:
    """Sends an answer of the model. Fenced code blocks and inline code become Telegram entities; the
    rest is sent as written."""
    for message in _answer_html(text):
        await _send(bot, SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=message, parse_mode="HTML"))


async def _reply(bot: Bot, msg: Message, text: str) -> None:
    """A plain-text reply of the bot itself, in as many messages as it needs."""
    for piece in _pieces(text, str):
        await _send(bot, msg.answer(piece))


# --- Progress message: what the agent is doing, while it does it ---

_TAG_RE = re.compile(r"<[^>]+>")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _one_line(text: str, limit: int = THOUGHT_CHARS) -> str:
    return _clip(" ".join(text.split()), limit)


def _rendered_tg_len(markup: str) -> int:
    """Length Telegram counts against MAX_TG_LEN: visible characters after HTML tag and entity parsing."""
    return _tg_len(html.unescape(_TAG_RE.sub("", markup)))


def _secret_values(cfg: Config) -> tuple[str, ...]:
    """Known token/key strings from config.json to scrub before displaying thinking text in chat."""
    candidates = [
        cfg.telegram_bot_token,
        cfg.cpa_api_key,
        cfg.ha_token,
        cfg.tralha_api_token,
        cfg.groq_api_key,
        cfg.elevenlabs_api_key,
        cfg.nabu_api_key,
        cfg.raw["browser"]["vnc_password"],
        cfg.raw["xai"]["api_key"],
    ]
    return tuple(s for s in candidates if len(s) >= 8)


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, "<REDACTED>")
    return text


def _who(ev: dict) -> str:
    # "agent" is None for the main agent, else the id of the Agent call that spawned the subagent.
    return "" if ev["agent"] is None else "[subagente] "


def _plural(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


def _format_duration(seconds: float) -> str:
    secs = max(1, round(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    return f"{mins}m {rem}s" if rem else f"{mins}m"


class Progress:
    """The one message that shows thinking paragraphs in an expanded blockquote with a summary line
    at the top while the turn runs. On finish(), it collapses into an expandable blockquote and
    places the reply right below it in the same message when it fits."""

    def __init__(self, bot: Bot, chat_id: int, topic_id: int | None, cfg: Config) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._topic_id = topic_id
        self._secrets = _secret_values(cfg)
        self._started = time.monotonic()
        self._paragraphs: list[str] = []
        self._thought_count = 0
        self._tool_count = 0
        self._tool_errors = 0
        # The newest text of the main agent. It becomes a narration paragraph when anything follows it;
        # the text a turn ends with is the answer.
        self._held: str | None = None
        self._seen_user = False
        self._message_id: int | None = None
        self._shown = ""
        self._dirty = asyncio.Event()
        self._ended = asyncio.Event()
        self._writer = asyncio.create_task(self._write_loop())

    def add(self, ev: dict) -> None:
        """Takes one event of the turn. No I/O happens here."""
        match ev["type"]:
            case "thinking":
                self._commit_narration()
                self._thought_count += 1
                thought = _one_line(_scrub(ev["text"], self._secrets), THOUGHT_CHARS)
                who = html.escape(_who(ev), quote=False)
                para = f"<i>{who}{html.escape(thought, quote=False)}</i>" if thought else f"<i>{who}pensando…</i>"
                self._paragraphs.append(para)
                self._dirty.set()
            case "tool_use":
                self._commit_narration()
                self._tool_count += 1
                if self._paragraphs:
                    self._dirty.set()
            case "tool_result" if ev["is_error"]:
                self._tool_errors += 1
                if self._paragraphs:
                    self._dirty.set()
            case "text" if ev["text"].strip() and ev["agent"] is None:
                self._commit_narration()
                self._held = ev["text"]
            case "text" if ev["text"].strip():
                self._commit_narration()
                line = _one_line(_scrub(ev["text"], self._secrets), LINE_CHARS)
                who = html.escape(_who(ev), quote=False)
                self._paragraphs.append(f"{who}{html.escape(line, quote=False)}")
                self._dirty.set()
            # The first user event is the message this turn answers; a later one was steered into it.
            case "user" if self._seen_user:
                self._commit_narration()
                line = _one_line(ev["text"], LINE_CHARS)
                self._paragraphs.append(f"<b>» nova mensagem:</b> {html.escape(line, quote=False)}")
                self._dirty.set()
            case "user":
                self._seen_user = True

    def _commit_narration(self) -> None:
        if self._held is not None:
            text = _scrub(self._held, self._secrets)
            lines = [_clip(line.rstrip(), LINE_CHARS) for line in text.splitlines() if line.strip()]
            if lines:
                self._paragraphs.append(html.escape("\n".join(lines), quote=False))
            self._held = None
            self._dirty.set()

    def _summary(self, *, finished: bool) -> str:
        parts = ["✦ <b>pensou</b>" if finished else "⏳ <b>pensando</b>"]
        if self._thought_count > 1:
            parts.append(_plural(self._thought_count, "passo", "passos"))
        if self._tool_count:
            tool_part = _plural(self._tool_count, "ação", "ações")
            if self._tool_errors:
                tool_part += f" ({_plural(self._tool_errors, 'erro', 'erros')})"
            parts.append(tool_part)
        parts.append(_format_duration(time.monotonic() - self._started))
        return " · ".join(parts)

    def _render_quote(self, *, collapsed: bool, budget: int) -> str:
        header = self._summary(finished=collapsed)
        room = budget - HEADER_ROOM
        kept: list[str] = []
        for para in reversed(self._paragraphs):
            cost = _rendered_tg_len(para) + 2
            if kept and room - cost < 0:
                break
            room -= cost
            kept.append(para)
        dropped = len(self._paragraphs) - len(kept)
        parts = [header]
        if dropped:
            parts.append(f"<i>… {dropped} anteriores omitidos</i>")
        parts.extend(reversed(kept))
        opener = QUOTE_COLLAPSED if collapsed else QUOTE_EXPANDED
        return f"{opener}" + "\n\n".join(parts) + QUOTE_CLOSE

    async def _write_loop(self) -> None:
        while True:
            await self._dirty.wait()
            if self._ended.is_set():
                return
            self._dirty.clear()
            if not self._paragraphs:
                continue
            await self._write(self._render_quote(collapsed=False, budget=MAX_TG_LEN))
            # Nothing more is written for EDIT_INTERVAL, unless the turn ends first.
            try:
                await asyncio.wait_for(self._ended.wait(), timeout=EDIT_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def _write(self, text: str) -> None:
        """Makes the Telegram message show `text`: creates it on the first write, edits it afterwards."""
        if text == self._shown:
            return
        if self._message_id is None:
            sent = await _send(self._bot, SendMessage(
                chat_id=self._chat_id,
                message_thread_id=self._topic_id,
                text=text,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                disable_notification=True,
            ))
            self._message_id = sent.message_id
        else:
            await _send(self._bot, EditMessageText(
                chat_id=self._chat_id,
                message_id=self._message_id,
                text=text,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ))
        self._shown = text

    async def finish(self, answer: str, answer_msgs: list[str]) -> list[str]:
        """Stops live updates, collapses the blockquote, and appends the reply below it in the same
        message when it fits. Returns any remaining answer messages that still need to be sent."""
        self._ended.set()
        self._dirty.set()
        await self._writer
        if self._held is not None and self._held.strip() != answer.strip():
            self._commit_narration()
        if not self._paragraphs:
            return answer_msgs
        if answer_msgs:
            first_len = _rendered_tg_len(answer_msgs[0])
            quote_budget = MAX_TG_LEN - first_len - 2
            if quote_budget >= HEADER_ROOM + 200:
                quote = self._render_quote(collapsed=True, budget=quote_budget)
                combined = f"{quote}\n\n{answer_msgs[0]}"
                if _rendered_tg_len(combined) <= MAX_TG_LEN:
                    await self._write(combined)
                    return answer_msgs[1:]
        await self._write(self._render_quote(collapsed=True, budget=MAX_TG_LEN))
        return answer_msgs

    def stop(self) -> None:
        """Ends the writer task when the handler leaves without finish(). After finish() it does nothing."""
        if self._writer.done():
            # Retrieve an exception from a mid-turn writer failure if finish() was never reached
            # (e.g. collect_turn_output raised) so Python does not warn on GC.
            if not self._writer.cancelled():
                exc = self._writer.exception()
                if exc is not None:
                    log.error("Progress writer failed before stop", exc_info=exc)
        else:
            self._writer.cancel()


# --- The bot ---


def build_telegram_bot(cfg: Config) -> tuple[Bot, Dispatcher]:
    # Only the bot token comes from the startup config; every update reads config.json again.
    bot = Bot(token=cfg.telegram_bot_token)
    dp = Dispatcher()
    # aiogram runs every update as its own task; this serializes resolving and starting a chat's conversation.
    chat_locks: dict[str, asyncio.Lock] = {}
    # Handlers that are collecting each conversation's output. A message steered into a turn that one of
    # them already follows needs no second collector.
    collecting: Counter[str] = Counter()

    @dp.errors()
    async def on_error(event: ErrorEvent) -> None:
        log.error("Telegram handler failed", exc_info=event.exception)
        # Only message handlers are registered, so the update that failed is a message.
        msg = event.update.message
        if _allowed(load_config(), msg) is None:
            return
        await _reply(bot, msg, f"erro: {type(event.exception).__name__}: {event.exception}")

    @dp.message(Command("new"))
    async def cmd_new(msg: Message) -> None:
        if _allowed(load_config(), msg) is None:
            return
        ck = _chat_key(msg)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            st = db.get_chat_state(ck)
            if st is not None and st["active_conversation_id"] is not None:
                await stop_turn(st["active_conversation_id"])
            db.set_chat_state(ck, clear_conversation=True)
        await msg.answer("nova sessão.")

    @dp.message(Command("stop"))
    async def cmd_stop(msg: Message) -> None:
        if _allowed(load_config(), msg) is None:
            return
        st = db.get_chat_state(_chat_key(msg))
        conv_id = None if st is None else st["active_conversation_id"]
        if conv_id is None or not await stop_turn(conv_id):
            await msg.answer("nada rodando.")
            return
        await msg.answer("parado.")

    # Short aliases for the proxy's LiteLLM model groups. A bare name ("quality-first") maps to the group id;
    # a full id ("groups/uncensored" or a concrete model) passes through unchanged.
    MODE_ALIASES: dict[str, str] = {
        "quality-first": "groups/quality-first",
        "speed-first": "groups/speed-first",
        "heavy-thinkers": "groups/heavy-thinkers",
        "helpers": "groups/helpers",
        "uncensored": "groups/uncensored",
        "quality": "groups/quality-first",
        "speed": "groups/speed-first",
        "heavy": "groups/heavy-thinkers",
    }

    @dp.message(Command("mode"))
    async def cmd_mode(msg: Message, command: CommandObject) -> None:
        cfg = load_config()
        if _allowed(cfg, msg) is None:
            return
        ck = _chat_key(msg)
        st = db.get_chat_state(ck)
        cur = cfg.default_model if st is None or st["model"] is None else st["model"]
        # args is None when the command came without an argument.
        if command.args is None:
            aliases = "\n".join(f"- {a} -> {g}" for a, g in MODE_ALIASES.items())
            await _reply(bot, msg, f"atual: {cur}\n\nmodos:\n{aliases}\n\nuso: /mode <modo|id>")
            return
        arg = command.args.strip()
        chosen = MODE_ALIASES.get(arg, arg)
        db.set_chat_state(ck, model=chosen)
        if chosen == arg:
            await msg.answer(f"modo: {chosen}")
        else:
            await msg.answer(f"modo: {arg} -> {chosen}")

    @dp.message(Command("model"))
    async def cmd_model(msg: Message, command: CommandObject) -> None:
        cfg = load_config()
        if _allowed(cfg, msg) is None:
            return
        ck = _chat_key(msg)
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{cfg.cpa_base_url}/v1/models",
                headers={"Authorization": f"Bearer {cfg.cpa_api_key}"},
            )
        r.raise_for_status()
        models = [m["id"] for m in r.json()["data"]]
        # args is None when the command came without an argument.
        if command.args is None:
            st = db.get_chat_state(ck)
            # chat_state.model is NULL until /model sets it; such a chat follows the config default.
            cur = cfg.default_model if st is None or st["model"] is None else st["model"]
            listing = "\n".join(f"- {m}" for m in models)
            await _reply(bot, msg, f"atual: {cur}\n\ndisponíveis:\n{listing}\n\nuso: /model <id>")
            return
        chosen = command.args.strip()
        db.set_chat_state(ck, model=chosen)
        # The proxy serves ids that its /v1/models leaves out (claude-haiku-5-5 is one), so the listing
        # cannot reject an id: an unlisted one is stored and the user is told.
        if chosen in models:
            await msg.answer(f"modelo: {chosen}")
        else:
            await msg.answer(f"modelo: {chosen}\n(não está na lista do proxy: se ele não existir, o próximo turno responde com o erro)")

    @dp.message(Command("cron"))
    async def cmd_cron(msg: Message) -> None:
        if _allowed(load_config(), msg) is None:
            return
        jobs = db.list_cron_jobs()
        if not jobs:
            await msg.answer("nenhum cron.")
            return
        lines = []
        for j in jobs:
            flag = "ON" if j["enabled"] else "OFF"
            sched = j["run_at"] if j["kind"] == "once" else j["schedule_expr"]
            # next_run_at is NULL on a disabled one-shot, last_status until the first run, model when
            # the job follows the config default.
            nxt = "-" if j["next_run_at"] is None else datetime.fromtimestamp(j["next_run_at"], tz=TZ).strftime("%d/%m %H:%M")
            last = "-" if j["last_status"] is None else j["last_status"]
            model = "padrão" if j["model"] is None else j["model"]
            lines.append(
                f"[{flag}] {j['id']} | {j['name']} ({j['kind']}: {sched}) próx: {nxt} | último: {last}"
                f" | alvo: {j['deliver_chat_id']} | modelo: {model}"
            )
        await _reply(bot, msg, "\n".join(lines))

    @dp.message(Command("status"))
    async def cmd_status(msg: Message) -> None:
        cfg = load_config()
        if _allowed(cfg, msg) is None:
            return
        st = db.get_chat_state(_chat_key(msg))
        cur_model = cfg.default_model if st is None or st["model"] is None else st["model"]
        conv_id = None if st is None else st["active_conversation_id"]
        running = conv_id is not None and is_running(conv_id)
        sess_label = "(nova)" if conv_id is None else conv_id
        await msg.answer(f"pris online\nmodelo: {cur_model}\nsessão: {sess_label}\nrodando: {running}")

    @dp.message(F.text | F.caption | F.photo | F.voice | F.audio | F.document)
    async def handle_message(msg: Message) -> None:
        cfg = load_config()
        user_name = _allowed(cfg, msg)
        if user_name is None:
            return

        ck = _chat_key(msg)
        tid = _topic_id(msg)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            st = db.get_chat_state(ck)
            conv_id = None if st is None else st["active_conversation_id"]
            model = cfg.default_model if st is None or st["model"] is None else st["model"]

            if conv_id is not None and not is_running(conv_id):
                now = time.time()
                last = db.get_conversation(conv_id)["last_activity_at"]
                last_dt = datetime.fromtimestamp(last, tz=TZ)
                now_dt = datetime.fromtimestamp(now, tz=TZ)
                reset_today = now_dt.replace(hour=cfg.reset_at_hour, minute=0, second=0, microsecond=0)
                if (now - last) > cfg.reset_idle_minutes * 60 or last_dt < reset_today <= now_dt:
                    conv_id = None

            conversation_id = str(uuid.uuid4()) if conv_id is None else conv_id
            uploads_dir = ensure_conv_dirs(conversation_id) / "uploads"

            # Text and caption are optional in the Bot API: a bare photo, voice note or file has neither.
            if msg.text is not None:
                text = msg.text.strip()
            elif msg.caption is not None:
                text = msg.caption.strip()
            else:
                text = ""
            images: list[dict] = []
            attached_files: list[tuple[str, Path]] = []

            if msg.voice is not None or msg.audio is not None:
                # A voice note is always Ogg/Opus. An audio file's name is optional in the Bot API.
                media = msg.audio if msg.voice is None else msg.voice
                if msg.voice is not None:
                    audio_name = "voice.ogg"
                elif msg.audio.file_name is None:
                    audio_name = "audio.mp3"
                else:
                    audio_name = msg.audio.file_name
                audio_suffix = Path(audio_name).suffix
                local_audio = uploads_dir / f"{uuid.uuid4().hex}{audio_suffix if audio_suffix else '.mp3'}"
                await bot.download(media, destination=local_audio)
                transcript = await transcribe_groq(cfg, local_audio)
                text = load_prompt("audio-transcript", text=text, transcript=transcript) if text else transcript
                if msg.audio is not None:
                    attached_files.append((audio_name, local_audio))
                    if not text:
                        text = load_prompt("file-no-caption", name=audio_name)

            if msg.photo:
                photo = msg.photo[-1]
                local_img = uploads_dir / f"{uuid.uuid4().hex}.jpg"
                await bot.download(photo, destination=local_img)
                b64 = base64.b64encode(local_img.read_bytes()).decode("ascii")
                images.append({"media_type": "image/jpeg", "data": b64})
                attached_files.append((local_img.name, local_img))
                if not text:
                    text = load_prompt("photo-no-caption")

            if msg.document:
                doc = msg.document
                # A document's file_name is optional in the Bot API.
                orig = "file" if doc.file_name is None else doc.file_name
                safe_suffix = Path(orig).suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", Path(orig).suffix) else ""
                local_doc = uploads_dir / f"{uuid.uuid4().hex}{safe_suffix}"
                await bot.download(doc, destination=local_doc)
                if doc.mime_type in ("image/png", "image/jpeg"):
                    b64 = base64.b64encode(local_doc.read_bytes()).decode("ascii")
                    images.append({"media_type": doc.mime_type, "data": b64})
                attached_files.append((orig, local_doc))
                if not text:
                    text = load_prompt("file-no-caption", name=orig)

            if not text:
                # Only a voice note without caption whose transcript came back empty gets here.
                log.warning("Empty transcript: chat %s, message %s", msg.chat.id, msg.message_id)
                await msg.answer("não entendi o áudio.")
                return

            prompt = text
            if attached_files:
                prompt = load_prompt(
                    "attached-files",
                    text=prompt,
                    files="\n".join(load_prompt("attached-file", path=str(path), name=name) for name, path in attached_files),
                )
            # Telegram fills quote / reply_to_message only when the user replied to something. In a forum
            # topic every message replies to the topic's service message, which has no text.
            quoted = ""
            if msg.quote is not None:
                quoted = msg.quote.text
            elif msg.reply_to_message is not None:
                if msg.reply_to_message.text is not None:
                    quoted = msg.reply_to_message.text
                elif msg.reply_to_message.caption is not None:
                    quoted = msg.reply_to_message.caption
            if quoted:
                prompt = load_prompt("reply-context", quoted=quoted, text=prompt)
            # A group has several speakers, and a message steered into a running turn does not change
            # the speaker named in that turn's system prompt.
            if msg.chat.type != "private":
                prompt = load_prompt("telegram-sender", user_name=user_name, text=prompt)

            started = await start_or_steer(
                cfg,
                conversation_id,
                source="telegram",
                user_name=user_name,
                prompt=prompt,
                images=images,
                user_event={"type": "user", "text": text, "images": [], "files": [], "at": time.time()},
                model=model,
            )
            db.set_chat_state(ck, active_conversation_id=conversation_id)

            # The handler that follows this turn shows the steered message in its progress message and
            # delivers the answer. A turn that the web chat started has no such handler: this one follows it.
            if started.steered and collecting[conversation_id] > 0:
                return
            collecting[conversation_id] += 1

        typing_stop = asyncio.Event()

        async def _typing_loop() -> None:
            while not typing_stop.is_set():
                try:
                    await bot.send_chat_action(
                        chat_id=msg.chat.id,
                        action="typing",
                        message_thread_id=tid,
                    )
                except TelegramAPIError:
                    # The indicator is cosmetic; a failed one must not cost the user the answer.
                    log.exception("typing action failed")
                try:
                    await asyncio.wait_for(typing_stop.wait(), timeout=4.0)
                except asyncio.TimeoutError:
                    pass

        typing_task = asyncio.create_task(_typing_loop())
        progress = Progress(bot, msg.chat.id, tid, cfg)
        try:
            out = await collect_turn_output(started, on_event=progress.add)
            answer_msgs = _answer_html(out.text)
            remaining_answers = answer_msgs
            try:
                remaining_answers = await progress.finish(out.text, answer_msgs)
            except TelegramAPIError:
                # The progress message only mirrors the turn. When Telegram refuses a write to it (the
                # user deleted it, for one), the answer below is still delivered in full.
                log.exception("Progress message of conversation %s failed", conversation_id)
        finally:
            progress.stop()
            collecting[conversation_id] -= 1
            typing_stop.set()
            await typing_task

        for message in remaining_answers:
            await _send(bot, SendMessage(chat_id=msg.chat.id, message_thread_id=tid, text=message, parse_mode="HTML"))
        if out.error is not None:
            log.error("Turn of conversation %s failed: %s", conversation_id, out.error)
            await _reply(bot, msg, f"erro: {out.error}")

        for fp in out.files:
            fobj = FSInputFile(str(fp))
            suf = fp.suffix.lower()
            try:
                if suf in (".jpg", ".jpeg", ".png", ".webp"):
                    await _send(bot, msg.answer_photo(fobj))
                elif suf in (".mp3", ".m4a"):
                    await _send(bot, msg.answer_audio(fobj))
                elif suf in (".ogg", ".opus"):
                    await _send(bot, msg.answer_voice(fobj))
                else:
                    await _send(bot, msg.answer_document(fobj))
            except TelegramAPIError as e:
                # One rejected file must not cost the user the remaining ones.
                log.exception("Failed to send %s", fp)
                await msg.answer(f"falha ao enviar {fp.name}: {e}")

        # A /stop or a steering message ends a turn without an answer; that is not worth a notice.
        if not answer_msgs and out.error is None and not out.files and not out.interrupted:
            await msg.answer("(o turno terminou sem resposta)")

    return bot, dp


async def setup_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands([
        BotCommand(command="new", description="Nova sessão"),
        BotCommand(command="stop", description="Parar execução atual"),
        BotCommand(command="model", description="Ver ou trocar modelo"),
        BotCommand(command="mode", description="Trocar modo (grupo de modelos)"),
        BotCommand(command="cron", description="Listar agendamentos"),
        BotCommand(command="status", description="Status da Pris"),
    ])
