import asyncio
import base64
import logging
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import BotCommand, FSInputFile, Message

from pris import db
from pris.agent import Turn
from pris.config import Config, load_config, load_prompt
from pris.runtime import RUNS, Run, _drive, _log_failure, ensure_conv_dirs, start_or_steer
from pris.voice import transcribe_groq

log = logging.getLogger("pris.telegram")
TZ = ZoneInfo("America/Sao_Paulo")
MAX_TG_LEN = 4000


def _topic_id(msg: Message) -> int | None:
    # A plain reply in a non-forum supergroup also carries message_thread_id; only is_topic_message marks a topic.
    return msg.message_thread_id if msg.is_topic_message else None


def _chat_key(msg: Message) -> str:
    tid = _topic_id(msg)
    return f"{msg.chat.id}:{tid}" if tid else str(msg.chat.id)


def _should_reset(conv: dict, cfg: Config) -> bool:
    now = time.time()
    last = conv["last_activity_at"]
    if (now - last) > cfg.reset_idle_minutes * 60:
        return True
    last_dt = datetime.fromtimestamp(last, tz=TZ)
    now_dt = datetime.fromtimestamp(now, tz=TZ)
    reset_today = now_dt.replace(hour=cfg.reset_at_hour, minute=0, second=0, microsecond=0)
    if last_dt < reset_today <= now_dt:
        return True
    return False


def _split_chunks(text: str, limit: int = MAX_TG_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks = []
    cur = text
    while len(cur) > limit:
        cut = cur.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(cur[:cut])
        cur = cur[cut:].lstrip("\n")
    if cur:
        chunks.append(cur)
    return chunks


async def _fetch_cpa_models(cfg: Config) -> list[str]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{cfg.cpa_base_url}/v1/models",
            headers={"Authorization": f"Bearer {cfg.cpa_api_key}"},
        )
    r.raise_for_status()
    return [m["id"] for m in r.json().get("data", [])]


def build_telegram_bot(cfg: Config) -> tuple[Bot, Dispatcher]:
    bot = Bot(token=cfg.telegram_bot_token)
    dp = Dispatcher()
    # aiogram runs every update as its own task; this serializes resolving and starting a chat's conversation.
    chat_locks: dict[str, asyncio.Lock] = {}

    def _allowed(msg: Message) -> str | None:
        uid = str(msg.from_user.id) if msg.from_user else ""
        return cfg.telegram_allowed_users.get(uid)

    @dp.message(Command("new"))
    async def cmd_new(msg: Message) -> None:
        if _allowed(msg) is None:
            return
        ck = _chat_key(msg)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            st = db.get_chat_state(ck)
            if st and st["active_conversation_id"] in RUNS:
                await RUNS[st["active_conversation_id"]].turn.stop()
            db.set_chat_state(ck, clear_conversation=True)
        await msg.answer("nova sessão.")

    @dp.message(Command("stop"))
    async def cmd_stop(msg: Message) -> None:
        if _allowed(msg) is None:
            return
        ck = _chat_key(msg)
        st = db.get_chat_state(ck)
        conv_id = st["active_conversation_id"] if st else None
        run = RUNS.get(conv_id) if conv_id else None
        if run is None or run.turn.finished:
            await msg.answer("nada rodando.")
            return
        await run.turn.stop()
        await msg.answer("parado.")

    @dp.message(Command("model"))
    async def cmd_model(msg: Message) -> None:
        if _allowed(msg) is None:
            return
        ck = _chat_key(msg)
        parts = (msg.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            st = db.get_chat_state(ck)
            cur = (st and st["model"]) or cfg.default_model
            models = await _fetch_cpa_models(cfg)
            listing = "\n".join(f"- {m}" for m in models)
            await msg.answer(f"atual: {cur}\n\ndisponíveis:\n{listing}\n\nuso: /model <id>")
            return
        chosen = parts[1].strip()
        db.set_chat_state(ck, model=chosen)
        await msg.answer(f"modelo: {chosen}")

    @dp.message(Command("cron"))
    async def cmd_cron(msg: Message) -> None:
        if _allowed(msg) is None:
            return
        jobs = db.list_cron_jobs()
        if not jobs:
            await msg.answer("nenhum cron.")
            return
        lines = []
        for j in jobs:
            flag = "ON" if j["enabled"] else "OFF"
            sched = j["schedule_expr"] or j["run_at"] or ""
            nxt = datetime.fromtimestamp(j["next_run_at"], tz=TZ).strftime("%d/%m %H:%M") if j["next_run_at"] else "-"
            # last_status is NULL until the job's first run.
            lines.append(f"[{flag}] {j['id']} | {j['name']} ({j['kind']}: {sched}) próx: {nxt} | último: {j['last_status'] or '-'}")
        await msg.answer("\n".join(lines))

    @dp.message(Command("status"))
    async def cmd_status(msg: Message) -> None:
        if _allowed(msg) is None:
            return
        ck = _chat_key(msg)
        st = db.get_chat_state(ck)
        cur_model = (st and st["model"]) or cfg.default_model
        conv_id = st["active_conversation_id"] if st else None
        running = conv_id in RUNS if conv_id else False
        sess_label = conv_id or "(nova)"
        await msg.answer(f"pris online\nmodelo: {cur_model}\nsessão: {sess_label}\nrodando: {running}")

    @dp.message(F.text | F.caption | F.photo | F.voice | F.audio | F.document)
    async def handle_message(msg: Message) -> None:
        user_name = _allowed(msg)
        if user_name is None:
            return

        current_cfg = load_config()
        ck = _chat_key(msg)
        tid = _topic_id(msg)
        async with chat_locks.setdefault(ck, asyncio.Lock()):
            st = db.get_chat_state(ck)
            conv_id = st["active_conversation_id"] if st else None
            model = (st and st["model"]) or current_cfg.default_model

            if conv_id is not None:
                conv = db.get_conversation(conv_id)
                if conv is None or (conv_id not in RUNS and _should_reset(conv, current_cfg)):
                    conv_id = None

            target_id = conv_id or str(uuid.uuid4())
            conv_dir = ensure_conv_dirs(target_id)
            uploads_dir = conv_dir / "uploads"

            text = (msg.text or msg.caption or "").strip()
            images: list[dict] = []
            attached_files: list[tuple[str, Path]] = []

            if msg.voice or msg.audio:
                media = msg.voice or msg.audio
                ext = ".ogg" if msg.voice else Path(getattr(media, "file_name", None) or "audio.mp3").suffix or ".mp3"
                local_audio = uploads_dir / f"{uuid.uuid4().hex}{ext}"
                await bot.download(media, destination=local_audio)
                transcript = await transcribe_groq(current_cfg, local_audio, language="pt")
                text = f"{text}\n\n[áudio transcrito]: {transcript}".strip() if text else transcript
                if msg.audio:
                    attached_files.append((msg.audio.file_name or local_audio.name, local_audio))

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
                orig = doc.file_name or "file"
                safe_suffix = Path(orig).suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", Path(orig).suffix) else ""
                local_doc = uploads_dir / f"{uuid.uuid4().hex}{safe_suffix}"
                await bot.download(doc, destination=local_doc)
                if doc.mime_type in ("image/png", "image/jpeg"):
                    b64 = base64.b64encode(local_doc.read_bytes()).decode("ascii")
                    images.append({"media_type": doc.mime_type, "data": b64})
                attached_files.append((orig, local_doc))
                if not text:
                    text = load_prompt("file-no-caption", name=orig)

            if not text and not images and not attached_files:
                # Only a voice note whose transcript came back empty gets here.
                await msg.answer("não entendi o áudio.")
                return

            prompt = text
            if attached_files:
                prompt += "\n\nAttached files:\n" + "\n".join(
                    f"- {path} (uploaded as {orig!r})" for orig, path in attached_files
                )
            # Telegram fills quote / reply_to_message only when the user replied to something. In a forum
            # topic every message replies to the topic's service message, which has no text.
            quoted = ""
            if msg.quote is not None:
                quoted = msg.quote.text
            elif msg.reply_to_message is not None:
                quoted = msg.reply_to_message.text or msg.reply_to_message.caption or ""
            if quoted:
                prompt = load_prompt("reply-context", quoted=quoted, text=prompt)

            user_event = {"type": "user", "text": text, "images": [], "files": [], "at": time.time()}
            out_dir = conv_dir / "out"
            before_files = {p.name: p.stat().st_mtime_ns for p in out_dir.iterdir() if p.is_file()}

            if conv_id is None:
                db.create_conversation(
                    target_id,
                    source="telegram",
                    user_id=user_name,
                    title=text[:120],
                    model=model,
                    chat_id=str(msg.chat.id),
                    thread_id=str(tid) if tid else None,
                )
                db.set_chat_state(ck, active_conversation_id=target_id, model=model)
                after = db.event_count(target_id)
                db.append_event(target_id, user_event)
                turn = Turn(
                    cfg=current_cfg,
                    conversation_id=target_id,
                    user_name=user_name,
                    channel="telegram",
                    model=model,
                    prompt=prompt,
                    images=images,
                    conversation=conv_dir,
                    resume=False,
                    enable_browser=True,
                )
                run = RUNS[target_id] = Run(turn)
                run.task = asyncio.create_task(_drive(target_id, run))
                run.task.add_done_callback(_log_failure)
                steered = False
                actual_conv_id = target_id
            else:
                actual_conv_id, after, run, steered = await start_or_steer(
                    cfg=current_cfg,
                    conversation_id=conv_id,
                    source="telegram",
                    user_name=user_name,
                    prompt=prompt,
                    images=images,
                    user_event=user_event,
                    model=model,
                    chat_id=str(msg.chat.id),
                    thread_id=str(tid) if tid else None,
                    enable_browser=True,
                )
                db.set_chat_state(ck, active_conversation_id=actual_conv_id, model=model)

        if steered:
            return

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
        texts: list[str] = []
        error: str | None = None
        interrupted = False
        seen = after
        try:
            while True:
                cur_run = RUNS.get(actual_conv_id)
                changed = None if cur_run is None else cur_run.changed
                for ev in db.conversation_events(actual_conv_id, seen):
                    seen += 1
                    if ev["type"] == "text" and ev["agent"] is None:
                        texts.append(ev["text"])
                    elif ev["type"] == "error":
                        error = ev["message"]
                    elif ev["type"] == "result":
                        # A /stop or a steering message ends the turn with an error result that is not a failure.
                        interrupted = ev["interrupted"]
                        if ev["is_error"] and not interrupted:
                            # A failed API call has no errors list; its message is the result text.
                            error = "; ".join(str(x) for x in ev["errors"]) if ev["errors"] else ev["result"]
                            log.error("Turn %s ended with an error result: %s", actual_conv_id, error)
                if changed is None:
                    break
                await changed.wait()
        finally:
            typing_stop.set()
            await typing_task

        parts = [t.strip() for t in texts if t.strip()]
        if error:
            parts.append(f"erro: {error}")
        if parts:
            for chunk in _split_chunks("\n\n".join(parts)):
                await msg.answer(chunk)

        # A file absent from the snapshot is new; one whose mtime changed was rewritten by this turn.
        new_files = sorted(
            (p for p in out_dir.iterdir() if p.is_file() and before_files.get(p.name) != p.stat().st_mtime_ns),
            key=lambda p: p.stat().st_mtime,
        )
        for fp in new_files:
            fobj = FSInputFile(str(fp))
            suf = fp.suffix.lower()
            try:
                if suf in (".jpg", ".jpeg", ".png", ".webp"):
                    await msg.answer_photo(fobj)
                elif suf in (".mp3", ".m4a"):
                    await msg.answer_audio(fobj)
                elif suf in (".ogg", ".opus"):
                    await msg.answer_voice(fobj)
                else:
                    await msg.answer_document(fobj)
            except TelegramAPIError as e:
                # One rejected file must not cost the user the remaining ones.
                log.exception("Failed to send %s", fp)
                await msg.answer(f"falha ao enviar {fp.name}: {e}")

        if not parts and not new_files and not interrupted:
            await msg.answer("(o turno terminou sem resposta)")

    return bot, dp


async def setup_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands([
        BotCommand(command="new", description="Nova sessão"),
        BotCommand(command="stop", description="Parar execução atual"),
        BotCommand(command="model", description="Ver ou trocar modelo"),
        BotCommand(command="cron", description="Listar agendamentos"),
        BotCommand(command="status", description="Status da Pris"),
    ])
