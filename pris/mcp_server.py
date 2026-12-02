import json
import os
import time
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer

from pris import db
from pris.config import load_config
from pris.voice import synthesize_elevenlabs

mcp = MCPServer("pris")


def _ha_headers(cfg) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.ha_token}", "Content-Type": "application/json"}


@mcp.tool()
async def ha_list_entities(domain: str = "", search: str = "") -> str:
    """List Home Assistant entities, optionally filtered by domain (e.g. light, switch, climate) or substring search."""
    cfg = load_config()
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{cfg.ha_url}/api/states", headers=_ha_headers(cfg))
    r.raise_for_status()
    items = r.json()
    dom = domain.strip().lower()
    q = search.strip().lower()
    out = []
    for st in items:
        eid = st["entity_id"]
        if dom and not eid.startswith(f"{dom}."):
            continue
        name = st.get("attributes", {}).get("friendly_name", "")
        if q and q not in eid.lower() and q not in str(name).lower():
            continue
        out.append({"entity_id": eid, "state": st["state"], "friendly_name": name})
    return json.dumps(out, ensure_ascii=False)


@mcp.tool()
async def ha_get_state(entity_id: str) -> str:
    """Get full state and attributes for a Home Assistant entity_id."""
    cfg = load_config()
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{cfg.ha_url}/api/states/{entity_id}", headers=_ha_headers(cfg))
    r.raise_for_status()
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool()
async def ha_call_service(domain: str, service: str, data: dict | None = None) -> str:
    """Call a Home Assistant service (e.g. domain=light, service=turn_on, data={entity_id: ...})."""
    cfg = load_config()
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            f"{cfg.ha_url}/api/services/{domain}/{service}",
            headers=_ha_headers(cfg),
            json=data or {},
        )
    r.raise_for_status()
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool()
async def ha_list_services(domain: str = "") -> str:
    """List available Home Assistant services, optionally filtered by domain."""
    cfg = load_config()
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{cfg.ha_url}/api/services", headers=_ha_headers(cfg))
    r.raise_for_status()
    services = r.json()
    if domain:
        d = domain.strip().lower()
        services = [s for s in services if s.get("domain") == d]
    return json.dumps(services, ensure_ascii=False)


@mcp.tool()
def session_search(query: str, limit: int = 15) -> str:
    """Full-text search across past Pris conversations (FTS5 syntax supported)."""
    rows = db.search_sessions(query, limit=limit)
    return json.dumps(rows, ensure_ascii=False)


@mcp.tool()
def cron_list() -> str:
    """List all scheduled recurring and one-shot cron jobs."""
    return json.dumps(db.list_cron_jobs(), ensure_ascii=False)


@mcp.tool()
def cron_add(
    name: str,
    kind: str,
    prompt: str,
    schedule_expr: str | None = None,
    run_at: str | None = None,
    deliver_chat_id: str | None = None,
) -> str:
    """Add a cron job. kind: cron (5-field expr in schedule_expr) | interval (minutes in schedule_expr) | once (ISO timestamp in run_at)."""
    cfg = load_config()
    job = db.add_cron_job(
        name=name,
        kind=kind,
        prompt=prompt,
        deliver_chat_id=deliver_chat_id or cfg.telegram_home_channel,
        schedule_expr=schedule_expr,
        run_at=run_at,
    )
    return json.dumps(job, ensure_ascii=False)


@mcp.tool()
def cron_update(
    job_id: str,
    name: str | None = None,
    enabled: bool | None = None,
    kind: str | None = None,
    schedule_expr: str | None = None,
    run_at: str | None = None,
    prompt: str | None = None,
    deliver_chat_id: str | None = None,
) -> str:
    """Update an existing cron job by id."""
    job = db.update_cron_job(
        job_id,
        name=name,
        enabled=enabled,
        kind=kind,
        schedule_expr=schedule_expr,
        run_at=run_at,
        prompt=prompt,
        deliver_chat_id=deliver_chat_id,
    )
    if job is None:
        raise ValueError(f"cron job not found: {job_id}")
    return json.dumps(job, ensure_ascii=False)


@mcp.tool()
def cron_delete(job_id: str) -> str:
    """Delete a cron job by id."""
    ok = db.delete_cron_job(job_id)
    if not ok:
        raise ValueError(f"cron job not found: {job_id}")
    return json.dumps({"deleted": job_id})


@mcp.tool()
async def send_telegram(target: str, text: str = "", file_path: str | None = None) -> str:
    """Send a Telegram message or file to a numeric chat_id or allowed user name (emi, Jazz, Quimera Ambulante)."""
    cfg = load_config()
    chat_id = target
    for uid, uname in cfg.telegram_allowed_users.items():
        if uname.lower() == target.strip().lower():
            chat_id = uid
            break
    base = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"
    async with httpx.AsyncClient(timeout=60.0) as client:
        if file_path:
            p = Path(file_path)
            with p.open("rb") as f:
                r = await client.post(
                    f"{base}/sendDocument",
                    data={"chat_id": chat_id, "caption": text[:1024]},
                    files={"document": (p.name, f)},
                )
        else:
            r = await client.post(f"{base}/sendMessage", json={"chat_id": chat_id, "text": text})
    r.raise_for_status()
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool()
async def speak_tts(text: str, filename: str = "", voice_id: str | None = None) -> str:
    """Generate ElevenLabs speech MP3 in PRIS_OUT_DIR (automatically sent as audio on Telegram / downloadable in Web UI)."""
    cfg = load_config()
    out_dir = Path(os.environ.get("PRIS_OUT_DIR", "/tmp"))
    out_dir.mkdir(parents=True, exist_ok=True)
    name = filename or f"tts-{int(time.time())}.mp3"
    if not name.endswith(".mp3"):
        name += ".mp3"
    out_path = out_dir / name
    await synthesize_elevenlabs(cfg, text, out_path, voice_id=voice_id)
    return json.dumps({"path": str(out_path), "filename": name})


if __name__ == "__main__":
    mcp.run()
