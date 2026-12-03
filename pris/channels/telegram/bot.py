import asyncio
import base64
import hashlib
import logging
import re
import time
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import EditMessageText, SendAudio, SendDocument, SendMessage, SendPhoto, SendVoice
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User as TgUser,
)

from pris.channels.telegram.format import (
    MAX_TG_LEN,
    answer_html,
    clip,
    pieces,
    reply_plain,
    send_api,
    send_brain_notice,
    tg_len,
)
from pris.channels.telegram.progress import Progress
from pris.core import db
from pris.core.commands import (
    COMMAND_RE,
    KNOWN_COMMANDS,
    Choice,
    CommandResult,
    execute_command,
    parse_command,
)
from pris.core.config import Config, User, load_config, load_prompt
from pris.core.runtime import Started, collect_turn_output, ensure_conv_dirs, is_running, start_or_steer
from pris.core.speech import transcribe_groq

log = logging.getLogger("pris.telegram")

# Bot API cap for InlineKeyboardButton.callback_data (UTF-8 bytes).
MAX_CALLBACK_BYTES = 64
MAX_CALLBACK_TOKENS = 512

# Handlers and post-restart continuations that are collecting each conversation's output. A message steered
# into a turn that one of them already follows needs no second collector.
_collecting: Counter[str] = Counter()


def _topic_id(msg: Message) -> int | None:
    # A plain reply in a non-forum supergroup also carries message_thread_id; only is_topic_message marks a topic.
    return msg.message_thread_id if msg.is_topic_message else None


def _chat_key(msg: Message) -> str:
    tid = _topic_id(msg)
    return f"{msg.chat.id}:{tid}" if tid else str(msg.chat.id)


def _allowed_user(cfg: Config, user: TgUser | None) -> User | None:
    """The configured user matching this Telegram sender; None for anybody else."""
    # The Bot API leaves the sender out of messages sent on behalf of a channel.
    if user is None:
        return None
    return cfg.user_by_telegram_id(user.id)


async def deliver_turn_to_chat(
    bot: Bot,
    cfg: Config,
    chat_id: int,
    topic_id: int | None,
    started: Started,
) -> None:
    conversation_id = started.conversation_id
    typing_stop = asyncio.Event()

    async def _typing_loop() -> None:
        while not typing_stop.is_set():
            try:
                await bot.send_chat_action(
                    chat_id=chat_id,
                    action="typing",
                    message_thread_id=topic_id,
                )
            except TelegramAPIError:
                # The indicator is cosmetic; a failed one must not cost the user the answer.
                log.exception("typing action failed")
            try:
                await asyncio.wait_for(typing_stop.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                pass

    typing_task = asyncio.create_task(_typing_loop())
    progress = Progress(bot, chat_id, topic_id, cfg)
    try:
        out = await collect_turn_output(started, on_event=progress.add)
        answer_msgs = answer_html(out.text)
        remaining_answers = answer_msgs
        try:
            remaining_answers = await progress.finish(out.text, answer_msgs)
        except TelegramAPIError:
            # The progress message only mirrors the turn. When Telegram refuses a write to it (the
            # user deleted it, for one), the answer below is still delivered in full.
            log.exception("Progress message of conversation %s failed", conversation_id)
    finally:
        progress.stop()
        typing_stop.set()
        await typing_task

    for message in remaining_answers:
        await send_api(bot, SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=message, parse_mode="HTML"))
    if out.error is not None:
        log.error("Turn of conversation %s failed: %s", conversation_id, out.error)
        for chunk in pieces(f"error: {out.error}", str):
            await send_api(bot, SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=chunk))

    for fp in out.files:
        fobj = FSInputFile(str(fp))
        suf = fp.suffix.lower()
        try:
            if suf in (".jpg", ".jpeg", ".png", ".webp"):
                await send_api(bot, SendPhoto(chat_id=chat_id, message_thread_id=topic_id, photo=fobj))
            elif suf in (".mp3", ".m4a"):
                await send_api(bot, SendAudio(chat_id=chat_id, message_thread_id=topic_id, audio=fobj))
            elif suf in (".ogg", ".opus"):
                await send_api(bot, SendVoice(chat_id=chat_id, message_thread_id=topic_id, voice=fobj))
            else:
                await send_api(bot, SendDocument(chat_id=chat_id, message_thread_id=topic_id, document=fobj))
        except TelegramAPIError as e:
            # One rejected file must not cost the user the remaining ones.
            log.exception("Failed to send %s", fp)
            await send_api(
                bot,
                SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=f"failed to send {fp.name}: {e}"),
            )

    # A /stop or a steering message ends a turn without an answer; that is not worth a notice.
    if not answer_msgs and out.error is None and not out.files and not out.interrupted:
        await send_api(bot, SendMessage(chat_id=chat_id, message_thread_id=topic_id, text="(turn ended with no reply)"))

    for ev in out.brain:
        await send_brain_notice(bot, chat_id, topic_id, ev)


async def run_continuation(
    bot: Bot,
    cfg: Config,
    chat_key: str,
    conversation_id: str,
    user: User,
    prompt: str,
) -> None:
    match = re.fullmatch(r"(-?\d+)(?::(\d+))?", chat_key)
    if match is None:
        raise ValueError(f"invalid telegram chat_key: {chat_key!r}")
    chat_id = int(match.group(1))
    topic_id = None if match.group(2) is None else int(match.group(2))
    st = db.get_chat_state(chat_key)
    # This chat's /model and /effort overrides. None: no override, the turn uses the agent profile's value.
    model = None if st is None else st["model"]
    effort = None if st is None else st["effort"]
    started = await start_or_steer(
        cfg,
        conversation_id,
        source="telegram",
        user_name=user.name,
        full_access=user.full_access,
        prompt=prompt,
        images=[],
        user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
        model=model,
        effort=effort,
    )
    if started.steered and _collecting[conversation_id] > 0:
        return
    _collecting[conversation_id] += 1
    try:
        await deliver_turn_to_chat(bot, cfg, chat_id, topic_id, started)
    finally:
        _collecting[conversation_id] -= 1


def build_telegram_bot(cfg: Config) -> tuple[Bot, Dispatcher]:
    if cfg.telegram is None:
        raise RuntimeError("telegram is not configured")
    # Only the bot token comes from the startup config; every update reads config.json again.
    bot = Bot(token=cfg.telegram.bot_token)
    dp = Dispatcher()
    # aiogram runs every update as its own task; this serializes resolving and starting a chat's conversation.
    chat_locks: dict[str, asyncio.Lock] = {}
    # Short-token table for commands whose "cmd:<command>" exceeds Telegram's 64-byte callback_data limit.
    callback_tokens: dict[str, str] = {}

    def _encode_cmd(command: str) -> str:
        direct = f"cmd:{command}"
        if len(direct.encode("utf-8")) <= MAX_CALLBACK_BYTES:
            return direct
        tok = hashlib.blake2s(command.encode("utf-8"), digest_size=8).hexdigest()
        if tok not in callback_tokens and len(callback_tokens) >= MAX_CALLBACK_TOKENS:
            del callback_tokens[next(iter(callback_tokens))]
        callback_tokens[tok] = command
        return f"cmd:@{tok}"

    def _decode_cmd(data: str) -> str | None:
        payload = data.removeprefix("cmd:")
        if payload.startswith("@"):
            # Token map is in-memory; buttons from before a restart resolve to None.
            return callback_tokens.get(payload[1:])
        return payload

    def _choices_markup(choices: tuple[Choice, ...]) -> InlineKeyboardMarkup | None:
        if not choices:
            return None
        buttons = [
            InlineKeyboardButton(text=c.label, callback_data=_encode_cmd(c.command))
            for c in choices
        ]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _exec_command(cur_cfg: Config, ck: str, cmd: str, args: str) -> CommandResult:
        st = db.get_chat_state(ck)
        conv_id = None if st is None else st["active_conversation_id"]
        return await execute_command(cur_cfg, cmd, args, chat_key=ck, active_conversation_id=conv_id)

    async def _deliver_turn(cur_cfg: Config, msg: Message, tid: int | None, started: Started) -> None:
        try:
            await deliver_turn_to_chat(bot, cur_cfg, msg.chat.id, tid, started)
        finally:
            _collecting[started.conversation_id] -= 1

    @dp.errors()
    async def on_error(event: ErrorEvent) -> None:
        log.error("Telegram handler failed", exc_info=event.exception)
        cur_cfg = load_config()
        if event.update.message is not None:
            msg = event.update.message
            if _allowed_user(cur_cfg, msg.from_user) is None:
                return
            await reply_plain(bot, msg, f"error: {type(event.exception).__name__}: {event.exception}")
        elif event.update.callback_query is not None:
            cb = event.update.callback_query
            if _allowed_user(cur_cfg, cb.from_user) is None:
                return
            await cb.answer(clip(f"error: {type(event.exception).__name__}: {event.exception}", 200), show_alert=True)

    @dp.message(F.text.regexp(COMMAND_RE))
    async def handle_command(msg: Message) -> None:
        cur_cfg = load_config()
        user = _allowed_user(cur_cfg, msg.from_user)
        if user is None:
            return
        cmd, args = parse_command(msg.text)
        ck = _chat_key(msg)
        tid = _topic_id(msg)
        if cmd in ("new", "undo", "retry"):
            started: Started | None = None
            async with chat_locks.setdefault(ck, asyncio.Lock()):
                res = await _exec_command(cur_cfg, ck, cmd, args)
                if res.retry is not None:
                    if res.reply:
                        await reply_plain(bot, msg, res.reply)
                    if res.brain is not None:
                        await send_brain_notice(bot, msg.chat.id, tid, res.brain)
                    st = db.get_chat_state(ck)
                    # This chat's /model and /effort overrides. None: no override, the turn uses the agent profile's value.
                    model = None if st is None else st["model"]
                    effort = None if st is None else st["effort"]
                    started = await start_or_steer(
                        cur_cfg,
                        res.retry.conversation_id,
                        source="telegram",
                        user_name=user.name,
                        full_access=user.full_access,
                        prompt=res.retry.prompt,
                        images=res.retry.images,
                        user_event=res.retry.user_event,
                        model=model,
                        effort=effort,
                    )
                    _collecting[res.retry.conversation_id] += 1
            if started is not None:
                await _deliver_turn(cur_cfg, msg, tid, started)
                return
        else:
            res = await _exec_command(cur_cfg, ck, cmd, args)
        await reply_plain(bot, msg, res.reply, reply_markup=_choices_markup(res.choices))
        if res.brain is not None:
            await send_brain_notice(bot, msg.chat.id, tid, res.brain)

    @dp.callback_query(F.data.startswith("cmd:"))
    async def handle_callback(callback: CallbackQuery) -> None:
        cur_cfg = load_config()
        if _allowed_user(cur_cfg, callback.from_user) is None:
            await callback.answer()
            return
        # Bot API may deliver an InaccessibleMessage or None if the original message is too old or deleted.
        if not isinstance(callback.message, Message):
            await callback.answer("message unavailable.", show_alert=True)
            return
        command_text = _decode_cmd(callback.data)
        if command_text is None:
            await callback.answer("button expired, run command again.", show_alert=True)
            return
        parsed = parse_command(command_text)
        if parsed is None:
            raise ValueError(f"Invalid callback command: {command_text!r}")
        cmd, args = parsed
        msg = callback.message
        ck = _chat_key(msg)
        if cmd in ("new", "undo", "retry"):
            async with chat_locks.setdefault(ck, asyncio.Lock()):
                res = await _exec_command(cur_cfg, ck, cmd, args)
        else:
            res = await _exec_command(cur_cfg, ck, cmd, args)
        markup = _choices_markup(res.choices)
        if tg_len(res.reply) <= MAX_TG_LEN:
            if res.reply != msg.text or markup != msg.reply_markup:
                await send_api(bot, EditMessageText(
                    chat_id=msg.chat.id,
                    message_id=msg.message_id,
                    text=res.reply,
                    reply_markup=markup,
                ))
        else:
            chunks = list(pieces(res.reply, str))
            await send_api(bot, EditMessageText(
                chat_id=msg.chat.id,
                message_id=msg.message_id,
                text=chunks[0],
                reply_markup=None,
            ))
            for i, chunk in enumerate(chunks[1:], start=1):
                chunk_markup = markup if i == len(chunks) - 1 else None
                await send_api(bot, msg.answer(chunk, reply_markup=chunk_markup))
        if res.brain is not None:
            await send_brain_notice(bot, msg.chat.id, _topic_id(msg), res.brain)
        await callback.answer()

    @dp.message(F.text | F.caption | F.photo | F.voice | F.audio | F.document)
    async def handle_message(msg: Message) -> None:
        cur_cfg = load_config()
        user = _allowed_user(cur_cfg, msg.from_user)
        if user is None:
            return

        ck = _chat_key(msg)
        tid = _topic_id(msg)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            st = db.get_chat_state(ck)
            conv_id = None if st is None else st["active_conversation_id"]
            # This chat's /model and /effort overrides. None: no override, the turn uses the agent profile's value.
            model = None if st is None else st["model"]
            effort = None if st is None else st["effort"]

            if conv_id is not None and not is_running(conv_id):
                now = time.time()
                last = db.get_conversation(conv_id)["last_activity_at"]
                last_dt = datetime.fromtimestamp(last, tz=cur_cfg.timezone)
                now_dt = datetime.fromtimestamp(now, tz=cur_cfg.timezone)
                reset_today = now_dt.replace(hour=cur_cfg.session_reset.at_hour, minute=0, second=0, microsecond=0)
                if (now - last) > cur_cfg.session_reset.idle_minutes * 60 or last_dt < reset_today <= now_dt:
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
            image_names: list[str] = []
            attached_files: list[tuple[str, Path]] = []
            event_files: list[dict[str, str]] = []

            if msg.voice is not None or msg.audio is not None:
                if cur_cfg.speech is None or cur_cfg.speech.groq_api_key is None:
                    await send_api(bot, msg.answer("STT is not configured."))
                    return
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
                transcript = await transcribe_groq(cur_cfg, local_audio)
                text = load_prompt("audio-transcript", text=text, transcript=transcript) if text else transcript
                if msg.audio is not None:
                    attached_files.append((audio_name, local_audio))
                    event_files.append({"name": audio_name, "stored": local_audio.name})
                    if not text:
                        text = load_prompt("file-no-caption", name=audio_name)

            if msg.photo:
                photo = msg.photo[-1]
                local_img = uploads_dir / f"{uuid.uuid4().hex}.jpg"
                await bot.download(photo, destination=local_img)
                b64 = base64.b64encode(local_img.read_bytes()).decode("ascii")
                images.append({"media_type": "image/jpeg", "data": b64})
                image_names.append(local_img.name)
                attached_files.append((local_img.name, local_img))
                if not text:
                    text = load_prompt("photo-no-caption")

            if msg.document:
                doc = msg.document
                # A document's file_name is optional in the Bot API.
                orig = "file" if doc.file_name is None else doc.file_name
                if doc.mime_type in ("image/png", "image/jpeg"):
                    # Suffix matches mime_type so /retry derives the right media_type from the stored file.
                    safe_suffix = ".png" if doc.mime_type == "image/png" else ".jpg"
                else:
                    safe_suffix = Path(orig).suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", Path(orig).suffix) else ""
                local_doc = uploads_dir / f"{uuid.uuid4().hex}{safe_suffix}"
                await bot.download(doc, destination=local_doc)
                if doc.mime_type in ("image/png", "image/jpeg"):
                    b64 = base64.b64encode(local_doc.read_bytes()).decode("ascii")
                    images.append({"media_type": doc.mime_type, "data": b64})
                    image_names.append(local_doc.name)
                else:
                    event_files.append({"name": orig, "stored": local_doc.name})
                attached_files.append((orig, local_doc))
                if not text:
                    text = load_prompt("file-no-caption", name=orig)

            if not text:
                # Only a voice note without caption whose transcript came back empty gets here.
                log.warning("Empty transcript: chat %s, message %s", msg.chat.id, msg.message_id)
                await send_api(bot, msg.answer("empty audio transcript."))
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
                prompt = load_prompt("telegram-sender", user_name=user.name, text=prompt)

            started = await start_or_steer(
                cur_cfg,
                conversation_id,
                source="telegram",
                user_name=user.name,
                full_access=user.full_access,
                prompt=prompt,
                images=images,
                user_event={"type": "user", "text": text, "images": image_names, "files": event_files, "at": time.time()},
                model=model,
                effort=effort,
            )
            db.set_chat_state(ck, active_conversation_id=conversation_id)

            # The handler that follows this turn shows the steered message in its progress message and
            # delivers the answer. A turn that the web chat started has no such handler: this one follows it.
            if started.steered and _collecting[conversation_id] > 0:
                return
            _collecting[conversation_id] += 1

        await _deliver_turn(cur_cfg, msg, tid, started)

    return bot, dp


async def setup_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands([BotCommand(command=name, description=desc) for name, desc in KNOWN_COMMANDS])
