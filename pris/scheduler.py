import asyncio
import logging
import time

from aiogram import Bot
from aiogram.types import FSInputFile

from pris import db
from pris.config import load_config
from pris.runtime import collect_turn_output, start_or_steer

log = logging.getLogger("pris.scheduler")

# One cron turn at a time: they share the browser, and after downtime every overdue job is due at once.
_turn_lock = asyncio.Lock()


async def _run_job(bot: Bot, job: dict, stop_event: asyncio.Event) -> None:
    cfg = load_config()
    # deliver_chat_id is "<chat_id>" or "<chat_id>:<topic_id>"; no topic means the chat itself.
    chat, _, topic = job["deliver_chat_id"].partition(":")
    chat_id = int(chat)
    topic_id = int(topic) if topic else None
    try:
        async with _turn_lock:
            if stop_event.is_set():
                # Not marked as run, so the job is still due after the restart.
                log.warning("Cron job %s not started: shutting down", job["id"])
                return
            log.info("Running cron job %s (%s)", job["id"], job["name"])
            db.mark_cron_ran(job, "running")
            user_event = {
                "type": "user",
                "text": f"[cron: {job['name']}]\n{job['prompt']}",
                "images": [],
                "files": [],
                "at": time.time(),
            }
            conv_id, after, _, _ = await start_or_steer(
                cfg=cfg,
                conversation_id=None,
                source="cron",
                user_name="cron",
                prompt=job["prompt"],
                images=[],
                user_event=user_event,
                model=cfg.default_model,
                chat_id=chat,
                thread_id=topic or None,
                enable_browser=True,
            )
            text, files, error = await collect_turn_output(conv_id, after)
        if error:
            log.error("Cron job %s failed: %s", job["id"], error)
            db.mark_cron_ran(job, f"error: {error[:200]}")
            await bot.send_message(chat_id=chat_id, message_thread_id=topic_id, text=f"cron {job['name']} falhou: {error}"[:4000])
            return
        # A turn that did not fail ends with its result event. Shutdown interrupts running turns; the job
        # keeps its "running" mark, under which it is still due after the restart.
        if stop_event.is_set() and db.conversation_events(conv_id, after)[-1]["interrupted"]:
            log.warning("Cron job %s interrupted by shutdown", job["id"])
            return
        cleaned = (text or "").strip()
        if cleaned and cleaned.upper() not in ("NO_ALERT", "SILENT", "NONE"):
            for i in range(0, len(cleaned), 4000):
                await bot.send_message(chat_id=chat_id, message_thread_id=topic_id, text=cleaned[i : i + 4000])
        for fp in files:
            await bot.send_document(chat_id=chat_id, message_thread_id=topic_id, document=FSInputFile(str(fp)))
        db.mark_cron_ran(job, "ok")
    except Exception as e:
        log.exception("Cron job %s raised", job["id"])
        db.mark_cron_ran(job, f"exception: {e}")
        await bot.send_message(chat_id=chat_id, message_thread_id=topic_id, text=f"cron {job['name']} falhou: {e}"[:4000])


async def scheduler_loop(bot: Bot, stop_event: asyncio.Event) -> None:
    log.info("Cron scheduler started")
    running: dict[str, asyncio.Task] = {}
    while not stop_event.is_set():
        for job in db.due_cron_jobs():
            if job["id"] in running:
                continue
            task = asyncio.create_task(_run_job(bot, job, stop_event))
            running[job["id"]] = task
            task.add_done_callback(lambda _t, jid=job["id"]: running.pop(jid))
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=15.0)
        except asyncio.TimeoutError:
            pass
    # Jobs whose turn the shutdown interrupted still record their status and deliver before the bot session closes.
    if running:
        await asyncio.wait(running.values())
