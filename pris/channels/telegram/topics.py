import asyncio
import logging
import time

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import DeleteForumTopic

from pris.channels.telegram.format import clip, scrub_secrets, send_api
from pris.core import db
from pris.core.config import Config, load_config, load_prompt
from pris.core.runtime import is_running

log = logging.getLogger("pris.telegram.topics")

TITLE_MESSAGE_CHARS = 1500
TITLE_MAX_CHARS = 64
CLEANUP_INTERVAL_SECONDS = 3600.0
# Telegram error substrings indicating the topic was already removed manually.
_GONE_TOPIC_MARKERS = ("message thread not found", "topic_id_invalid", "topic_deleted")


def _clean_topic_title(raw: str) -> str:
    """Extracts a single clean title line suitable for Telegram's 1-128 char topic name."""
    line = next((part.strip() for part in raw.splitlines() if part.strip()), "")
    line = line.strip(" \t\"'`*_#")
    line = " ".join(line.split()).rstrip(".")
    title = clip(line, TITLE_MAX_CHARS).strip()
    if not title:
        raise ValueError(f"empty topic title from model: {raw!r}")
    return title


async def generate_topic_title(cfg: Config, message: str) -> str:
    """Asks the chat subagent model for a concise topic title summarizing `message`."""
    prompt = scrub_secrets(
        load_prompt("topic-title", message=clip(" ".join(message.split()), TITLE_MESSAGE_CHARS)),
        cfg.secret_values(),
    )
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.post(
            f"{cfg.llm.base_url}/v1/messages",
            headers={
                "x-api-key": cfg.llm.api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": cfg.agents["chat"].subagent.model,
                "max_tokens": 128,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
    r.raise_for_status()
    blocks = r.json()["content"]
    raw = "".join(b["text"] for b in blocks if b["type"] == "text")
    return _clean_topic_title(raw)


async def cleanup_stale_topics(bot: Bot, cfg: Config) -> int:
    """Deletes Telegram topics idle longer than `telegram.stale_topic_days`. Transcripts stay in SQLite."""
    if cfg.telegram is None or not cfg.telegram.topics or cfg.telegram.stale_topic_days is None:
        return 0
    cutoff = time.time() - cfg.telegram.stale_topic_days * 86400
    deleted = 0
    for row in db.stale_telegram_topics(cutoff):
        chat_id = row["chat_id"]
        topic_id = row["topic_id"]
        ck = f"{chat_id}:{topic_id}"
        st = db.get_chat_state(ck)
        if st is not None and st["active_conversation_id"] is not None and is_running(st["active_conversation_id"]):
            continue
        try:
            await send_api(bot, DeleteForumTopic(chat_id=chat_id, message_thread_id=topic_id))
        except TelegramBadRequest as e:
            if any(marker in str(e).lower() for marker in _GONE_TOPIC_MARKERS):
                log.info("Stale topic %s:%s already gone on Telegram; marking deleted", chat_id, topic_id)
                db.mark_telegram_topic_deleted(chat_id, topic_id)
                if st is not None and st["active_conversation_id"] is not None:
                    db.set_chat_state(ck, clear_conversation=True)
                continue
            log.exception("Failed to delete stale topic %s:%s", chat_id, topic_id)
            continue
        except TelegramAPIError:
            log.exception("Failed to delete stale topic %s:%s", chat_id, topic_id)
            continue
        db.mark_telegram_topic_deleted(chat_id, topic_id)
        if st is not None and st["active_conversation_id"] is not None:
            db.set_chat_state(ck, clear_conversation=True)
        deleted += 1
        log.info("Deleted stale Telegram topic %s:%s (%s)", chat_id, topic_id, row["name"])
    return deleted


async def topic_cleanup_loop(bot: Bot, stop_event: asyncio.Event, ready_task: asyncio.Task) -> None:
    """Periodically removes stale Telegram topics while keeping their transcripts in SQLite."""
    stopping = asyncio.create_task(stop_event.wait())
    try:
        await asyncio.wait({ready_task, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if stop_event.is_set() or ready_task.cancelled() or ready_task.exception() is not None:
            return
        while not stop_event.is_set():
            try:
                await cleanup_stale_topics(bot, load_config())
            except Exception:
                log.exception("Stale topic cleanup pass failed")
            await asyncio.wait({stopping}, timeout=CLEANUP_INTERVAL_SECONDS)
    finally:
        stopping.cancel()
