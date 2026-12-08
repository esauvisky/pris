import asyncio
import base64
import hashlib
import html
import logging
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import (
    EditMessageText,
    SendAudio,
    SendDocument,
    SendMessage,
    SendPhoto,
    SendVoice,
    TelegramMethod,
)
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageGenerationStopped,
    User as TgUser,
)

from pris.channels.telegram.format import (
    MAX_TG_LEN,
    clip,
    pieces,
    reply_plain,
    send_api,
    tg_len,
)
from pris.channels.telegram.progress import Progress
from pris.core import db, decision, users, websessions
from pris.core.commands import (
    COMMAND_RE,
    KNOWN_COMMANDS,
    Choice,
    CommandResult,
    execute_command,
    parse_command,
)
from pris.core.config import Config, load_config, load_prompt
from pris.core.users import Actor, User
from pris.core.runtime import (
    Started,
    collect_turn_output,
    ensure_conv_dirs,
    is_running,
    notify_conversation,
    start_or_steer,
)
from pris.core.speech import transcribe_groq

log = logging.getLogger("pris.telegram")

# Bot API cap for InlineKeyboardButton.callback_data (UTF-8 bytes).
MAX_CALLBACK_BYTES = 64
MAX_CALLBACK_TOKENS = 512

# Handlers and post-restart continuations that are collecting each conversation's output. A message steered
# into a turn that one of them already follows needs no second collector.
_collecting: Counter[str] = Counter()

# Live ask_user Telegram messages: qid -> (chat_id, message_id, question_text), plus in-flight send tasks
# so edits always wait for the send to finish and never race.
_question_msgs: dict[str, tuple[int, int, str]] = {}
_question_send_tasks: dict[str, asyncio.Task] = {}

@dataclass
class _Delivery:
    """A turn whose output a handler is collecting for a chat."""

    conversation_id: str
    # Another conversation's turn ran in the same chat while this one did. Its answer is then sent as a
    # reply, so that it shows which message it answers.
    concurrent: bool = False


# chat key -> the turns being delivered to that chat.
_deliveries: dict[str, list[_Delivery]] = {}
# (chat id, draft id) of a live draft -> its conversation, for the draft's Stop button.
_draft_conversations: dict[tuple[int, int], str] = {}


async def _send_question_msg(
    bot: Bot,
    chat_id: int,
    topic_id: int | None,
    conversation_id: str,
    qid: str,
    question: str,
    options: list[str] | None,
) -> None:
    markup: InlineKeyboardMarkup | None = None
    if options:
        buttons = [
            InlineKeyboardButton(text=opt, callback_data=f"ans:{qid}:{idx}")
            for idx, opt in enumerate(options)
        ]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        markup = InlineKeyboardMarkup(inline_keyboard=rows)
        footer = "<i>Pick an option or reply with your own answer.</i>"
    else:
        footer = "<i>Reply with your answer.</i>"
    text = f"<b>Question</b>\n{html.escape(clip(question, MAX_TG_LEN - 300), quote=False)}\n\n{footer}"
    try:
        sent = await send_api(
            bot,
            SendMessage(
                chat_id=chat_id,
                message_thread_id=topic_id,
                text=text,
                parse_mode="HTML",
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


async def _edit_question_msg(bot: Bot, qid: str, status: str, answer: str | None) -> None:
    send_task = _question_send_tasks.get(qid)
    if send_task is not None and not send_task.done():
        await send_task
    _question_send_tasks.pop(qid, None)
    info = _question_msgs.pop(qid, None)
    if info is None:
        return
    chat_id, message_id, question = info
    q_text = html.escape(clip(question, MAX_TG_LEN - 600), quote=False)
    if status == "answered":
        ans_text = html.escape(clip(answer, 500), quote=False)
        text = f"<b>Question</b>\n{q_text}\n\n→ {ans_text}"
    else:
        label = "(timed out)" if status == "timeout" else "(cancelled)"
        text = f"<b>Question</b>\n{q_text}\n\n<i>{label}</i>"
    try:
        await send_api(
            bot,
            EditMessageText(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode="HTML",
                reply_markup=None,
            ),
        )
    except TelegramAPIError:
        # The answer is already recorded in SQLite; editing can fail if the user deleted the prompt message
        # or Telegram rejects a redundant edit after a concurrent surface update.
        log.exception("Failed to edit question %s", qid)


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


async def deliver_turn_to_chat(
    bot: Bot,
    cfg: Config,
    chat_id: int,
    topic_id: int | None,
    started: Started,
    *,
    reply_to: int | None,
    session_number: int,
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
        session_number=session_number,
        new_session=new_session,
    )
    _draft_conversations[(chat_id, progress.draft_id)] = conversation_id
    question_tasks: list[asyncio.Task] = []
    turn_qids: set[str] = set()

    def _on_event(ev: dict) -> None:
        progress.add(ev)
        if ev["type"] == "question":
            qid = ev["id"]
            turn_qids.add(qid)
            task = asyncio.create_task(
                _send_question_msg(bot, chat_id, topic_id, conversation_id, qid, ev["question"], ev["options"])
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
        sent_ids = await progress.finish(
            out.text,
            interrupted=out.interrupted,
            reply_to=reply_to if switched_session or delivery.concurrent else None,
        )
        for message_id in sent_ids:
            db.add_telegram_message(chat_key, message_id, conversation_id)
    finally:
        deliveries.remove(delivery)
        del _draft_conversations[(chat_id, progress.draft_id)]
        for task in question_tasks:
            if not task.done():
                task.cancel()
        for qid in turn_qids:
            _question_send_tasks.pop(qid, None)
            _question_msgs.pop(qid, None)
        progress.stop()
        typing_stop.set()
        await typing_task

    if out.error is not None:
        log.error("Turn of conversation %s failed: %s", conversation_id, out.error)
        for chunk in pieces(f"error: {out.error}", str):
            await _send(SendMessage(chat_id=chat_id, message_thread_id=topic_id, text=chunk))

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

    async def _exec_command(cur_cfg: Config, ck: str, cmd: str, args: str, actor: Actor) -> CommandResult:
        st = db.get_chat_state(ck)
        conv_id = None if st is None else st["active_conversation_id"]
        return await execute_command(
            cur_cfg, cmd, args, chat_key=ck, active_conversation_id=conv_id, actor=actor
        )

    async def _deliver_turn(
        cur_cfg: Config,
        msg: Message,
        tid: int | None,
        started: Started,
        *,
        session_number: int,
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
                reply_to=msg.message_id,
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
        elif event.update.callback_query is not None:
            cb = event.update.callback_query
            if _allowed_user(cb.from_user) is None:
                return
            await cb.answer(clip(f"error: {type(event.exception).__name__}: {event.exception}", 200), show_alert=True)

    @dp.message(F.text.regexp(COMMAND_RE))
    async def handle_command(msg: Message) -> None:
        cur_cfg = load_config()
        user = _allowed_user(msg.from_user)
        if user is None:
            return
        cmd, args = parse_command(msg.text)
        ck = _chat_key(msg)
        tid = _topic_id(msg)
        if cmd in ("new", "resume", "retry"):
            started: Started | None = None
            session_number = 0
            turn_new = False
            turn_switched = False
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
                    if (
                        not turn.undone
                        and cur_cfg.decision is not None
                        and cur_cfg.decision.efforts is not None
                        and effort is None
                        and not is_running(turn.conversation_id)
                    ):
                        effort = await decision.pick_effort(
                            cur_cfg, None if turn.new_session else turn.conversation_id, turn.prompt
                        )
                    prompt = turn.prompt
                    if not turn.undone and msg.chat.type != "private":
                        prompt = load_prompt("telegram-sender", user_name=user.name, text=prompt)
                    started = await start_or_steer(
                        cur_cfg,
                        turn.conversation_id,
                        source="telegram",
                        actor=users.actor_for_user(user),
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
                    turn_switched = turn.new_session or turn.switched_session
            if started is not None:
                await _deliver_turn(
                    cur_cfg,
                    msg,
                    tid,
                    started,
                    session_number=session_number,
                    new_session=turn_new,
                    switched_session=turn_switched,
                )
                return
        else:
            res = await _exec_command(cur_cfg, ck, cmd, args, users.actor_for_user(user))
        await reply_plain(bot, msg, res.reply, reply_markup=_choices_markup(res.choices))

    @dp.callback_query(F.data.startswith("ans:"))
    async def handle_question_callback(callback: CallbackQuery) -> None:
        if _allowed_user(callback.from_user) is None:
            await callback.answer()
            return
        parts = callback.data.split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            await callback.answer("invalid option.", show_alert=True)
            return
        _, qid, idx_str = parts
        idx = int(idx_str)
        q = db.get_pending_question(qid)
        if q is None:
            await callback.answer("question not found.", show_alert=True)
            return
        if q["status"] != "pending":
            await _edit_question_msg(bot, qid, q["status"], q["answer"])
            await callback.answer(f"question already {q['status']}.", show_alert=True)
            return
        options = q["options"]
        if options is None or not (0 <= idx < len(options)):
            await callback.answer("invalid option.", show_alert=True)
            return
        chosen = options[idx]
        try:
            db.answer_pending_question(qid, chosen)
        except ValueError:
            await callback.answer("question no longer pending.", show_alert=True)
            return
        notify_conversation(q["conversation_id"])
        await _edit_question_msg(bot, qid, "answered", chosen)
        await callback.answer()

    @dp.callback_query(F.data.startswith("pa:"))
    async def handle_approval_callback(callback: CallbackQuery) -> None:
        admin = users.user_by_telegram_id(callback.from_user.id)
        # Purchase approvals are decided by admins; anybody else's press does nothing.
        if admin is None or not admin.is_admin:
            await callback.answer()
            return
        parts = callback.data.split(":")
        if len(parts) != 3 or parts[2] not in ("a", "d"):
            await callback.answer("invalid button.", show_alert=True)
            return
        approval_id = parts[1]
        status = "approved" if parts[2] == "a" else "denied"
        try:
            row = db.decide_purchase_approval(approval_id, status, admin.id, admin.name)
        except KeyError:
            await callback.answer("approval not found.", show_alert=True)
            return
        except ValueError:
            # Decided before this press (another admin, the admin panel) or timed out.
            current = db.get_purchase_approval(approval_id)
            await callback.answer(f"already {current['status']}.", show_alert=True)
            return
        notify_conversation(row["conversation_id"])
        # The Bot API may deliver an InaccessibleMessage or None when the message is too old or was deleted.
        if isinstance(callback.message, Message):
            await send_api(bot, EditMessageText(
                chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
                text=f"{callback.message.text}\n\n{status} by {admin.name}",
                reply_markup=None,
            ))
        await callback.answer(f"{status}.")

    @dp.stopped_message_generation()
    async def handle_stop_button(stopped: MessageGenerationStopped) -> None:
        # The Stop button of a live draft. Drafts exist only in private chats, where the chat id is the
        # Telegram id of the person. The draft is not answered: the turn ends as a message that says Stopped.
        user = users.user_by_telegram_id(stopped.chat.id)
        if user is None:
            return
        # A chat runs several sessions at once, each with a draft of its own: the button stops its own turn.
        conv_id = _draft_conversations.get((stopped.chat.id, stopped.draft_id))
        # A draft stays on screen for a moment after its turn ended; there is nothing to stop then.
        if conv_id is None:
            return
        await execute_command(
            load_config(),
            "stop",
            "",
            chat_key=_key(stopped.chat.id, stopped.message_thread_id),
            active_conversation_id=conv_id,
            actor=users.actor_for_user(user),
        )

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
        ck = _chat_key(msg)
        if cmd in ("new", "resume", "retry"):
            async with chat_locks.setdefault(ck, asyncio.Lock()):
                res = await _exec_command(cur_cfg, ck, cmd, args, users.actor_for_user(user))
        else:
            res = await _exec_command(cur_cfg, ck, cmd, args, users.actor_for_user(user))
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
        await callback.answer()

    @dp.message(F.text | F.caption | F.photo | F.voice | F.audio | F.document)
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

        ck = _chat_key(msg)
        tid = _topic_id(msg)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            st = db.get_chat_state(ck)
            conv_id = None if st is None else st["active_conversation_id"]
            # This chat's /model and /effort overrides. None: no override, the turn uses the agent profile's value.
            model = None if st is None else st["model"]
            effort = None if st is None else st["effort"]

            active_conv_id = conv_id
            # A reply to a message of a session goes to that session, whichever one the chat is in now.
            # reply_to_message is set only on a reply; a message no session was recorded for (a cron
            # delivery, a topic's service message) leaves the reply to the chat's session.
            replied_conv = None
            if msg.reply_to_message is not None:
                replied_conv = db.telegram_message_conversation(ck, msg.reply_to_message.message_id)
            # With the decision model judging sessions, the idle and daily resets only decide for a message
            # there is nothing to judge in (a bare photo or file); that waits until the message is read.
            judges = cur_cfg.decision is not None and cur_cfg.decision.telegram_new_probability is not None
            stale = False
            if replied_conv is not None:
                conv_id = replied_conv
            elif conv_id is not None and not is_running(conv_id):
                now = time.time()
                last = db.get_conversation(conv_id)["last_activity_at"]
                last_dt = datetime.fromtimestamp(last, tz=cur_cfg.timezone)
                now_dt = datetime.fromtimestamp(now, tz=cur_cfg.timezone)
                reset_today = now_dt.replace(hour=cur_cfg.session_reset.at_hour, minute=0, second=0, microsecond=0)
                stale = (now - last) > cur_cfg.session_reset.idle_minutes * 60 or last_dt < reset_today <= now_dt
                if stale and not judges:
                    conv_id = None

            download_conv_id = str(uuid.uuid4()) if conv_id is None else conv_id
            conversation_id = download_conv_id
            uploads_dir = ensure_conv_dirs(download_conv_id) / "uploads"

            # Text and caption are optional in the Bot API: a bare photo, voice note or file has neither.
            if msg.text is not None:
                text = msg.text.strip()
            elif msg.caption is not None:
                text = msg.caption.strip()
            else:
                text = ""
            # What the person wrote or spoke, without the stand-in text of a bare photo or file.
            said = text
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
                said = f"{said}\n{transcript}".strip()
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

            if not images and not attached_files and conv_id is not None and is_running(conv_id):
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

            # With the decision model judging sessions, one call compares the active session against up to
            # OTHER_SESSIONS_LIMIT other sessions from the last 24 h (20 messages across them) and NEW.
            # A reply chose its session already.
            new_session = conv_id is None
            switched_session = replied_conv is not None and active_conv_id is not None and replied_conv != active_conv_id
            if judges and replied_conv is None and conv_id is not None:
                if said:
                    active_seq = db.ensure_chat_session(ck, conv_id)
                    other_rows = db.recent_chat_sessions(
                        ck,
                        exclude=conv_id,
                        since=time.time() - decision.OTHER_SESSIONS_WINDOW_SECONDS,
                        limit=decision.OTHER_SESSIONS_LIMIT,
                    )
                    picked = await decision.route_session(
                        cur_cfg,
                        (active_seq, conv_id),
                        [(r["seq"], r["conversation_id"]) for r in other_rows],
                        said,
                        cur_cfg.decision.telegram_new_probability,
                    )
                    if picked is None:
                        conversation_id = str(uuid.uuid4())
                        new_session = True
                        switched_session = True
                    elif picked != conv_id:
                        conversation_id = picked
                        switched_session = True
                elif stale:
                    conversation_id = str(uuid.uuid4())
                    new_session = True
            if conversation_id != download_conv_id and attached_files:
                new_uploads = ensure_conv_dirs(conversation_id) / "uploads"
                attached_files = [(name, path.rename(new_uploads / path.name)) for name, path in attached_files]

            # If routing resumed another running session that has a pending question, answer it directly.
            if (
                switched_session
                and not new_session
                and not images
                and not attached_files
                and is_running(conversation_id)
            ):
                pending_q = db.active_pending_question(conversation_id)
                if pending_q is not None:
                    try:
                        db.answer_pending_question(pending_q["id"], text)
                    except ValueError:
                        pass
                    else:
                        notify_conversation(conversation_id)
                        await _edit_question_msg(bot, pending_q["id"], "answered", text)
                        return

            # A message that starts a turn may get its effort from the decision model; one steered into a
            # running turn keeps that turn's, and a chat's /effort override always wins.
            if (
                cur_cfg.decision is not None
                and cur_cfg.decision.efforts is not None
                and effort is None
                and not is_running(conversation_id)
            ):
                effort = await decision.pick_effort(
                    cur_cfg, None if new_session else conversation_id, said if said else text
                )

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
                actor=users.actor_for_user(user),
                prompt=prompt,
                images=images,
                user_event={"type": "user", "text": text, "images": image_names, "files": event_files, "at": time.time()},
                model=model,
                effort=effort,
            )
            session_number = db.ensure_chat_session(ck, conversation_id)
            db.set_chat_state(ck, active_conversation_id=conversation_id)
            db.add_telegram_message(ck, msg.message_id, conversation_id)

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
            session_number=session_number,
            new_session=new_session,
            switched_session=switched_session,
        )

    return bot, dp


async def setup_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands([BotCommand(command=name, description=desc) for name, desc in KNOWN_COMMANDS])
