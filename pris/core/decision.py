import asyncio
import fcntl
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import httpx

from pris.core import db, users
from pris.core.config import (
    DATA_DIR,
    Config,
    DecisionConfig,
    accepted_efforts,
    load_config,
    load_prompt,
    model_efforts,
    scrub_secrets,
    store_decision_tokens,
)

log = logging.getLogger("pris.decision")

# An access token is replaced once it has less than this left.
REFRESH_MARGIN = timedelta(minutes=5)
# What the model sees of a conversation: its newest texts, each cut to one line.
HISTORY_ENTRIES = 8
HISTORY_ENTRY_CHARS = 300
MESSAGE_CHARS = 1500

_refresh_lock = asyncio.Lock()
# The per-turn tool server (mcp__pris__classify) calls the model from its own process: this file lock keeps two
# processes from spending the same refresh token.
REFRESH_LOCK_PATH = DATA_DIR / "decision-refresh.lock"
_alert_lock = asyncio.Lock()
# The access token the last signed-out alert was sent for: one alert per login, not one per failing message.
_alerted_token: str | None = None
# The access token the last outage alert was sent for: cleared on a successful call or a new sign-in.
_outage_alerted_token: str | None = None


class Unavailable(RuntimeError):
    """The decision model gave no answer: callers fall back to the rule they follow without it."""


class SignedOut(Unavailable):
    """The decision login is no longer valid: an admin has to sign in again."""


class RateLimited(Unavailable):
    """The decision model refused the request with HTTP 429 (quota or rate limit)."""


def _admin_models_where(cfg: Config) -> str:
    # web.url is optional by design: without a public URL the alert names the page instead of linking it.
    return "the admin panel, Models" if cfg.web is None or cfg.web.url is None else cfg.web.url.rstrip("/") + "/admin#models"


async def _notify_admins(cfg: Config, kind: str, text: str) -> bool:
    """Sends `text` to every admin on Telegram. Returns True once it reached at least one admin."""
    token = cfg.telegram.bot_token
    # Sent once it reached any admin: one that cannot be reached must not repeat it to the others.
    delivered = False
    async with httpx.AsyncClient(timeout=30.0) as client:
        for chat_id in users.admin_telegram_ids():
            try:
                r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat_id, "text": text})
            except httpx.RequestError as e:
                # httpx attaches the request (whose URL contains the bot token) to RequestError; strip it.
                log.error("Failed to send decision %s alert to admin %s (%s): %s", kind, chat_id, type(e).__name__, str(e).replace(token, "<redacted>"))
                continue
            if r.is_success:
                delivered = True
            else:
                # Never raise httpx's HTTPStatusError: its message includes the request URL containing the bot token.
                log.error("Failed to send decision %s alert (HTTP %s for admin %s): %s", kind, r.status_code, chat_id, r.text[:500])
    return delivered


async def _signed_out(dec: DecisionConfig, reason: str) -> SignedOut:
    """Tells every admin on Telegram, once per login, that the decision model needs a new sign-in, with the
    link to the admin panel. Returns the error for the caller to raise."""
    global _alerted_token
    async with _alert_lock:
        cfg = load_config()
        # A login or refresh during the refused request may have replaced its token: only the stored one is
        # signed out. decision is optional by design and may have been switched off meanwhile.
        current = cfg.decision is not None and cfg.decision.access_token == dec.access_token
        # Telegram is optional by design: without it the error is the only report.
        if current and cfg.telegram is not None and _alerted_token != dec.access_token:
            text = f"Decision model signed out ({reason}). Every message and voice request fails until you sign in again: {_admin_models_where(cfg)}"
            if await _notify_admins(cfg, "sign-out", text):
                _alerted_token = dec.access_token
    return SignedOut(f"decision model signed out: {reason}; sign in again in the admin panel")


def _error_detail(r: httpx.Response) -> str:
    """A short human-readable reason from a refused decision response."""
    try:
        body = r.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body["error"] if "error" in body else None
        if isinstance(err, dict) and "message" in err and isinstance(err["message"], str) and err["message"].strip():
            return err["message"].strip()
        if isinstance(err, str) and err.strip():
            return err.strip()
        if "message" in body and isinstance(body["message"], str) and body["message"].strip():
            return body["message"].strip()
    text = r.text.strip()
    return text[:300] if text else f"HTTP {r.status_code}"


async def _outage(dec: DecisionConfig, error: Unavailable) -> Unavailable:
    """Tells every admin on Telegram, once per token until a call succeeds or a new sign-in happens, that
    the decision model gives no answers. Returns `error` for the caller to raise."""
    global _outage_alerted_token
    async with _alert_lock:
        cfg = load_config()
        current = cfg.decision is not None and cfg.decision.access_token == dec.access_token
        if current and cfg.telegram is not None and _outage_alerted_token != dec.access_token:
            text = (
                f"Decision model unavailable ({error}). "
                f"Channels follow their fixed rules until it recovers or you sign in again: {_admin_models_where(cfg)}"
            )
            if await _notify_admins(cfg, "outage", text):
                _outage_alerted_token = dec.access_token
    return error


async def _current() -> DecisionConfig:
    """The decision section with an access token that is not about to expire. A token that is gets replaced
    through the OAuth refresh grant, and the new pair is stored in config.json: the endpoint rotates the
    refresh token, so the old one is spent."""
    async with _refresh_lock:
        dec = _decision()
        if not _needs_refresh(dec):
            return dec
        with REFRESH_LOCK_PATH.open("a") as lock:
            await asyncio.to_thread(fcntl.flock, lock, fcntl.LOCK_EX)
            # Read under the lock: a caller that waited here, in this process or another, finds the pair the
            # one before it stored.
            dec = _decision()
            if not _needs_refresh(dec):
                return dec
            return await _refresh(dec)


def _decision() -> DecisionConfig:
    dec = load_config().decision
    if dec is None:
        raise RuntimeError("decision is not configured")
    return dec


def _needs_refresh(dec: DecisionConfig) -> bool:
    return dec.refresh is not None and dec.refresh.expires_at - datetime.now(timezone.utc) <= REFRESH_MARGIN


async def _refresh(dec: DecisionConfig) -> DecisionConfig:
    """Replaces the access token through the OAuth refresh grant and stores the new pair."""
    refresh = dec.refresh
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            refresh.url,
            json={
                "grant_type": "refresh_token",
                "refresh_token": refresh.refresh_token,
                "client_id": refresh.client_id,
            },
        )
    # OAuth answers a refresh token it no longer accepts with invalid_grant: the login is over.
    if r.status_code == 400 and r.json()["error"] == "invalid_grant":
        raise await _signed_out(dec, "refresh token refused")
    r.raise_for_status()
    token = r.json()
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=token["expires_in"])
    log.info("Decision access token refreshed, expires %s", expires_at.isoformat(timespec="seconds"))
    return store_decision_tokens(token["access_token"], token["refresh_token"], expires_at).decision


async def choose(state: str, criteria: dict[str, str]) -> dict[str, float]:
    """Asks the decision model which option fits `state`. `criteria` maps each option to what it means.
    Returns the probability of every option."""
    global _outage_alerted_token
    dec = await _current()
    try:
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
    except httpx.RequestError as e:
        raise await _outage(dec, Unavailable(f"decision model unreachable: {type(e).__name__}")) from e
    if r.status_code == 401:
        raise await _signed_out(dec, "access token refused")
    if r.status_code == 429:
        raise await _outage(dec, RateLimited(f"decision model rate-limited: {_error_detail(r)}"))
    if not r.is_success:
        raise await _outage(dec, Unavailable(f"decision model refused (HTTP {r.status_code}): {_error_detail(r)}"))
    if _outage_alerted_token is not None:
        async with _alert_lock:
            _outage_alerted_token = None
    return r.json()["answers"]["choice"]["probabilities"]


async def start_login(dec: DecisionConfig) -> dict:
    """Starts an OAuth device login at refresh.device_url. Returns the device code to poll with, the URL the
    admin opens to approve it, the code shown there, how many seconds it stays valid, and the poll interval."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(dec.refresh.device_url, json={"client_id": dec.refresh.client_id, "supports_org_scope": True})
    r.raise_for_status()
    device = r.json()
    return {
        "device_code": device["device_code"],
        # The server may answer with a path: it is resolved against the device URL.
        "url": urljoin(dec.refresh.device_url, device["verification_uri_complete"]),
        "user_code": device["user_code"],
        "expires_in": device["expires_in"],
        "interval": device["interval"],
    }


async def poll_login(dec: DecisionConfig, device_code: str) -> str:
    """Asks once whether the device login was approved. Returns 'approved' once it was (storing the new token
    pair and resetting the sign-out alert), 'pending' while waiting, or 'slow_down' when the server asks for a
    longer poll interval. RuntimeError when it was refused or expired."""
    global _alerted_token, _outage_alerted_token
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            dec.refresh.url,
            json={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code,
                "client_id": dec.refresh.client_id,
            },
        )
    body = r.json()
    if "access_token" in body:
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=body["expires_in"])
        async with _refresh_lock:
            with REFRESH_LOCK_PATH.open("a") as lock:
                await asyncio.to_thread(fcntl.flock, lock, fcntl.LOCK_EX)
                store_decision_tokens(body["access_token"], body["refresh_token"], expires_at)
            async with _alert_lock:
                _alerted_token = None
                _outage_alerted_token = None
        log.info("Decision login approved, expires %s", expires_at.isoformat(timespec="seconds"))
        return "approved"
    if body["error"] == "authorization_pending":
        return "pending"
    if body["error"] == "slow_down":
        return "slow_down"
    raise RuntimeError(f"decision login failed: {body['error']}")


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


async def pick_effort(
    cfg: Config, conversation_id: str | None, message: str, model: str, efforts: tuple[str, ...]
) -> str | None:
    """The effort, of `efforts` that `model` accepts, that the model finds most fitting for answering `message`.
    One such effort is returned without asking; None when `model` accepts none of them, and the turn keeps its
    channel's effort."""
    options = [e for e in efforts if e in accepted_efforts(await model_efforts(cfg), model)]
    if len(options) < 2:
        log.info("Effort for conversation %s on %s: %s without asking", conversation_id, model, options)
        return options[0] if options else None
    try:
        probabilities = await ask(
            cfg,
            "effort-route",
            {effort: f"effort-{effort}" for effort in options},
            history=_history(conversation_id),
            message=_line(message, MESSAGE_CHARS),
        )
    except Unavailable as e:
        log.warning("%s; keeping channel effort for conversation %s on %s", e, conversation_id, model)
        return None
    effort = max(probabilities, key=probabilities.__getitem__)
    log.info("Effort for conversation %s on %s: %s %s", conversation_id, model, effort, probabilities)
    return effort


async def turn_effort(
    cfg: Config, channel: str, conversation_id: str | None, message: str, *, model: str | None, effort: str | None
) -> str | None:
    """The effort for a message that starts a turn on `channel` (None: the channel's), picked on turn 1 among
    the channel's efforts that the model it runs on accepts and frozen for later turns of the conversation so the
    prompt cache stays warm. A chat's /effort override wins."""
    ch = cfg.channels[channel]
    if ch.efforts is None or effort is not None:
        return effort
    if conversation_id is not None:
        frozen = db.conversation_effort(conversation_id)
        if frozen is not None:
            return frozen
    if model is None:
        model = cfg.models[ch.main.role].model
    return await pick_effort(cfg, conversation_id, message, model, ch.efforts)


async def topic_close_probability(cfg: Config, topic: dict, now: float) -> float:
    """How likely the live bot-DM topic `topic` (a db.live_dm_topics row) is finished and can be closed, given
    the date `now`: the CLOSE probability."""
    tz = cfg.timezone
    probabilities = await ask(
        cfg,
        "topic-close-route",
        {"CLOSE": "topic-close-yes", "KEEP": "topic-close-no"},
        today=datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d %A"),
        title=_line(topic["name"], HISTORY_ENTRY_CHARS),
        created=datetime.fromtimestamp(topic["created_at"], tz).strftime("%Y-%m-%d"),
        last_activity=datetime.fromtimestamp(topic["last_activity_at"], tz).strftime("%Y-%m-%d"),
        idle_days=str(int((now - topic["last_activity_at"]) // 86400)),
        history=_history(topic["conversation_id"]),
    )
    log.info("Topic close check of conversation %s: CLOSE %.2f", topic["conversation_id"], probabilities["CLOSE"])
    return probabilities["CLOSE"]
