import json
import logging
import os
import sqlite3
import time
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris import db
from pris.config import load_config, load_prompt
from pris.voice import synthesize_elevenlabs

# Tool descriptions are prompts: brain/prompts/tool-<name>.md, read when this process starts (once per CLI session).
mcp = MCPServer("pris")
# MCPServer sets root logging to INFO, which makes httpx log every request URL on stderr; Telegram's carries the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)


def _ha_headers(cfg) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.ha_token}", "Content-Type": "application/json"}


def _raise_for_status(r: httpx.Response) -> None:
    # The model only sees the text of a ToolError. Not httpx's own message: it carries the URL, and Telegram's has the bot token.
    if not r.is_success:
        raise ToolError(f"HTTP {r.status_code}: {r.text[:500]}")


@mcp.tool(description=load_prompt("tool-ha_list_entities"))
async def ha_list_entities(domain: str = "", search: str = "") -> str:
    cfg = load_config()
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{cfg.ha_url}/api/states", headers=_ha_headers(cfg))
    _raise_for_status(r)
    items = r.json()
    dom = domain.strip().lower()
    q = search.strip().lower()
    out = []
    for st in items:
        eid = st["entity_id"]
        if dom and not eid.startswith(f"{dom}."):
            continue
        # friendly_name is optional in Home Assistant: an entity without one has no such attribute.
        name = st["attributes"].get("friendly_name", "")
        if q and q not in eid.lower() and q not in str(name).lower():
            continue
        out.append({"entity_id": eid, "state": st["state"], "friendly_name": name})
    return json.dumps(out, ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-ha_get_state"))
async def ha_get_state(entity_id: str) -> str:
    cfg = load_config()
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{cfg.ha_url}/api/states/{entity_id}", headers=_ha_headers(cfg))
    _raise_for_status(r)
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-ha_call_service"))
async def ha_call_service(domain: str, service: str, data: dict | None = None) -> str:
    cfg = load_config()
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            f"{cfg.ha_url}/api/services/{domain}/{service}",
            headers=_ha_headers(cfg),
            # data is optional by design: a service called without service data gets an empty object.
            json={} if data is None else data,
        )
    _raise_for_status(r)
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-ha_list_services"))
async def ha_list_services(domain: str = "") -> str:
    cfg = load_config()
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{cfg.ha_url}/api/services", headers=_ha_headers(cfg))
    _raise_for_status(r)
    services = r.json()
    d = domain.strip().lower()
    if d:
        services = [s for s in services if s["domain"] == d]
    return json.dumps(services, ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-session_search"))
def session_search(query: str, limit: int = 15) -> str:
    try:
        rows = db.search_sessions(query, limit=limit)
    except sqlite3.OperationalError as e:
        raise ToolError(f"invalid search query: {e}") from e
    return json.dumps(rows, ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-cron_list"))
def cron_list() -> str:
    return json.dumps(db.list_cron_jobs(), ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-cron_add"))
def cron_add(
    name: str,
    kind: str,
    prompt: str,
    schedule_expr: str | None = None,
    run_at: str | None = None,
    deliver_chat_id: str | None = None,
    model: str | None = None,
) -> str:
    cfg = load_config()
    try:
        # deliver_chat_id omitted (documented in the tool description) = the home channel.
        target = cfg.telegram_home_channel
        if deliver_chat_id is not None:
            chat_id, topic_id = cfg.resolve_telegram_target(deliver_chat_id)
            target = str(chat_id) if topic_id is None else f"{chat_id}:{topic_id}"
        job = db.add_cron_job(
            name=name,
            kind=kind,
            prompt=prompt,
            deliver_chat_id=target,
            schedule_expr=schedule_expr,
            run_at=run_at,
            model=model,
        )
    except ValueError as e:
        raise ToolError(f"invalid cron job: {e}") from e
    return json.dumps(job, ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-cron_update"))
def cron_update(
    job_id: str,
    name: str | None = None,
    enabled: bool | None = None,
    kind: str | None = None,
    schedule_expr: str | None = None,
    run_at: str | None = None,
    prompt: str | None = None,
    deliver_chat_id: str | None = None,
    model: str | None = None,
) -> str:
    try:
        # An omitted field (None) leaves the stored value unchanged.
        target = None
        if deliver_chat_id is not None:
            chat_id, topic_id = load_config().resolve_telegram_target(deliver_chat_id)
            target = str(chat_id) if topic_id is None else f"{chat_id}:{topic_id}"
        job = db.update_cron_job(
            job_id,
            name=name,
            enabled=enabled,
            kind=kind,
            schedule_expr=schedule_expr,
            run_at=run_at,
            prompt=prompt,
            deliver_chat_id=target,
            model=model,
        )
    except ValueError as e:
        raise ToolError(f"invalid cron job: {e}") from e
    if job is None:
        raise ToolError(f"cron job not found: {job_id}")
    return json.dumps(job, ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-cron_delete"))
def cron_delete(job_id: str) -> str:
    ok = db.delete_cron_job(job_id)
    if not ok:
        raise ToolError(f"cron job not found: {job_id}")
    return json.dumps({"deleted": job_id})


@mcp.tool(description=load_prompt("tool-send_telegram", names=", ".join(load_config().telegram_allowed_users.values())))
async def send_telegram(target: str, text: str = "", file_path: str | None = None) -> str:
    cfg = load_config()
    try:
        chat_id, topic_id = cfg.resolve_telegram_target(target)
    except ValueError as e:
        raise ToolError(f"invalid target: {e}") from e
    payload: dict[str, int | str] = {"chat_id": chat_id}
    if topic_id is not None:
        payload["message_thread_id"] = topic_id
    base = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            if file_path is None:
                r = await client.post(f"{base}/sendMessage", json=payload | {"text": text})
            else:
                p = Path(file_path)
                try:
                    f = p.open("rb")
                except OSError as e:
                    # A wrong path is the model's to correct, so it has to read the reason.
                    raise ToolError(f"cannot read file_path: {e}") from e
                with f:
                    # The caption is sent whole: over 1024 characters Telegram answers 400, which is a tool error.
                    r = await client.post(f"{base}/sendDocument", data=payload | {"caption": text}, files={"document": (p.name, f)})
    except httpx.RequestError as e:
        # httpx attaches the request (whose URL contains the bot token) to RequestError; strip it before MCP logs the failure.
        raise ToolError(f"Telegram request failed ({type(e).__name__}): {str(e).replace(cfg.telegram_bot_token, '<redacted>')}") from None
    _raise_for_status(r)
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool(description=load_prompt("tool-speak_tts"))
async def speak_tts(text: str, filename: str = "", voice_id: str | None = None) -> str:
    cfg = load_config()
    # filename is optional by design: without one the file gets a timestamped name.
    name = filename if filename else f"tts-{int(time.time())}.mp3"
    if not name.endswith(".mp3"):
        name += ".mp3"
    out_path = Path(os.environ["PRIS_OUT_DIR"]) / name
    try:
        await synthesize_elevenlabs(cfg, text, out_path, voice_id=voice_id)
    except httpx.HTTPStatusError as e:
        raise ToolError(f"ElevenLabs HTTP {e.response.status_code}: {e.response.text[:500]}") from e
    return json.dumps({"path": str(out_path), "filename": name})


if __name__ == "__main__":
    mcp.run()
