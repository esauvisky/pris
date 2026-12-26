"""Conversation titles the model writes (config.json["titles"]). A conversation started without a title of its
own is named at its 1st, 3rd, 9th, 27th... message, and keeps its title while it still fits."""
import asyncio
import logging

import httpx

from pris.core import db, decision
from pris.core.config import Config, load_prompt, scrub_secrets

log = logging.getLogger("pris.naming")

MESSAGES = 6  # newest user messages the title is written from
MESSAGE_CHARS = 600
TITLE_MAX_CHARS = 80

# Running title writers: the event loop keeps only weak references to tasks.
_TASKS: set[asyncio.Task] = set()
AWAITING_TITLE: set[str] = set()


def due(count: int) -> bool:
    """Whether the conversation is named at its count-th message: a power of 3."""
    while count % 3 == 0:
        count //= 3
    return count == 1


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _clean(raw: str) -> str:
    line = next((part.strip() for part in raw.splitlines() if part.strip()), "")
    line = " ".join(line.strip(" \t\"'`*_#").split()).rstrip(".")
    if not line:
        raise ValueError(f"empty conversation title from model: {raw!r}")
    return _clip(line, TITLE_MAX_CHARS)


def on_message(cfg: Config, conversation_id: str) -> None:
    """Counts a message of a conversation the model names and, when one is due, writes its title in the background."""
    count = db.count_titled_message(conversation_id)
    if count is None or not due(count):
        return
    task = asyncio.create_task(_retitle(cfg, conversation_id, first=count == 1))
    _TASKS.add(task)
    if count == 1:
        AWAITING_TITLE.add(conversation_id)
        task.add_done_callback(lambda _: AWAITING_TITLE.remove(conversation_id))
    task.add_done_callback(_finished)


def _finished(task: asyncio.Task) -> None:
    _TASKS.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("Writing a conversation title failed", exc_info=task.exception())


async def _retitle(cfg: Config, conversation_id: str, *, first: bool) -> None:
    titles = cfg.titles
    current = db.get_conversation(conversation_id)["title"]
    messages = "\n".join(f"- {_clip(t, MESSAGE_CHARS)}" for t in db.recent_user_texts(conversation_id, MESSAGES) if t.strip())
    # A first message that is only an attachment has nothing to name yet.
    if not messages:
        return
    if not first and titles.keep_probability is not None:
        try:
            probabilities = await decision.ask(
                cfg, "title-route", {"KEEP": "title-keep", "RENAME": "title-rename"}, title=current, messages=messages
            )
        except decision.Unavailable as e:
            log.warning("%s; skipping keep check for conversation %s title", e, conversation_id)
        else:
            if probabilities["KEEP"] >= titles.keep_probability:
                return
    prompt = scrub_secrets(
        load_prompt("conversation-title", title="(none yet)" if first else current, messages=messages),
        cfg.secret_values(),
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            f"{cfg.llm.base_url}/v1/messages",
            headers={"x-api-key": cfg.llm.api_key, "anthropic-version": "2023-06-01"},
            json={
                "model": cfg.models[titles.role].model,
                "max_tokens": 128,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
    r.raise_for_status()
    title = _clean("".join(b["text"] for b in r.json()["content"] if b["type"] == "text"))
    if title != current:
        db.set_conversation_title(conversation_id, title)
        log.info("Conversation %s is now titled %r", conversation_id, title)
