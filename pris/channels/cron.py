import asyncio
import logging
import time
import uuid

from aiogram import Bot
from aiogram.types import FSInputFile

from pris.channels.telegram.format import send_answer, send_brain_notice
from pris.core import db
from pris.core.config import load_config, load_prompt
from pris.core.runtime import collect_turn_output, start_or_steer

log = logging.getLogger("pris.cron")

# A cron turn whose final answer is exactly this token sends no text. prompts/cron.md tells the model about it.
SILENCE_TOKEN = "[SILENT]"

# One cron turn at a time: they share external resources, and after downtime every overdue job is due at once.
_turn_lock = asyncio.Lock()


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


def _on_job_done(running: dict[str, asyncio.Task], job_id: str, task: asyncio.Task) -> None:
    running.pop(job_id)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Cron job %s raised", job_id, exc_info=exc)


async def scheduler_loop(bot: Bot, stop_event: asyncio.Event) -> None:
    log.info("Cron scheduler started")
    running: dict[str, asyncio.Task] = {}
    stopping = asyncio.create_task(stop_event.wait())
    try:
        while not stop_event.is_set():
            for job in db.due_cron_jobs():
                if job["id"] in running:
                    continue
                task = asyncio.create_task(_run_job(bot, job, stop_event))
                running[job["id"]] = task
                task.add_done_callback(lambda t, jid=job["id"]: _on_job_done(running, jid, t))
            await asyncio.wait({stopping}, timeout=15.0)
    finally:
        stopping.cancel()
    # Jobs whose turn the shutdown interrupted still record their status and deliver before the bot session closes.
    if running:
        await asyncio.wait(running.values())
