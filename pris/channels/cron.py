import asyncio
import logging
import time
import uuid

from aiogram import Bot
from aiogram.types import FSInputFile

from pris.channels.telegram.format import send_answer, send_brain_notice
from pris.core import db, status
from pris.core.config import load_config, load_prompt
from pris.core.runtime import collect_turn_output, start_or_steer

log = logging.getLogger("pris.cron")

# A cron turn whose final answer is exactly this token sends no text. prompts/cron.md tells the model about it.
SILENCE_TOKEN = "[SILENT]"

# One cron turn at a time: they share external resources, and after downtime every overdue job is due at once.
_turn_lock = asyncio.Lock()
_bot: Bot | None = None
_stop_event: asyncio.Event | None = None
_running: dict[str, asyncio.Task] = {}


async def _run_job(bot: Bot, job: dict, stop_event: asyncio.Event) -> None:
    cfg = load_config()
    try:
        chat_id, topic_id = cfg.resolve_telegram_target(job["deliver_chat_id"])
    except ValueError:
        # The target left users after the job was created: the job does not run and the home channel is told.
        log.error(
            "Cron job %s (%s) skipped: delivery target %s not allowed",
            job["id"],
            job["name"],
            job["deliver_chat_id"],
        )
        db.mark_cron_ran(job, "error: delivery target not allowed")
        home_chat, home_topic = cfg.resolve_telegram_target(cfg.telegram.home_channel)
        await bot.send_message(
            chat_id=home_chat,
            message_thread_id=home_topic,
            text=f"cron {job['name']} ({job['id']}) skipped: delivery target {job['deliver_chat_id']} not allowed",
        )
        return
    async with _turn_lock:
        if stop_event.is_set():
            # Not marked as run, so the job is still due after the restart.
            log.warning("Cron job %s not started: shutting down", job["id"])
            return
        log.info("Running cron job %s (%s)", job["id"], job["name"])
        db.mark_cron_ran(job, "running")
        started = await start_or_steer(
            cfg,
            str(uuid.uuid4()),
            source="cron",
            user_name="cron",
            # Cron jobs run with full access.
            full_access=True,
            prompt=load_prompt("cron", name=job["name"], prompt=job["prompt"], silence_token=SILENCE_TOKEN),
            images=[],
            user_event={
                "type": "user",
                "text": f"[cron: {job['name']}]\n{job['prompt']}",
                "images": [],
                "files": [],
                "at": time.time(),
            },
            # NULL when the job has no model of its own: the cron profile's model is used.
            model=job["model"],
            # A job carries only a model, so the effort is always the cron profile's.
            effort=None,
            title=job["name"],
        )
        out = await collect_turn_output(started)
    if out.brain:
        admin_id = cfg.admin_telegram_id()
        for ev in out.brain:
            await send_brain_notice(bot, admin_id, None, ev)
    if out.error is not None:
        log.error("Cron job %s failed: %s", job["id"], out.error)
        db.mark_cron_ran(job, f"error: {out.error[:200]}")
        await bot.send_message(
            chat_id=chat_id,
            message_thread_id=topic_id,
            text=f"cron {job['name']} failed: {out.error}"[:4000],
        )
        return
    if stop_event.is_set() and out.interrupted:
        # Shutdown interrupts running turns. The job keeps its "running" mark, under which it is still due after the restart.
        log.warning("Cron job %s interrupted by shutdown", job["id"])
        return
    if out.text.strip() not in ("", SILENCE_TOKEN):
        await send_answer(bot, chat_id, topic_id, out.text)
    for fp in out.files:
        await bot.send_document(chat_id=chat_id, message_thread_id=topic_id, document=FSInputFile(str(fp)))
    # A turn somebody stopped from the web chat is not a completed run: a one-shot stays listed instead of being deleted.
    db.mark_cron_ran(job, "interrupted" if out.interrupted else "ok")


def _on_job_done(job_id: str, task: asyncio.Task) -> None:
    _running.pop(job_id)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Cron job %s raised", job_id, exc_info=exc)


def _start_job(bot: Bot, job: dict, stop_event: asyncio.Event) -> None:
    job_id = job["id"]
    task = asyncio.create_task(_run_job(bot, job, stop_event))
    _running[job_id] = task
    task.add_done_callback(lambda t, jid=job_id: _on_job_done(jid, t))


def is_scheduler_running() -> bool:
    return _bot is not None and _stop_event is not None and not _stop_event.is_set()


def running_job_ids() -> set[str]:
    return set(_running)


def run_job_now(job_id: str) -> None:
    """Starts job_id immediately in the background.
    Raises KeyError if job_id does not exist in cron_jobs.
    Raises RuntimeError if the cron scheduler is not running.
    Raises FileExistsError if job_id is already running."""
    job = db.get_cron_job(job_id)
    if job is None:
        raise KeyError(f"cron job not found: {job_id}")
    if not is_scheduler_running():
        raise RuntimeError("cron scheduler is not running")
    if job_id in _running:
        raise FileExistsError(f"cron job already running: {job_id}")
    _start_job(_bot, job, _stop_event)


async def scheduler_loop(bot: Bot, stop_event: asyncio.Event) -> None:
    global _bot, _stop_event
    _bot = bot
    _stop_event = stop_event
    status.set_channel_state("cron", "up")
    log.info("Cron scheduler started")
    stopping = asyncio.create_task(stop_event.wait())
    try:
        try:
            while not stop_event.is_set():
                for job in db.due_cron_jobs():
                    if job["id"] in _running:
                        continue
                    _start_job(bot, job, stop_event)
                await asyncio.wait({stopping}, timeout=15.0)
        finally:
            stopping.cancel()
        # Jobs whose turn the shutdown interrupted still record their status and deliver before the bot session closes.
        if _running:
            await asyncio.wait(list(_running.values()))
    finally:
        _bot = None
        _stop_event = None
        status.set_channel_state("cron", "down")
