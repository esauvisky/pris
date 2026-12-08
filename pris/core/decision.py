import asyncio
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import httpx

from pris.core import db, users
from pris.core.config import Config, DecisionConfig, load_config, load_prompt, scrub_secrets, store_decision_tokens

log = logging.getLogger("pris.decision")

# An access token is replaced once it has less than this left.
REFRESH_MARGIN = timedelta(minutes=5)
# What the model sees of a conversation: its newest texts, each cut to one line.
HISTORY_ENTRIES = 8
HISTORY_ENTRY_CHARS = 300
MESSAGE_CHARS = 1500
# Multi-session Telegram routing: up to this many other sessions from the last 24h, sharing a 20-message budget.
OTHER_SESSIONS_LIMIT = 5
OTHER_SESSIONS_MESSAGES = 20
OTHER_SESSIONS_WINDOW_SECONDS = 24 * 3600

_refresh_lock = asyncio.Lock()
_alert_lock = asyncio.Lock()
# The access token the last signed-out alert was sent for: one alert per login, not one per failing message.
_alerted_token: str | None = None


class SignedOut(RuntimeError):
    """The decision login is no longer valid: an admin has to sign in again."""


async def _signed_out(dec: DecisionConfig, reason: str) -> SignedOut:
    """Tells every admin on Telegram, once per login, that the decision model needs a new sign-in, with the
    link to the admin panel. Returns the error for the caller to raise."""
    global _alerted_token
    async with _alert_lock:
        cfg = load_config()
        # Telegram is optional by design: without it the error is the only report.
        if cfg.telegram is not None and _alerted_token != dec.access_token:
            # web.url is optional by design: without a public URL the alert names the page instead of linking it.
            where = "the admin panel, Config" if cfg.web is None or cfg.web.url is None else cfg.web.url.rstrip("/") + "/admin#config"
            text = f"Decision model signed out ({reason}). Every message and voice request fails until you sign in again: {where}"
            token = cfg.telegram.bot_token
            delivered = True
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    for chat_id in users.admin_telegram_ids():
                        r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat_id, "text": text})
                        if not r.is_success:
                            # Never raise httpx's HTTPStatusError: its message includes the request URL containing the bot token.
                            log.error("Failed to send decision sign-out alert (HTTP %s for admin %s): %s", r.status_code, chat_id, r.text[:500])
                            delivered = False
            except httpx.RequestError as e:
                # httpx attaches the request (whose URL contains the bot token) to RequestError; strip it.
                log.error("Failed to send decision sign-out alert (%s): %s", type(e).__name__, str(e).replace(token, "<redacted>"))
                delivered = False
            if delivered:
                _alerted_token = dec.access_token
    return SignedOut(f"decision model signed out: {reason}; sign in again in the admin panel")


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
    if r.status_code == 401:
        raise await _signed_out(dec, "access token refused")
    r.raise_for_status()
    return r.json()["answers"]["choice"]["probabilities"]


async def start_login(dec: DecisionConfig) -> dict:
    """Starts an OAuth device login at refresh.device_url. Returns the device code to poll with, the URL the
    admin opens to approve it, the code shown there, how many seconds it stays valid, and the poll interval."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(dec.refresh.device_url, json={"client_id": dec.refresh.client_id})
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
    global _alerted_token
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
            store_decision_tokens(body["access_token"], body["refresh_token"], expires_at)
            async with _alert_lock:
                _alerted_token = None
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


async def route_session(
    cfg: Config,
    active: tuple[int, str],
    others: list[tuple[int, str]],
    message: str,
    threshold: float,
) -> str | None:
    """Picks which session of the chat `message` belongs to in one decision-model call, or None to start a
    new session. `active` is (session_number, conversation_id) of the chat's active session; `others` are
    recent other sessions in the same chat. Up to OTHER_SESSIONS_MESSAGES newest messages are drawn
    round-robin across `others` so every recent session stays represented."""
    active_seq, active_cid = active
    candidates: list[tuple[int, str, list[tuple[str, str]], bool]] = []
    active_msgs = db.recent_messages(active_cid, HISTORY_ENTRIES)
    if active_msgs:
        candidates.append((active_seq, active_cid, active_msgs, True))

    pools: list[tuple[int, str, list[tuple[str, str]]]] = []
    for seq, cid in others[:OTHER_SESSIONS_LIMIT]:
        msgs = db.recent_messages(cid, OTHER_SESSIONS_MESSAGES)
        if msgs:
            pools.append((seq, cid, list(reversed(msgs))))

    picked_other: dict[int, list[tuple[str, str]]] = {seq: [] for seq, _, _ in pools}
    remaining = OTHER_SESSIONS_MESSAGES
    depth = 0
    while remaining > 0 and pools:
        progressed = False
        for seq, _, rev_msgs in pools:
            if depth < len(rev_msgs):
                picked_other[seq].append(rev_msgs[depth])
                remaining -= 1
                progressed = True
                if remaining == 0:
                    break
        if not progressed:
            break
        depth += 1

    for seq, cid, _ in pools:
        msgs = list(reversed(picked_other[seq]))
        if msgs:
            candidates.append((seq, cid, msgs, False))

    if not candidates:
        return active_cid

    blocks: list[str] = []
    criteria: dict[str, str] = {}
    by_key: dict[str, str] = {}
    for seq, cid, msgs, is_active in candidates:
        header = f"Session {seq} (active):" if is_active else f"Session {seq}:"
        lines = "\n".join(f"{role}: {_line(text, HISTORY_ENTRY_CHARS)}" for role, text in msgs)
        blocks.append(f"{header}\n{lines}")
        key = f"S{seq}"
        by_key[key] = cid
        criteria[key] = load_prompt("session-pick-existing", session=str(seq))
    criteria["NEW"] = load_prompt("session-pick-new")

    state = scrub_secrets(
        load_prompt("session-pick", sessions="\n\n".join(blocks), message=_line(message, MESSAGE_CHARS)),
        cfg.secret_values(),
    )
    probabilities = await choose(state, criteria)
    log.info("Session pick (active S%s): %s, splits at %.2f", active_seq, probabilities, threshold)
    if probabilities["NEW"] >= threshold:
        return None
    best_key = max(by_key, key=probabilities.__getitem__)
    return by_key[best_key]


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
