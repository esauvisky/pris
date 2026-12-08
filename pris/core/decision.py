import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx

from pris.core import db
from pris.core.config import Config, DecisionConfig, load_config, load_prompt, scrub_secrets, store_decision_tokens

log = logging.getLogger("pris.decision")

# An access token is replaced once it has less than this left.
REFRESH_MARGIN = timedelta(minutes=5)
# What the model sees of a conversation: its newest texts, each cut to one line.
HISTORY_ENTRIES = 8
HISTORY_ENTRY_CHARS = 300
MESSAGE_CHARS = 1500

_refresh_lock = asyncio.Lock()


async def _current() -> DecisionConfig:
    """The decision section with an access token that is not about to expire. A token that is gets replaced
    through the OAuth refresh grant, and the new pair is stored in config.json: the endpoint rotates the
    refresh token, so the old one is spent."""
    async with _refresh_lock:
        # Read under the lock: a caller that waited here finds the pair the one before it stored.
        dec = load_config().decision
        if dec is None:
            raise RuntimeError("decision is not configured")
        refresh = dec.refresh
        if refresh is None or refresh.expires_at - datetime.now(timezone.utc) > REFRESH_MARGIN:
            return dec
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                refresh.url,
                json={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh.refresh_token,
                    "client_id": refresh.client_id,
                },
            )
        r.raise_for_status()
        token = r.json()
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=token["expires_in"])
        log.info("Decision access token refreshed, expires %s", expires_at.isoformat(timespec="seconds"))
        return store_decision_tokens(token["access_token"], token["refresh_token"], expires_at).decision


async def choose(state: str, criteria: dict[str, str]) -> dict[str, float]:
    """Asks the decision model which option fits `state`. `criteria` maps each option to what it means.
    Returns the probability of every option."""
    dec = await _current()
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.post(
            dec.url,
            headers={"Authorization": f"Bearer {dec.access_token}"},
            json={
                "model": dec.model,
                "state": state,
                "questions": {"choice": {"type": "choice", "criteria": criteria}},
            },
        )
    r.raise_for_status()
    return r.json()["answers"]["choice"]["probabilities"]


def _line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _history(conversation_id: str | None) -> str:
    """The conversation's newest texts as "role: text" lines; "" for a conversation that has none yet."""
    if conversation_id is None:
        return ""
    return "\n".join(
        f"{role}: {_line(text, HISTORY_ENTRY_CHARS)}" for role, text in db.recent_messages(conversation_id, HISTORY_ENTRIES)
    )


async def ask(cfg: Config, prompt: str, criteria: dict[str, str], **values: str) -> dict[str, float]:
    """choose() on the prompt `prompt` filled with `values`, secrets scrubbed, criteria loaded as prompts too."""
    state = scrub_secrets(load_prompt(prompt, **values), cfg.secret_values())
    return await choose(state, {option: load_prompt(name) for option, name in criteria.items()})


async def starts_new_session(cfg: Config, conversation_id: str, message: str, threshold: float) -> bool:
    """Whether `message` is a topic of its own rather than a part of the conversation: NEW at `threshold` or above."""
    probabilities = await ask(
        cfg,
        "session-route",
        {"NEW": "session-route-new", "CONTINUE": "session-route-continue"},
        history=_history(conversation_id),
        message=_line(message, MESSAGE_CHARS),
    )
    log.info("Session route of conversation %s: NEW %.2f, splits at %.2f", conversation_id, probabilities["NEW"], threshold)
    return probabilities["NEW"] >= threshold


async def pick_effort(cfg: Config, conversation_id: str | None, message: str) -> str:
    """The effort, of cfg.decision.efforts, that the model finds most fitting for answering `message`."""
    probabilities = await ask(
        cfg,
        "effort-route",
        {effort: f"effort-{effort}" for effort in cfg.decision.efforts},
        history=_history(conversation_id),
        message=_line(message, MESSAGE_CHARS),
    )
    effort = max(probabilities, key=probabilities.__getitem__)
    log.info("Effort for conversation %s: %s %s", conversation_id, effort, probabilities)
    return effort
