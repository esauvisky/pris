import asyncio
import base64
import contextlib
import hashlib
import html
import logging
import re
import shutil
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import (
    CreateForumTopic,
    DeleteMessages,
    EditMessageReplyMarkup,
    EditMessageText,
    ForwardMessages,
    SendAudio,
    SendDocument,
    SendMessage,
    SendPhoto,
    SendRichMessage,
    SendVoice,
    SetMessageReaction,
    SetMySettings,
    TelegramMethod,
)
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    Downloadable,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichMessage,
    LinkPreviewOptions,
    Message,
    ReactionTypeEmoji,
    ReplyParameters,
    User as TgUser,
)
from aiogram.utils.chat_action import ChatActionSender

from pris.channels.telegram.format import (
    MAX_TG_LEN,
    answer_markdown,
    clip,
    one_line,
    pieces,
    reply_plain,
    send_answer,
    send_api,
    tg_len,
)
from pris.channels.telegram.progress import Progress, thinking_draft
from pris.channels.telegram.topics import generate_topic_title
from pris.core import db, decision, users, websessions
from pris.core.commands import (
    COMMAND_RE,
    KNOWN_COMMANDS,
    RESUME_EFFORT,
    Choice,
    CommandResult,
    execute_command,
    parse_command,
)
from pris.core.config import PUBLIC_TELEGRAM_API, Config, load_config, load_prompt
from pris.core.users import Actor, User
from pris.core.runtime import (
    Started,
    can_ask_aside,
    check_rewind,
    collect_turn_output,
    ensure_conv_dirs,
    enqueue,
    fork_conversation,
    is_running,
    load_event_images,
    notify_conversation,
    queue_followers,
    queue_waits,
    rewind_conversation,
    side_question,
    start_or_steer,
    stop_and_wait,
    wrap_carried,
)
from pris.core.speech import transcribe_groq

log = logging.getLogger("pris.telegram")

# Bot API cap for InlineKeyboardButton.callback_data (UTF-8 bytes).
MAX_CALLBACK_BYTES = 64
MAX_CALLBACK_TOKENS = 512

# Handlers and post-restart continuations that are collecting each conversation's output. A message steered
# into a turn that one of them already follows needs no second collector.
_collecting: Counter[str] = Counter()

# Telegram sends an album as one message per item, all with the same media_group_id, and its caption only on
# one of them. A group is held this long after its last item arrives, then handled as one message.
MEDIA_GROUP_DELAY_SECONDS = 0.6

# The largest file Telegram's public Bot API server lets a bot download.
PUBLIC_DOWNLOAD_BYTES = 20 * 1024 * 1024
# A local server answers getFile only after fetching the whole file, which can be 2 GB (4 GB from a Premium account).
LOCAL_DOWNLOAD_SECONDS = 1800

# Live ask_user Telegram messages: qid -> (chat_id, message_id, question_text), plus in-flight send tasks
# so edits always wait for the send to finish and never race.
_question_msgs: dict[str, tuple[int, int, str]] = {}
_question_send_tasks: dict[str, asyncio.Task] = {}
# Option indexes ticked so far in a multi-select question, until Send. Pending questions do not outlive a restart.
_question_picks: dict[str, set[int]] = {}

@dataclass
class _Delivery:
    """A turn whose output a handler is collecting for a chat."""

    conversation_id: str
    # Another conversation's turn ran in the same chat while this one did. Its answer is then sent as a
    # reply, so that it shows which message it answers.
    concurrent: bool = False


# chat key -> the turns being delivered to that chat.
_deliveries: dict[str, list[_Delivery]] = {}


def _overrides(chat_key: str) -> tuple[str | None, str | None]:
    """A chat's /model and /effort overrides; None where it has none."""
    st = db.get_chat_state(chat_key)
    return (None, None) if st is None else (st["model"], st["effort"])


def _all_override_note(topics_on: bool, msg: Message, cmd: str, args: str, reply: str) -> str:
    """A /model or /effort set in All lasts one message: the reply says so."""
    if cmd in ("model", "effort") and args.strip() not in ("", "default") and _opens_topic(topics_on, msg):
        return f"{reply}\n(next message in All only; its topic keeps it)"
    return reply


def _clear_overrides(chat_key: str) -> None:
    """Drops a chat's /model and /effort overrides: All's are spent by the topic they opened."""
    db.clear_chat_override(chat_key, "model")
    db.clear_chat_override(chat_key, "effort")


def _all_refusal(topics_on: bool, msg: Message, cmd: str) -> str | None:
    """The reply to a command that acts on a session, typed in "All": there every message opens a topic, so All has
    no session of its own to stop or retry. None for any other command or place."""
    if not _opens_topic(topics_on, msg):
        return None
    if cmd in ("stop", "retry", "btw", "fork", "queue"):
        return f"turns run in topics here: send /{cmd} in the topic."
    return None


def _opens_topic(topics_on: bool, msg: Message) -> bool:
    """A message typed in the private chat's "All" view while topics are on: the bot opens a topic for it.
    Users cannot create topics themselves (allows_users_to_create_topics is off): Telegram clients do not
    show a bot's rename of a topic the user created, so every topic is created by the bot with its name."""
    return msg.chat.type == "private" and topics_on and _topic_id(msg) is None


async def _acknowledge(bot: Bot, msg: Message) -> None:
    """Shows that a message typed in "All" arrived: its topic can take a while. The reaction goes with the message."""
    await send_api(bot, SetMessageReaction(
        chat_id=msg.chat.id, message_id=msg.message_id, reaction=[ReactionTypeEmoji(emoji="👀")],
    ))


async def _open_topic(bot: Bot, cfg: Config, msgs: list[Message], title_source: str) -> tuple[int, str, list[int]]:
    """Creates a topic named after `title_source` in the private chat of `msgs` (one message, or the items of an
    album) and forwards them into it. Returns (topic id, title, ids of the forwarded messages)."""
    chat_id = msgs[0].chat.id
    title = await generate_topic_title(cfg, title_source)
    topic = await send_api(bot, CreateForumTopic(chat_id=chat_id, name=title))
    tid = topic.message_thread_id
    db.upsert_telegram_topic(chat_id, tid, name=title)
    forwarded = await send_api(bot, ForwardMessages(
        chat_id=chat_id,
        message_thread_id=tid,
        from_chat_id=chat_id,
        message_ids=[m.message_id for m in msgs],
        disable_notification=True,
    ))
    # Telegram skips a message it cannot forward, and the originals are deleted on the strength of their copies.
    if len(forwarded) != len(msgs):
        raise RuntimeError(f"Telegram forwarded {len(forwarded)} of {len(msgs)} messages to topic {tid}")
    return tid, title, [f.message_id for f in forwarded]


async def _delete_originals(bot: Bot, msgs: list[Message]) -> None:
    """Deletes messages typed in "All" that were forwarded to their topic, so that they show in one place."""
    await send_api(bot, DeleteMessages(chat_id=msgs[0].chat.id, message_ids=[m.message_id for m in msgs]))


# The fence lines of an option's preview, which would close the code block that holds it.
_FENCE_LINE = re.compile(r"^[ \t]*`{3,}[^`\n]*(?:\n|\Z)", re.MULTILINE)


def _formatted(text: str) -> str:
    """Text of a question as Telegram Rich Markdown, formatted like an answer."""
    return "\n\n".join(answer_markdown(text))


async def _send_question_msg(
    bot: Bot,
    chat_id: int,
    topic_id: int | None,
    conversation_id: str,
    qid: str,
    question: str,
    options: list[dict] | None,
    multi: bool,
) -> None:
    markup: InlineKeyboardMarkup | None = None
    listing = ""
    if options:
        # Buttons cut long labels: every option is written out numbered, and its button is its number.
        markup = _question_markup(qid, len(options), multi, set())
        items = []
        for idx, opt in enumerate(options):
            item = f"**{idx + 1}.** {_formatted(one_line(opt['label']))}"
            if opt["description"]:
                item += f"  \n<i>{_formatted(one_line(opt['description']))}</i>"
            if "preview" in opt:
                code = _FENCE_LINE.sub("", opt["preview"]).rstrip()
                item += f"\n\n```\n{code}\n```"
            items.append(item)
        # Two spaces before a line break keep it in Markdown; after a code block a blank line is needed.
        listing = ("\n\n" if any("preview" in opt for opt in options) else "  \n").join(items)
        listing += "\n\n"
        footer = (
            "<i>Tap every number that applies, then Send, or reply with your own answer.</i>"
            if multi
            else "<i>Pick a number or reply with your own answer.</i>"
        )
    else:
        footer = "<i>Reply with your answer.</i>"
    text = f"**Question**\n\n{_formatted(clip(question, MAX_TG_LEN - 1000))}\n\n{listing}{footer}"
    try:
        sent = await send_api(
            bot,
            SendRichMessage(
                chat_id=chat_id,
                message_thread_id=topic_id,
                rich_message=InputRichMessage(markdown=text, skip_entity_detection=True),
                reply_markup=markup,
            ),
        )
        _question_msgs[qid] = (chat_id, sent.message_id, question)
        db.add_telegram_message(_key(chat_id, topic_id), sent.message_id, conversation_id)
    except TelegramAPIError:
        # Cancel the pending question so mcp__pris__ask_user unblocks instead of hanging until timeout.
        log.exception("Failed to send question %s; cancelling pending question", qid)
        try:
            row = db.cancel_pending_question(qid)
        except ValueError:
            # Already answered or cancelled concurrently on another surface.
            return
        notify_conversation(row["conversation_id"])
    finally:
        _question_send_tasks.pop(qid, None)


def _question_markup(qid: str, count: int, multi: bool, picks: set[int]) -> InlineKeyboardMarkup:
    """Numbered option buttons; a multi-select question ticks the picked ones and has a Send row."""
    buttons = [
        InlineKeyboardButton(text=f"✓ {idx + 1}" if idx in picks else str(idx + 1), callback_data=f"ans:{qid}:{idx}")
        for idx in range(count)
    ]
    rows = [buttons]
    if multi:
        rows.append([InlineKeyboardButton(text=f"Send ({len(picks)})", callback_data=f"ans:{qid}:send")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit_question_msg(bot: Bot, qid: str, status: str, answer: str | None) -> None:
    _question_picks.pop(qid, None)
    send_task = _question_send_tasks.get(qid)
    if send_task is not None and not send_task.done():
        await send_task
    _question_send_tasks.pop(qid, None)
    info = _question_msgs.pop(qid, None)
    if info is None:
        return
    chat_id, message_id, question = info
    q_text = _formatted(clip(question, MAX_TG_LEN - 600))
    if status == "answered":
        text = f"**Question**\n\n{q_text}\n\n→ {_formatted(clip(answer, 500))}"
    else:
        label = "(timed out)" if status == "timeout" else "(cancelled)"
        text = f"**Question**\n\n{q_text}\n\n<i>{label}</i>"
    try:
        await send_api(
            bot,
            EditMessageText(
                chat_id=chat_id,
                message_id=message_id,
                rich_message=InputRichMessage(markdown=text, skip_entity_detection=True),
                reply_markup=None,
            ),
        )
    except TelegramAPIError:
        # The answer is already recorded in SQLite; editing can fail if the user deleted the prompt message
        # or Telegram rejects a redundant edit after a concurrent surface update.
        log.exception("Failed to edit question %s", qid)


def _queue_message(text: str) -> str | None:
    """The message of a "/queue <message>" typed as a text or a caption ("" for a bare /queue); None otherwise."""
    parsed = parse_command(text)
    return parsed[1] if parsed is not None and parsed[0] == "queue" else None


def _queue_list(queued: list[dict]) -> tuple[str, InlineKeyboardMarkup | None]:
    """What /queue alone answers: the waiting messages, numbered, with a button to remove each."""
    if not queued:
        return "nothing queued.", None
    lines = []
    for n, q in enumerate(queued, start=1):
        # The web composer can send attachments with no words.
        text = q['user_event']['text'] if q['user_event']['text'] else "(attachments)"
        # Cut so that the list stays one message however much waits.
        line = f"{n}. {clip(text, max(40, (MAX_TG_LEN - 200) // len(queued) - 40))}"
        lines.append(line + (" (held until your next message)" if q["held"] else ""))
    buttons = [InlineKeyboardButton(text=f"Remove {n}", callback_data=f"unq:{q['id']}") for n, q in enumerate(queued, start=1)]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return clip("\n".join(["queued:", *lines]), MAX_TG_LEN), InlineKeyboardMarkup(inline_keyboard=rows)


def _topic_id(msg: Message) -> int | None:
    # A plain reply in a non-forum supergroup also carries message_thread_id; only is_topic_message marks a topic.
    return msg.message_thread_id if msg.is_topic_message else None


def _key(chat_id: int, topic_id: int | None) -> str:
    return f"{chat_id}:{topic_id}" if topic_id else str(chat_id)


def _chat_key(msg: Message) -> str:
    return _key(msg.chat.id, _topic_id(msg))


def _allowed_user(tg_user: TgUser | None) -> User | None:
    """The account of this Telegram sender; None for anybody else, who is ignored."""
    # The Bot API leaves the sender out of messages sent on behalf of a channel.
    if tg_user is None:
        return None
    return users.user_by_telegram_id(tg_user.id)


def _quoted(msg: Message) -> str:
    """The text the message replies to or quotes; empty when it replies to nothing."""
    # Telegram fills quote / reply_to_message only when the user replied to something. In a forum
    # topic every message replies to the topic's service message, which has no text.
    if msg.quote is not None:
        return msg.quote.text
    if msg.reply_to_message is not None:
        if msg.reply_to_message.text is not None:
            return msg.reply_to_message.text
        if msg.reply_to_message.caption is not None:
            return msg.reply_to_message.caption
    return ""


def _file_name(msg: Message) -> str:
    """The name of a message's document, video or round video note. It is optional in the Bot API, and a video
    note has none."""
    if msg.document is not None:
        return "file" if msg.document.file_name is None else msg.document.file_name
    return "video.mp4" if msg.video is None or msg.video.file_name is None else msg.video.file_name


def _log_media_group_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Telegram media group handler failed", exc_info=exc)


def _tg_message_ids(ev: dict) -> list[int]:
    """The Telegram message ids a user event came from: every item of an album shares the one event."""
    if "tg_message_ids" in ev:
        return ev["tg_message_ids"]
    if "tg_message_id" in ev:
        return [ev["tg_message_id"]]
    return []


def _wrap_telegram_prompt(
    chat_type: str,
    user: User,
    text: str,
    attached_files: list[tuple[str, Path]],
    quoted: str,
) -> str:
    prompt = text
    if attached_files:
        prompt = load_prompt(
            "attached-files",
            text=prompt,
            files="\n".join(load_prompt("attached-file", path=str(path), name=name) for name, path in attached_files),
        )
    if quoted:
        prompt = load_prompt("telegram-reply", quoted=quoted, text=prompt)
    # A group has several speakers, and a message steered into a running turn does not change
    # the speaker named in that turn's system prompt.
    if chat_type != "private":
        prompt = load_prompt("telegram-sender", user_name=user.name, text=prompt)
    return prompt


async def deliver_turn_to_chat(
    bot: Bot,
    cfg: Config,
    chat_id: int,
    topic_id: int | None,
    started: Started,
    *,
    reply_to: int | None,
    session_number: int | None,
    new_session: bool,
    switched_session: bool,
) -> None:
    """Shows the turn that took a message while it runs and sends what it ends as. `reply_to` is the message
    of the person that the turn answers, None when there is none (a continuation after a restart).
    `new_session`: a freshly created session; `switched_session`: routed away from the chat's active session
    (split to a new one or resumed an older one), so the answer replies to the user's message."""
    conversation_id = started.conversation_id
    chat_key = _key(chat_id, topic_id)
    typing_stop = asyncio.Event()

    async def _send(method: TelegramMethod[Message]) -> None:
        sent = await send_api(bot, method)
        db.add_telegram_message(chat_key, sent.message_id, conversation_id)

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

    deliveries = _deliveries.setdefault(chat_key, [])
    delivery = _Delivery(conversation_id)
    for other in deliveries:
        if other.conversation_id != conversation_id:
            other.concurrent = delivery.concurrent = True
    deliveries.append(delivery)

    typing_task = asyncio.create_task(_typing_loop())
    progress = Progress(
        bot,
        chat_id,
        topic_id,
        cfg,
        model=started.model,
        effort=started.effort,
        # Inside a topic the topic itself is the session, so omit the "Session N" label.
        session_number=None if topic_id is not None else session_number,
        new_session=new_session,
    )
    question_tasks: list[asyncio.Task] = []
    turn_qids: set[str] = set()
    # Whether the answer collect_turn_output returns was already sent when it came, at a result that left a
    # background task running.
    answered = False

    def _on_event(ev: dict) -> None:
        nonlocal answered
        progress.add(ev)
        # The results whose text collect_turn_output takes as the turn's answer. ResultMessage.result is
        # optional in the SDK (str | None).
        if ev["type"] == "result" and not ev["interrupted"] and not ev["is_error"]:
            answered = ev["waiting"] and bool(ev["result"])
            if answered:
                progress.answer(
                    ev["result"],
                    reply_to=reply_to if switched_session or delivery.concurrent else None,
                    sent=lambda message_id: db.add_telegram_message(chat_key, message_id, conversation_id),
                )
        if ev["type"] == "question":
            qid = ev["id"]
            turn_qids.add(qid)
            task = asyncio.create_task(
                _send_question_msg(bot, chat_id, topic_id, conversation_id, qid, ev["question"], ev["options"], ev["multi"])
            )
            _question_send_tasks[qid] = task
            question_tasks.append(task)
        elif ev["type"] == "question_answered":
            task = asyncio.create_task(
                _edit_question_msg(bot, ev["id"], ev["status"], ev["answer"])
            )
            question_tasks.append(task)

    try:
        out = await collect_turn_output(started, on_event=_on_event)
        if question_tasks:
            await asyncio.gather(*question_tasks)
        if out.error is not None:
            log.error("Turn of conversation %s failed: %s", conversation_id, out.error)
        # /retry acts on the chat's active session: a failure of any other session gets no button for it.
        st = db.get_chat_state(chat_key)
        retryable = out.error is not None and st is not None and st["active_conversation_id"] == conversation_id
        sent_ids = await progress.finish(
            "" if answered else out.text,
            interrupted=out.interrupted,
            reply_to=reply_to if switched_session or delivery.concurrent else None,
            error=out.error,
            error_buttons=(InlineKeyboardButton(text="Retry", callback_data="cmd:/retry"),) if retryable else (),
        )
        for message_id in sent_ids:
            db.add_telegram_message(chat_key, message_id, conversation_id)
    finally:
        deliveries.remove(delivery)
        for task in question_tasks:
            if not task.done():
                task.cancel()
        for qid in turn_qids:
            _question_send_tasks.pop(qid, None)
            _question_msgs.pop(qid, None)
        progress.stop()
        typing_stop.set()
        await typing_task

    for fp in out.files:
        fobj = FSInputFile(str(fp))
        suf = fp.suffix.lower()
        try:
            if suf in (".jpg", ".jpeg", ".png", ".webp"):
                await _send(SendPhoto(chat_id=chat_id, message_thread_id=topic_id, photo=fobj))
            elif suf in (".mp3", ".m4a"):
                await _send(SendAudio(chat_id=chat_id, message_thread_id=topic_id, audio=fobj))
            elif suf in (".ogg", ".opus"):
                await _send(SendVoice(chat_id=chat_id, message_thread_id=topic_id, voice=fobj))
            else:
                await _send(SendDocument(chat_id=chat_id, message_thread_id=topic_id, document=fobj))
        except TelegramAPIError as e:
            # One rejected file must not cost the user the remaining ones.
            log.exception("Failed to send %s", fp)
            await _send(SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=f"failed to send {fp.name}: {e}"))

    # A /stop or a steering message ends a turn without an answer; that is not worth a notice.
    if not out.text.strip() and out.error is None and not out.files and not out.interrupted:
        await _send(SendMessage(chat_id=chat_id, message_thread_id=topic_id, text="(turn ended with no reply)"))

    for text in out.notices:
        for chunk in pieces(text, str):
            await _send(SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=chunk))


async def run_continuation(
    bot: Bot,
    cfg: Config,
    chat_key: str,
    conversation_id: str,
    actor: Actor,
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
        actor=actor,
        own_chat=chat_id > 0,  # A group's id is negative.
        prompt=prompt,
        images=[],
        user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
        model=model,
        effort=effort,
    )
    session_number = db.ensure_chat_session(chat_key, conversation_id)
    if started.steered and _collecting[conversation_id] > 0:
        return
    _collecting[conversation_id] += 1
    try:
        await deliver_turn_to_chat(
            bot,
            cfg,
            chat_id,
            topic_id,
            started,
            reply_to=None,
            session_number=session_number,
            new_session=False,
            switched_session=False,
        )
    finally:
        _collecting[conversation_id] -= 1


def build_telegram_bot(cfg: Config) -> tuple[Bot, Dispatcher]:
    if cfg.telegram is None:
        raise RuntimeError("telegram is not configured")
    # Only the bot token, the topics switch and the Bot API server come from the startup config; every update reads
    # config.json again.
    # Threaded mode is set in Telegram at startup (setup_bot_commands), so the switch takes effect on a restart.
    local_api = cfg.telegram_api_url != PUBLIC_TELEGRAM_API
    bot = Bot(
        token=cfg.telegram.bot_token,
        session=AiohttpSession(api=TelegramAPIServer.from_base(cfg.telegram_api_url, is_local=local_api)),
    )
    topics_on = cfg.telegram.topics
    dp = Dispatcher()
    # aiogram runs every update as its own task; this serializes resolving and starting a chat's conversation.
    chat_locks: dict[str, asyncio.Lock] = {}
    # Albums still arriving: (chat id, media_group_id) -> their messages, and the task that flushes each.
    media_groups: dict[tuple[int, str], list[Message]] = {}
    media_group_tasks: dict[tuple[int, str], asyncio.Task] = {}
    # Short-token table for commands whose "cmd:<command>" exceeds Telegram's 64-byte callback_data limit.
    callback_tokens: dict[str, str] = {}

    async def _download(media: Downloadable, destination: Path) -> None:
        if not local_api:
            await bot.download(media, destination=destination)
            return
        # A local server answers getFile once it has the whole file, and never deletes its copy: move it.
        file = await bot.get_file(media.file_id, request_timeout=LOCAL_DOWNLOAD_SECONDS)
        await asyncio.to_thread(shutil.move, file.file_path, destination)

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

    async def _resume_session(cur_cfg: Config, msg: Message, ck: str, target: str) -> None:
        """Switches the chat msg came from to `target`, the session picked by a /resume search. In topics mode a
        session lives in a topic: the reply links to its topic, opened now when it has none."""
        title = db.get_conversation(target)["title"]
        if msg.chat.type != "private" or not topics_on:
            seq = db.move_chat_session(ck, target)
            db.set_chat_state(ck, active_conversation_id=target)
            await reply_plain(bot, msg, f"resumed session {seq}: {title}")
            return
        topic = db.live_dm_topic_of_conversation(target)
        if topic is not None and topic["chat_id"] == msg.chat.id:
            new_tid = topic["topic_id"]
        else:
            created = await send_api(bot, CreateForumTopic(chat_id=msg.chat.id, name=title[:128]))
            new_tid = created.message_thread_id
            db.upsert_telegram_topic(msg.chat.id, new_tid, name=title[:128])
            new_ck = _key(msg.chat.id, new_tid)
            db.move_chat_session(new_ck, target)
            db.set_chat_state(new_ck, active_conversation_id=target)
        me = await bot.me()
        link = f"https://t.me/{me.username}/{new_tid}"
        await send_api(
            bot,
            SendMessage(
                chat_id=msg.chat.id,
                message_thread_id=_topic_id(msg),
                text=f'resumed in <a href="{link}">{html.escape(title)}</a>',
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_parameters=ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
            ),
        )

    async def _exec_command(cur_cfg: Config, ck: str, cmd: str, args: str, actor: Actor) -> CommandResult:
        st = db.get_chat_state(ck)
        conv_id = None if st is None else st["active_conversation_id"]
        return await execute_command(
            cur_cfg, cmd, args, source="telegram", chat_key=ck, active_conversation_id=conv_id, actor=actor
        )

    async def _side_question(cur_cfg: Config, msg: Message, user: User, question: str) -> None:
        """/btw: answers in a reply, beside any running turn, about the session of the replied message or else
        the chat's. The turn is not steered and the session stays the chat's."""
        ck = _chat_key(msg)
        tid = _topic_id(msg)
        if not question:
            await reply_plain(bot, msg, "usage: /btw <question>")
            return
        st = db.get_chat_state(ck)
        conversation_id = None if st is None else st["active_conversation_id"]
        if msg.reply_to_message is not None:
            replied = db.telegram_message_conversation(ck, msg.reply_to_message.message_id)
            if replied is not None:
                conversation_id = replied
        if conversation_id is None or not can_ask_aside(conversation_id):
            await reply_plain(bot, msg, "nothing to ask about yet: send a message first.")
            return
        model, effort = _overrides(ck)
        answer = ""
        error = None
        async with ChatActionSender.typing(bot=bot, chat_id=msg.chat.id, message_thread_id=tid):
            async for event in side_question(
                cur_cfg,
                conversation_id,
                source="telegram",
                actor=users.actor_for_user(user),
                own_chat=msg.chat.type == "private",
                question=_wrap_telegram_prompt(msg.chat.type, user, question, [], _quoted(msg)),
                earlier=[],
                model=model,
                effort=effort,
            ):
                if event["type"] == "done":
                    answer = event["text"]
                elif event["type"] == "error":
                    error = event["message"]
        if error is not None:
            await reply_plain(bot, msg, f"/btw failed: {error}")
            return
        if not answer.strip():
            await reply_plain(bot, msg, "/btw ended with no answer.")
            return
        # A reply to the answer, another /btw included, is about the same session.
        for message_id in await send_answer(bot, msg.chat.id, tid, answer, reply_to=msg.message_id):
            db.add_telegram_message(ck, message_id, conversation_id)

    async def _fork(cur_cfg: Config, msg: Message, user: User, prompt: str) -> None:
        """/fork [prompt]: copies the session of the replied message or else the chat's, and goes on in the copy: a
        new topic while topics are on, else this chat, which moves to it. A turn running in the original goes on."""
        ck = _chat_key(msg)
        tid = _topic_id(msg)
        in_topics = msg.chat.type == "private" and topics_on
        actor = users.actor_for_user(user)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            st = db.get_chat_state(ck)
            conversation_id = None if st is None else st["active_conversation_id"]
            if msg.reply_to_message is not None:
                replied = db.telegram_message_conversation(ck, msg.reply_to_message.message_id)
                if replied is not None:
                    conversation_id = replied
            if conversation_id is None:
                await reply_plain(bot, msg, "nothing to fork yet: send a message first.")
                return
            try:
                # A topic's name owns its conversation's title.
                fork_id = await fork_conversation(
                    conversation_id, source="telegram", actor=actor, prompt=prompt,
                    rename=cur_cfg.titles is not None and not in_topics,
                )
            except ValueError as e:
                await reply_plain(bot, msg, f"{e}.")
                return
            model, effort_override = _overrides(ck)
            if in_topics:
                name = db.get_conversation(fork_id)["title"]
                created = await send_api(bot, CreateForumTopic(chat_id=msg.chat.id, name=name))
                tid = created.message_thread_id
                db.upsert_telegram_topic(msg.chat.id, tid, name=name)
                # The new topic keeps the /model and /effort overrides of the one it was forked from.
                ck = _key(msg.chat.id, tid)
                session_number = db.ensure_chat_session(ck, fork_id)
                db.set_chat_state(ck, active_conversation_id=fork_id, model=model, effort=effort_override)
                me = await bot.me()
                await send_api(
                    bot,
                    SendMessage(
                        chat_id=msg.chat.id,
                        message_thread_id=_topic_id(msg),
                        text=f'forked into <a href="https://t.me/{me.username}/{tid}">{html.escape(name)}</a>',
                        parse_mode="HTML",
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        reply_parameters=ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
                    ),
                )
            else:
                session_number = db.ensure_chat_session(ck, fork_id)
                db.set_chat_state(ck, active_conversation_id=fork_id)
                sent = await send_api(bot, msg.answer(
                    f"forked: this chat is now in the copy, session {session_number}. The original stays as it was."
                ))
                # A reply to this, or to the command, goes to the copy.
                db.add_telegram_message(ck, sent.message_id, fork_id)
                db.add_telegram_message(ck, msg.message_id, fork_id)
            if not prompt:
                return
            effort = await decision.turn_effort(
                cur_cfg, "telegram", fork_id, prompt, model=model, effort=effort_override
            )
            quoted = _quoted(msg)
            started = await start_or_steer(
                cur_cfg,
                fork_id,
                source="telegram",
                actor=actor,
                own_chat=msg.chat.type == "private",
                prompt=_wrap_telegram_prompt(msg.chat.type, user, load_prompt("fork", text=prompt), [], quoted),
                images=[],
                user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time(), "fork": True}
                | ({"quoted": quoted} if quoted else {}),
                model=model,
                effort=effort,
            )
            _collecting[fork_id] += 1
        try:
            await deliver_turn_to_chat(
                bot,
                cur_cfg,
                msg.chat.id,
                tid,
                started,
                # The command is in another topic than the copy's.
                reply_to=None if in_topics else msg.message_id,
                session_number=session_number,
                new_session=False,
                switched_session=not in_topics,
            )
        finally:
            _collecting[fork_id] -= 1

    def _chat_queue(ck: str) -> list[dict]:
        st = db.get_chat_state(ck)
        return db.chat_queued_messages(ck, None if st is None else st["active_conversation_id"])

    async def _show_queued(queued: dict, started: Started) -> None:
        """Shows the turn of a message queued in Telegram, in the chat it was typed in."""
        ck = queued["chat_key"]
        chat_id, _, topic = ck.partition(":")
        session_number = db.ensure_chat_session(ck, started.conversation_id)
        # "Send now" in the web chat steered it into a turn that a handler already shows.
        if started.steered and _collecting[started.conversation_id] > 0:
            return
        _collecting[started.conversation_id] += 1
        try:
            await deliver_turn_to_chat(
                bot,
                load_config(),
                int(chat_id),
                int(topic) if topic else None,
                started,
                reply_to=queued["user_event"]["tg_message_id"],
                session_number=session_number,
                new_session=False,
                # Sent some time after the message: the answer replies to it.
                switched_session=True,
            )
        finally:
            _collecting[started.conversation_id] -= 1

    queue_followers["telegram"] = _show_queued

    async def _deliver_turn(
        cur_cfg: Config,
        msg: Message,
        tid: int | None,
        started: Started,
        *,
        reply_to: int,
        session_number: int | None,
        new_session: bool,
        switched_session: bool,
    ) -> None:
        try:
            await deliver_turn_to_chat(
                bot,
                cur_cfg,
                msg.chat.id,
                tid,
                started,
                reply_to=reply_to,
                session_number=session_number,
                new_session=new_session,
                switched_session=switched_session,
            )
        finally:
            _collecting[started.conversation_id] -= 1

    @dp.errors()
    async def on_error(event: ErrorEvent) -> None:
        log.error("Telegram handler failed", exc_info=event.exception)
        if event.update.message is not None:
            msg = event.update.message
            if _allowed_user(msg.from_user) is None:
                return
            await reply_plain(bot, msg, f"error: {type(event.exception).__name__}: {event.exception}")
        elif event.update.edited_message is not None:
            msg = event.update.edited_message
            if _allowed_user(msg.from_user) is None:
                return
            await reply_plain(bot, msg, f"error: {type(event.exception).__name__}: {event.exception}")
        elif event.update.callback_query is not None:
            cb = event.update.callback_query
            if _allowed_user(cb.from_user) is None:
                return
            await cb.answer(clip(f"error: {type(event.exception).__name__}: {event.exception}", 200), show_alert=True)

    @dp.message(F.forum_topic_edited)
    async def handle_topic_edited(msg: Message) -> None:
        if _allowed_user(msg.from_user) is None:
            return
        tid = msg.message_thread_id
        if tid is None:
            return
        edited = msg.forum_topic_edited
        ck = _key(msg.chat.id, tid)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            if edited.name is not None:
                db.upsert_telegram_topic(msg.chat.id, tid, name=edited.name)
                st = db.get_chat_state(ck)
                if st is not None and st["active_conversation_id"] is not None:
                    db.set_conversation_title(st["active_conversation_id"], edited.name[:120])
            else:
                db.upsert_telegram_topic(msg.chat.id, tid)

    @dp.message(F.text.regexp(COMMAND_RE))
    async def handle_command(msg: Message) -> None:
        user = _allowed_user(msg.from_user)
        if user is None:
            return
        await _run_command(msg, user, msg.text)

    async def _run_command(msg: Message, user: User, text: str) -> None:
        """Runs the command `text` of `user` in msg's chat. `msg` is what its replies answer: the person's
        command, or the bot's message whose button they pressed."""
        cur_cfg = load_config()
        cmd, args = parse_command(text)
        ck = _chat_key(msg)
        tid = _topic_id(msg)
        if tid is not None:
            db.upsert_telegram_topic(msg.chat.id, tid)
        refusal = _all_refusal(topics_on, msg, cmd)
        if refusal is not None:
            await reply_plain(bot, msg, refusal)
            return
        if cmd == "btw":
            await _side_question(cur_cfg, msg, user, args)
            return
        if cmd == "fork":
            await _fork(cur_cfg, msg, user, args)
            return
        if cmd == "queue":
            if args:
                await handle_message(msg)
                return
            listing, markup = _queue_list(_chat_queue(ck))
            await reply_plain(bot, msg, listing, reply_markup=markup)
            return
        if cmd == "resume":
            actor = users.actor_for_user(user)
            turn = (await _exec_command(cur_cfg, ck, cmd, args, actor)).turn
            # A throwaway turn, not a session of this chat: it is never numbered or made the chat's active one.
            started = await start_or_steer(
                cur_cfg,
                turn.conversation_id,
                source="telegram",
                actor=actor,
                prompt=turn.prompt,
                images=turn.images,
                user_event=turn.user_event,
                model=None,
                effort=RESUME_EFFORT,
                own_chat=False,  # It only searches the earlier sessions.
            )
            db.start_resume_search(turn.conversation_id)
            _collecting[turn.conversation_id] += 1
            try:
                await deliver_turn_to_chat(
                    bot,
                    cur_cfg,
                    msg.chat.id,
                    tid,
                    started,
                    reply_to=msg.message_id,
                    session_number=None,
                    new_session=False,
                    switched_session=True,
                )
            finally:
                _collecting[turn.conversation_id] -= 1
            target = db.finish_resume_search(turn.conversation_id)
            if target is not None:
                await _resume_session(cur_cfg, msg, ck, target)
            return
        if cmd == "new" and msg.chat.type == "private" and topics_on:
            s = args.strip()
            prompt = s[1:-1].strip() if len(s) >= 2 and s[0] == '"' and s[-1] == '"' and '"' not in s[1:-1] else s
            if not prompt:
                await reply_plain(bot, msg, "type a message in All, or /new <prompt>, to start a topic.")
                return
            # The new topic keeps, for good, the /model and /effort overrides of the chat /new was typed in.
            # All's overrides are one-shot: the topic they opened takes them and All returns to the defaults.
            model, effort_override = _overrides(ck)
            if tid is None:
                _clear_overrides(ck)
                await _acknowledge(bot, msg)
            new_tid, title, _ = await _open_topic(bot, cur_cfg, [msg], prompt)
            new_ck = _key(msg.chat.id, new_tid)
            if tid is None:
                await _delete_originals(bot, [msg])
            else:
                # Typed inside another topic, where the new one does not show: that topic gets a link to it.
                me = await bot.me()
                await send_api(
                    bot,
                    SendMessage(
                        chat_id=msg.chat.id,
                        message_thread_id=tid,
                        text=f'started in <a href="https://t.me/{me.username}/{new_tid}">{html.escape(title)}</a>',
                        parse_mode="HTML",
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        reply_parameters=ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
                    ),
                )
            async with chat_locks.setdefault(new_ck, asyncio.Lock()):
                conversation_id = str(uuid.uuid4())
                effort = await decision.turn_effort(cur_cfg, "telegram", None, prompt, model=model, effort=effort_override)
                started = await start_or_steer(
                    cur_cfg,
                    conversation_id,
                    source="telegram",
                    actor=users.actor_for_user(user),
                    own_chat=msg.chat.type == "private",
                    prompt=prompt,
                    images=[],
                    user_event={"type": "user", "text": prompt, "images": [], "files": [], "at": time.time()},
                    model=model,
                    effort=effort,
                    title=title,
                )
                db.ensure_chat_session(new_ck, conversation_id)
                db.set_chat_state(new_ck, active_conversation_id=conversation_id, model=model, effort=effort_override)
                _collecting[conversation_id] += 1
            try:
                await deliver_turn_to_chat(
                    bot,
                    cur_cfg,
                    msg.chat.id,
                    new_tid,
                    started,
                    reply_to=None,
                    session_number=None,
                    new_session=True,
                    switched_session=False,
                )
            finally:
                _collecting[started.conversation_id] -= 1
            return
        if cmd in ("new", "retry"):
            started: Started | None = None
            session_number = 0
            turn_new = False
            async with chat_locks.setdefault(ck, asyncio.Lock()):
                res = await _exec_command(cur_cfg, ck, cmd, args, users.actor_for_user(user))
                if res.turn is not None:
                    turn = res.turn
                    if res.reply:
                        await reply_plain(bot, msg, res.reply)
                    st = db.get_chat_state(ck)
                    # This chat's /model and /effort overrides. None: no override, the turn uses the agent profile's value.
                    model = None if st is None else st["model"]
                    effort = None if st is None else st["effort"]
                    if not is_running(turn.conversation_id) and (not turn.undone or turn.edited):
                        history_conv = None if turn.new_session else turn.conversation_id
                        effort = await decision.turn_effort(
                            cur_cfg, "telegram", history_conv, turn.prompt, model=model, effort=effort
                        )
                    prompt = turn.prompt
                    if turn.edited:
                        uploads_dir = ensure_conv_dirs(turn.conversation_id) / "uploads"
                        ev = turn.user_event
                        attached = [(name, uploads_dir / name) for name in ev["images"]] + [
                            (f["name"], uploads_dir / f["stored"]) for f in ev["files"]
                        ]
                        # A quote is stored only for a message that replied to something.
                        quoted = ev["quoted"] if "quoted" in ev else ""
                        prompt = wrap_carried(
                            _wrap_telegram_prompt(msg.chat.type, user, ev["text"], attached, quoted), ev
                        )
                    elif not turn.undone and msg.chat.type != "private":
                        prompt = load_prompt("telegram-sender", user_name=user.name, text=prompt)
                    started = await start_or_steer(
                        cur_cfg,
                        turn.conversation_id,
                        source="telegram",
                        actor=users.actor_for_user(user),
                        own_chat=msg.chat.type == "private",
                        prompt=prompt,
                        images=turn.images,
                        user_event=turn.user_event,
                        model=model,
                        effort=effort,
                    )
                    session_number = db.ensure_chat_session(ck, turn.conversation_id)
                    db.set_chat_state(ck, active_conversation_id=turn.conversation_id)
                    db.add_telegram_message(ck, msg.message_id, turn.conversation_id)
                    if started.steered and _collecting[turn.conversation_id] > 0:
                        return
                    _collecting[turn.conversation_id] += 1
                    turn_new = turn.new_session
            if started is not None:
                await _deliver_turn(
                    cur_cfg,
                    msg,
                    tid,
                    started,
                    reply_to=msg.message_id,
                    session_number=session_number,
                    new_session=turn_new,
                    switched_session=turn_new,
                )
                return
        else:
            res = await _exec_command(cur_cfg, ck, cmd, args, users.actor_for_user(user))
        reply = _all_override_note(topics_on, msg, cmd, args, res.reply)
        await reply_plain(bot, msg, reply, reply_markup=_choices_markup(res.choices))

    @dp.callback_query(F.data.startswith("ans:"))
    async def handle_question_callback(callback: CallbackQuery) -> None:
        if _allowed_user(callback.from_user) is None:
            await callback.answer()
            return
        parts = callback.data.split(":")
        if len(parts) != 3 or not (parts[2].isdigit() or parts[2] == "send"):
            await callback.answer("invalid option.", show_alert=True)
            return
        _, qid, pressed = parts
        q = db.get_pending_question(qid)
        if q is None:
            await callback.answer("question not found.", show_alert=True)
            return
        if q["status"] != "pending":
            await _edit_question_msg(bot, qid, q["status"], q["answer"])
            await callback.answer(f"question already {q['status']}.", show_alert=True)
            return
        options = q["options"]
        if options is None:
            await callback.answer("invalid option.", show_alert=True)
            return
        picks = _question_picks.setdefault(qid, set())
        if pressed == "send":
            if not q["multi"] or not picks:
                await callback.answer("pick at least one option first.", show_alert=True)
                return
            chosen = "; ".join(options[i]["label"] for i in sorted(picks))
        else:
            idx = int(pressed)
            if not (0 <= idx < len(options)):
                await callback.answer("invalid option.", show_alert=True)
                return
            if q["multi"]:
                picks.symmetric_difference_update({idx})
                info = _question_msgs[qid]
                await send_api(bot, EditMessageReplyMarkup(
                    chat_id=info[0], message_id=info[1], reply_markup=_question_markup(qid, len(options), True, picks),
                ))
                await callback.answer()
                return
            chosen = options[idx]["label"]
        try:
            db.answer_pending_question(qid, chosen)
        except ValueError:
            await callback.answer("question no longer pending.", show_alert=True)
            return
        notify_conversation(q["conversation_id"])
        await _edit_question_msg(bot, qid, "answered", chosen)
        await callback.answer()


    @dp.callback_query(F.data.startswith("unq:"))
    async def handle_unqueue_callback(callback: CallbackQuery) -> None:
        if _allowed_user(callback.from_user) is None:
            await callback.answer()
            return
        # Bot API may deliver an InaccessibleMessage or None if the original message is too old or deleted.
        if not isinstance(callback.message, Message):
            await callback.answer("message unavailable.", show_alert=True)
            return
        msg = callback.message
        ck = _chat_key(msg)
        queued_id = int(callback.data.removeprefix("unq:"))
        # Only what this chat lists can be removed from it. Gone: sent or removed since the list was made.
        found = next((q for q in _chat_queue(ck) if q["id"] == queued_id), None)
        if found is not None:
            db.delete_queued(queued_id)
            notify_conversation(found["conversation_id"])
        listing, markup = _queue_list(_chat_queue(ck))
        if listing != msg.text or markup != msg.reply_markup:
            await send_api(bot, EditMessageText(
                chat_id=msg.chat.id, message_id=msg.message_id, text=listing, reply_markup=markup,
            ))
        await callback.answer("removed." if found is not None else "not queued anymore.")

    @dp.callback_query(F.data.startswith("cmd:"))
    async def handle_callback(callback: CallbackQuery) -> None:
        cur_cfg = load_config()
        user = _allowed_user(callback.from_user)
        if user is None:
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
        refusal = _all_refusal(topics_on, msg, cmd)
        if refusal is not None:
            await callback.answer(refusal, show_alert=True)
            return
        ck = _chat_key(msg)
        if cmd == "resume":
            # Only buttons of the old numbered /resume list carry it; the search runs from a typed /resume.
            await callback.answer("send /resume <words> to search your sessions.", show_alert=True)
            return
        if cmd in ("new", "retry"):
            # These start a turn: the button is spent (the message's other buttons stay), and the command runs
            # as if it had been typed.
            rows = [
                [b for b in row if b.callback_data != callback.data]
                for row in msg.reply_markup.inline_keyboard
            ]
            rows = [row for row in rows if row]
            await send_api(bot, EditMessageReplyMarkup(
                chat_id=msg.chat.id,
                message_id=msg.message_id,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
            ))
            await callback.answer()
            await _run_command(msg, user, command_text)
            return
        res = await _exec_command(cur_cfg, ck, cmd, args, users.actor_for_user(user))
        markup = _choices_markup(res.choices)
        reply = _all_override_note(topics_on, msg, cmd, args, res.reply)
        if tg_len(reply) <= MAX_TG_LEN:
            if reply != msg.text or markup != msg.reply_markup:
                await send_api(bot, EditMessageText(
                    chat_id=msg.chat.id,
                    message_id=msg.message_id,
                    text=reply,
                    reply_markup=markup,
                ))
        else:
            chunks = list(pieces(reply, str))
            await send_api(bot, EditMessageText(
                chat_id=msg.chat.id,
                message_id=msg.message_id,
                text=chunks[0],
                reply_markup=None,
            ))
            for i, chunk in enumerate(chunks[1:], start=1):
                chunk_markup = markup if i == len(chunks) - 1 else None
                await send_api(bot, msg.answer(chunk, reply_markup=chunk_markup))
        await callback.answer()

    @dp.message(F.text | F.caption | F.photo | F.voice | F.audio | F.document | F.video | F.video_note)
    async def handle_message(msg: Message) -> None:
        cur_cfg = load_config()
        user = _allowed_user(msg.from_user)
        if user is None:
            return
        # A link code from the web chat, read only in a private chat. A wrong or throttled code goes on as any
        # other message.
        if msg.chat.type == "private" and msg.text is not None and websessions.looks_like_code(msg.text):
            result = websessions.redeem_link_code(msg.text, user)
            if result.status == "linked":
                await reply_plain(bot, msg, f"linked: {result.user.name}.")
                return
        if msg.media_group_id is not None:
            key = (msg.chat.id, msg.media_group_id)
            media_groups.setdefault(key, []).append(msg)
            previous = media_group_tasks.pop(key, None)
            if previous is not None:
                previous.cancel()
            task = asyncio.create_task(_flush_media_group(key, cur_cfg, user))
            task.add_done_callback(_log_media_group_failure)
            media_group_tasks[key] = task
            return
        await _handle_messages(cur_cfg, user, [msg])

    async def _flush_media_group(key: tuple[int, str], cur_cfg: Config, user: User) -> None:
        await asyncio.sleep(MEDIA_GROUP_DELAY_SECONDS)
        media_group_tasks.pop(key, None)
        msgs = sorted(media_groups.pop(key), key=lambda m: m.message_id)
        await _handle_messages(cur_cfg, user, msgs)

    async def _handle_messages(cur_cfg: Config, user: User, msgs: list[Message]) -> None:
        msg = msgs[0]
        # Text and caption are optional in the Bot API: a bare photo, voice note or file has neither. An album's
        # caption sits on one of its items and is the message of the whole album.
        text = ""
        for m in msgs:
            raw = m.text if m.text is not None else m.caption
            if raw is not None and raw.strip():
                text = raw.strip()
                break
        # A /btw or /fork under a photo or file would reach the running turn as a message.
        command = parse_command(text)
        if command is not None and command[0] in ("btw", "fork"):
            await reply_plain(bot, msg, f"/{command[0]} takes text only.")
            return

        for m in msgs:
            video = m.video_note if m.video is None else m.video
            # file_size is optional in the Bot API: without one, getFile itself refuses a file too big.
            if not local_api and video is not None and video.file_size is not None and video.file_size > PUBLIC_DOWNLOAD_BYTES:
                await reply_plain(bot, m, "that video is over Telegram's 20 MB limit for bots: send it in the web chat.")
                return

        ck = _chat_key(msg)
        tid = _topic_id(msg)
        opens_topic = _opens_topic(topics_on, msg)
        if opens_topic:
            # All's /model and /effort overrides are one-shot: the next message typed in All runs on them, the topic
            # it opens keeps them for good, and All returns to the defaults (which only the admin panel changes).
            # Taken before anything is awaited, because another message in All can be handled meanwhile.
            model, effort_override = _overrides(ck)
            _clear_overrides(ck)
            await _acknowledge(bot, msg)
        async with contextlib.AsyncExitStack() as locks:
            # Messages typed in All share no conversation, so none waits for the files of another. Each holds the
            # lock of the topic it opens instead: what is typed there meanwhile waits for its conversation.
            if not opens_topic:
                await locks.enter_async_context(chat_locks.setdefault(ck, asyncio.Lock()))
                # This chat's /model and /effort overrides. None: no override, the turn uses the agent profile's value.
                model, effort_override = _overrides(ck)
            effort = effort_override
            topic_row = db.upsert_telegram_topic(msg.chat.id, tid) if tid is not None else None
            st = db.get_chat_state(ck)
            # A message that opens a topic starts a new conversation there; All holds no conversation of its own.
            conv_id = None if st is None or opens_topic else st["active_conversation_id"]

            active_conv_id = conv_id
            # A reply to a message of a session goes to that session, whichever one the chat is in now.
            # reply_to_message is set only on a reply; a message no session was recorded for (a cron
            # delivery, a topic's service message) leaves the reply to the chat's session.
            replied_conv = None
            if msg.reply_to_message is not None and not opens_topic:
                replied_conv = db.telegram_message_conversation(ck, msg.reply_to_message.message_id)
            if replied_conv is not None:
                conv_id = replied_conv
            elif conv_id is not None and tid is None and not is_running(conv_id):
                # Non-topic chats reset on idle/daily cutoff; topics keep one persistent session until deleted.
                now = time.time()
                last = db.get_conversation(conv_id)["last_activity_at"]
                last_dt = datetime.fromtimestamp(last, tz=cur_cfg.timezone)
                now_dt = datetime.fromtimestamp(now, tz=cur_cfg.timezone)
                reset_today = now_dt.replace(hour=cur_cfg.session_reset.at_hour, minute=0, second=0, microsecond=0)
                if (now - last) > cur_cfg.session_reset.idle_minutes * 60 or last_dt < reset_today <= now_dt:
                    conv_id = None

            new_session = conv_id is None
            switched_session = replied_conv is not None and active_conv_id is not None and replied_conv != active_conv_id
            conversation_id = str(uuid.uuid4()) if conv_id is None else conv_id
            uploads_dir = ensure_conv_dirs(conversation_id) / "uploads"

            # "/queue <message>" waits for the running turn to end instead of steering it.
            queue_message = _queue_message(text)
            if queue_message is not None:
                text = queue_message
            # What the person wrote or spoke, without the stand-in text of a bare photo or file.
            said = text
            images: list[dict] = []
            image_names: list[str] = []
            attached_files: list[tuple[str, Path]] = []
            event_files: list[dict[str, str]] = []
            # (index in msgs, transcript) of each audio, and the messages that echo them, recorded to the session
            # once it exists.
            transcripts: list[tuple[int, str]] = []
            transcript_msg_ids: list[int] = []

            has_audio = any(m.voice is not None or m.audio is not None for m in msgs)
            # An audio's text is its transcript.
            if not text and not has_audio:
                text = load_prompt("photo-no-caption") if msg.photo else load_prompt("file-no-caption", name=_file_name(msg))

            # The messages of this turn as they are in its topic: the forwarded ones when it was typed in "All".
            message_ids = [m.message_id for m in msgs]
            # Opened before the files are downloaded, which can take long. Audio comes first: it names the topic.
            if opens_topic and not has_audio:
                tid, title, message_ids = await _open_topic(bot, cur_cfg, msgs, text)
                await locks.enter_async_context(chat_locks.setdefault(_key(msg.chat.id, tid), asyncio.Lock()))

            has_files = any(m.text is None for m in msgs)
            waiting = (
                thinking_draft(bot, msg.chat.id, tid)
                # A running turn has its own live view there.
                if has_files and msg.chat.type == "private" and tid is not None and not is_running(conversation_id)
                else contextlib.nullcontext()
            )
            async with waiting:
                for i, m in enumerate(msgs):
                    if m.voice is not None or m.audio is not None:
                        if cur_cfg.speech is None or cur_cfg.speech.groq_api_key is None:
                            await send_api(bot, m.answer("STT is not configured."))
                            return
                        # A voice note is always Ogg/Opus. An audio file's name is optional in the Bot API.
                        media = m.audio if m.voice is None else m.voice
                        if m.voice is not None:
                            audio_name = "voice.ogg"
                        elif m.audio.file_name is None:
                            audio_name = "audio.mp3"
                        else:
                            audio_name = m.audio.file_name
                        audio_suffix = Path(audio_name).suffix
                        local_audio = uploads_dir / f"{uuid.uuid4().hex}{audio_suffix if audio_suffix else '.mp3'}"
                        await _download(media, local_audio)
                        transcript = await transcribe_groq(cur_cfg, local_audio)
                        transcripts.append((i, transcript))
                        said = f"{said}\n{transcript}".strip()
                        text = load_prompt("audio-transcript", text=text, transcript=transcript) if text else transcript
                        if m.audio is not None:
                            attached_files.append((audio_name, local_audio))
                            event_files.append({"name": audio_name, "stored": local_audio.name})
                            if not text:
                                text = load_prompt("file-no-caption", name=audio_name)

                    if m.photo:
                        photo = m.photo[-1]
                        local_img = uploads_dir / f"{uuid.uuid4().hex}.jpg"
                        await _download(photo, local_img)
                        b64 = base64.b64encode(local_img.read_bytes()).decode("ascii")
                        images.append({"media_type": "image/jpeg", "data": b64})
                        image_names.append(local_img.name)
                        attached_files.append((local_img.name, local_img))

                    if m.document:
                        doc = m.document
                        orig = _file_name(m)
                        if doc.mime_type in ("image/png", "image/jpeg"):
                            # Suffix matches mime_type so /retry derives the right media_type from the stored file.
                            safe_suffix = ".png" if doc.mime_type == "image/png" else ".jpg"
                        else:
                            safe_suffix = Path(orig).suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", Path(orig).suffix) else ""
                        local_doc = uploads_dir / f"{uuid.uuid4().hex}{safe_suffix}"
                        await _download(doc, local_doc)
                        if doc.mime_type in ("image/png", "image/jpeg"):
                            b64 = base64.b64encode(local_doc.read_bytes()).decode("ascii")
                            images.append({"media_type": doc.mime_type, "data": b64})
                            image_names.append(local_doc.name)
                        else:
                            event_files.append({"name": orig, "stored": local_doc.name})
                        attached_files.append((orig, local_doc))

                    if m.video is not None or m.video_note is not None:
                        video = m.video_note if m.video is None else m.video
                        video_name = _file_name(m)
                        suffix = Path(video_name).suffix
                        local_video = uploads_dir / f"{uuid.uuid4().hex}{suffix if re.fullmatch(r'\.[A-Za-z0-9]{1,10}', suffix) else '.mp4'}"
                        await _download(video, local_video)
                        event_files.append({"name": video_name, "stored": local_video.name})
                        attached_files.append((video_name, local_video))

            if not text:
                # Only a voice note without caption whose transcript came back empty gets here.
                log.warning("Empty transcript: chat %s, message %s", msg.chat.id, msg.message_id)
                await send_api(bot, msg.answer("empty audio transcript."))
                return

            if opens_topic and has_audio:
                tid, title, message_ids = await _open_topic(bot, cur_cfg, msgs, said if said else text)
                await locks.enter_async_context(chat_locks.setdefault(_key(msg.chat.id, tid), asyncio.Lock()))
            # A transcript goes back as a reply to its audio, before the turn starts.
            for i, transcript in transcripts:
                for piece in pieces(transcript, str):
                    sent = await send_api(bot, SendMessage(
                        chat_id=msg.chat.id,
                        message_thread_id=tid,
                        text=piece,
                        reply_parameters=ReplyParameters(message_id=message_ids[i]),
                    ))
                    transcript_msg_ids.append(sent.message_id)

            if queue_message is None and not images and not attached_files and conv_id is not None and is_running(conv_id):
                pending_q = db.active_pending_question(conv_id)
                if pending_q is not None:
                    try:
                        db.answer_pending_question(pending_q["id"], text)
                    except ValueError:
                        # Resolved concurrently on another surface; continue and steer the running turn.
                        pass
                    else:
                        notify_conversation(conv_id)
                        await _edit_question_msg(bot, pending_q["id"], "answered", text)
                        return

            quoted = _quoted(msg)
            prompt = _wrap_telegram_prompt(msg.chat.type, user, text, attached_files, quoted)
            user_event = {
                "type": "user",
                "text": text,
                "images": image_names,
                "files": event_files,
                "at": time.time(),
                "tg_message_id": message_ids[0],
            } | ({"quoted": quoted} if quoted else {})
            if len(msgs) > 1:
                # Every item of an album belongs to the one event, so an edit of any of them finds it.
                user_event["tg_message_ids"] = message_ids
            # With nothing to wait for, a /queue message goes as any other does.
            if queue_message is not None and queue_waits(conversation_id):
                db.set_chat_state(ck, active_conversation_id=conversation_id)
                for m in msgs:
                    db.add_telegram_message(ck, m.message_id, conversation_id)
                for transcript_msg_id in transcript_msg_ids:
                    db.add_telegram_message(ck, transcript_msg_id, conversation_id)
                enqueue(
                    conversation_id,
                    source="telegram",
                    actor=users.actor_for_user(user),
                    chat_key=ck,
                    own_chat=msg.chat.type == "private",
                    prompt=prompt,
                    user_event=user_event,
                )
                await reply_plain(bot, msg, "queued. /queue lists what waits.")
                return

            # A message that starts a turn may get its effort from the decision model; one steered into a
            # running turn keeps that turn's, and a chat's /effort override always wins.
            if not is_running(conversation_id):
                effort = await decision.turn_effort(
                    cur_cfg, "telegram", None if new_session else conversation_id, said if said else text, model=model, effort=effort
                )
            explicit_title = topic_row["name"][:120] if topic_row is not None and topic_row["name"] else None
            # The turn of a message typed in "All" runs in the topic it opened.
            if opens_topic:
                ck = _key(msg.chat.id, tid)
                explicit_title = title
                # Not sooner: until its files are downloaded, the message is what a failure leaves to send again.
                await _delete_originals(bot, msgs)

            started = await start_or_steer(
                cur_cfg,
                conversation_id,
                source="telegram",
                actor=users.actor_for_user(user),
                own_chat=msg.chat.type == "private",
                prompt=prompt,
                images=images,
                user_event=user_event,
                model=model,
                effort=effort,
                title=explicit_title,
            )
            session_number = db.ensure_chat_session(ck, conversation_id)
            if opens_topic:
                db.set_chat_state(ck, active_conversation_id=conversation_id, model=model, effort=effort_override)
            else:
                db.set_chat_state(ck, active_conversation_id=conversation_id)
            for message_id in message_ids:
                db.add_telegram_message(ck, message_id, conversation_id)
            for transcript_msg_id in transcript_msg_ids:
                db.add_telegram_message(ck, transcript_msg_id, conversation_id)

            # The handler that follows this turn shows the steered message in its progress message and
            # delivers the answer. A turn that the web chat started has no such handler: this one follows it.
            if started.steered and _collecting[conversation_id] > 0:
                return
            _collecting[conversation_id] += 1

        await _deliver_turn(
            cur_cfg,
            msg,
            tid,
            started,
            reply_to=message_ids[0],
            session_number=session_number,
            new_session=new_session,
            switched_session=switched_session,
        )

    @dp.edited_message(F.text | F.caption | F.photo | F.document | F.video)
    async def handle_edited_message(msg: Message) -> None:
        cur_cfg = load_config()
        user = _allowed_user(msg.from_user)
        if user is None:
            return
        ck = _chat_key(msg)
        tid = _topic_id(msg)
        conversation_id = db.telegram_message_conversation(ck, msg.message_id)
        if conversation_id is None:
            return
        if msg.voice is not None or msg.audio is not None:
            # The stored text is the transcript, which a caption edit cannot rebuild.
            await reply_plain(bot, msg, "cannot edit a voice or audio message.")
            return
        raw_text = msg.text.strip() if msg.text is not None else (msg.caption.strip() if msg.caption is not None else "")
        queue_message = _queue_message(raw_text)
        if queue_message is not None:
            raw_text = queue_message
        for q in db.queued_messages(conversation_id):
            # Only a message typed in Telegram has tg_message_id.
            if q["source"] == "telegram" and msg.message_id in _tg_message_ids(q["user_event"]):
                if raw_text != q["user_event"]["text"]:
                    await reply_plain(bot, msg, "cannot edit a queued message: remove it with /queue and send it again.")
                return
        started: Started | None = None
        session_number = 0
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            if tid is not None:
                db.upsert_telegram_topic(msg.chat.id, tid)
            match_seq: int | None = None
            match_ev: dict | None = None
            earlier_user = False
            for seq, ev in db.conversation_events_with_seq(conversation_id):
                if ev["type"] != "user":
                    continue
                if msg.message_id in _tg_message_ids(ev):
                    match_seq = seq
                    match_ev = ev
                    break
                earlier_user = True
            if match_seq is None or match_ev is None:
                return

            if raw_text:
                new_text = raw_text
            elif match_ev["images"]:
                new_text = load_prompt("photo-no-caption")
            elif match_ev["files"]:
                new_text = load_prompt("file-no-caption", name=match_ev["files"][0]["name"])
            else:
                return

            if new_text == match_ev["text"]:
                return

            try:
                check_rewind(conversation_id, match_seq)
            except ValueError as e:
                await reply_plain(bot, msg, f"cannot edit: {e}.")
                return

            st = db.get_chat_state(ck)
            model = None if st is None else st["model"]
            effort = None if st is None else st["effort"]
            # Asked before anything is removed: a failing decision model then leaves the conversation as it was.
            effort = await decision.turn_effort(
                cur_cfg, "telegram", conversation_id if earlier_user else None, new_text, model=model, effort=effort
            )

            await stop_and_wait(conversation_id)
            rewound = rewind_conversation(conversation_id, match_seq)
            if rewound.note:
                await reply_plain(bot, msg, rewound.note)

            ev = rewound.user_event
            uploads_dir = ensure_conv_dirs(conversation_id) / "uploads"
            images = load_event_images(conversation_id, ev["images"])
            attached_files = [(name, uploads_dir / name) for name in ev["images"]] + [
                (f["name"], uploads_dir / f["stored"]) for f in ev["files"]
            ]
            quoted = _quoted(msg)
            user_event = {
                "type": "user",
                "text": new_text,
                "images": list(ev["images"]),
                "files": list(ev["files"]),
                "at": time.time(),
                "tg_message_id": msg.message_id,
            } | ({"quoted": quoted} if quoted else {})
            if "fork" in ev:
                user_event["fork"] = True
            if rewound.unanswered:
                user_event["unanswered"] = rewound.unanswered
            prompt = wrap_carried(
                _wrap_telegram_prompt(msg.chat.type, user, new_text, attached_files, quoted), user_event
            )
            # A topic's name owns its conversation's title.
            if rewound.is_first_turn and tid is None:
                db.set_conversation_title(conversation_id, new_text[:120])

            started = await start_or_steer(
                cur_cfg,
                conversation_id,
                source="telegram",
                actor=users.actor_for_user(user),
                own_chat=msg.chat.type == "private",
                prompt=prompt,
                images=images,
                user_event=user_event,
                model=model,
                effort=effort,
            )
            session_number = db.ensure_chat_session(ck, conversation_id)
            db.set_chat_state(ck, active_conversation_id=conversation_id)
            _collecting[conversation_id] += 1

        await _deliver_turn(
            cur_cfg,
            msg,
            tid,
            started,
            reply_to=msg.message_id,
            session_number=session_number,
            new_session=False,
            switched_session=True,
        )

    return bot, dp


async def setup_bot_commands(bot: Bot, cfg: Config) -> None:
    commands = [BotCommand(command=name, description=desc) for name, desc in KNOWN_COMMANDS]
    # Telegram only: the web chat has a Queue button instead.
    commands.append(BotCommand(command="queue", description="Queue a message, or list what waits"))
    await bot.set_my_commands(commands)
    if cfg.telegram is not None:
        topics = cfg.telegram.topics
        await send_api(
            bot,
            # Users never create topics: Telegram clients do not show a bot's rename of one they created, so
            # the bot creates every topic with its name (_open_topic).
            SetMySettings(
                has_topics_enabled=topics,
                allows_users_to_create_topics=False,
            ),
        )
