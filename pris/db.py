import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

from pris.config import DB_PATH

TZ = ZoneInfo("America/Sao_Paulo")

DELIVER_TARGET = re.compile(r"-?\d+(:\d+)?")

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS conversations (
    id               TEXT PRIMARY KEY,
    source           TEXT NOT NULL,
    user_id          TEXT NOT NULL,
    chat_id          TEXT,
    thread_id        TEXT,
    title            TEXT NOT NULL,
    model            TEXT NOT NULL,
    created_at       REAL NOT NULL,
    last_activity_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS conversations_user ON conversations (user_id, last_activity_at DESC);
CREATE INDEX IF NOT EXISTS conversations_source ON conversations (source, last_activity_at DESC);

CREATE TABLE IF NOT EXISTS events (
    conversation_id TEXT NOT NULL REFERENCES conversations (id),
    seq             INTEGER NOT NULL,
    event           TEXT NOT NULL,
    PRIMARY KEY (conversation_id, seq)
);

CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    conversation_id UNINDEXED,
    role,
    text,
    ts UNINDEXED
);

CREATE TABLE IF NOT EXISTS audit (
    ts              REAL NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations (id),
    user_id         TEXT NOT NULL,
    agent_id        TEXT,
    tool_name       TEXT NOT NULL,
    tool_input      TEXT NOT NULL,
    tool_response   TEXT,
    error           TEXT,
    duration_ms     INTEGER
);
CREATE INDEX IF NOT EXISTS audit_conversation ON audit (conversation_id, ts);

CREATE TABLE IF NOT EXISTS chat_state (
    chat_key               TEXT PRIMARY KEY,
    active_conversation_id TEXT,
    model                  TEXT,
    updated_at             REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cron_jobs (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1,
    kind            TEXT NOT NULL,          -- cron | interval | once
    schedule_expr   TEXT,                   -- cron expr or interval minutes (as string)
    run_at          TEXT,                   -- ISO timestamp for once
    prompt          TEXT NOT NULL,
    deliver_chat_id TEXT NOT NULL,
    next_run_at     REAL,
    last_run_at     REAL,
    last_status     TEXT
);
"""

DB_PATH.parent.mkdir(parents=True, exist_ok=True)
_conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, isolation_level=None)
_conn.row_factory = sqlite3.Row
_conn.executescript(SCHEMA)


def create_conversation(
    conversation_id: str,
    source: str,
    user_id: str,
    title: str,
    model: str,
    chat_id: str | None = None,
    thread_id: str | None = None,
) -> None:
    now = time.time()
    _conn.execute(
        "INSERT INTO conversations (id, source, user_id, chat_id, thread_id, title, model, created_at, last_activity_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, source, user_id, chat_id, thread_id, title, model, now, now),
    )


def get_conversation(conversation_id: str) -> dict | None:
    row = _conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    return None if row is None else dict(row)


def touch_conversation(conversation_id: str, model: str | None = None) -> None:
    now = time.time()
    if model is not None:
        _conn.execute(
            "UPDATE conversations SET last_activity_at = ?, model = ? WHERE id = ?",
            (now, model, conversation_id),
        )
    else:
        _conn.execute("UPDATE conversations SET last_activity_at = ? WHERE id = ?", (now, conversation_id))


def list_conversations(limit: int = 200) -> list[dict]:
    rows = _conn.execute(
        "SELECT id, source, user_id, title, model, created_at, last_activity_at "
        "FROM conversations ORDER BY last_activity_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def append_event(conversation_id: str, event: dict) -> None:
    now = time.time()
    _conn.execute(
        "INSERT INTO events (conversation_id, seq, event) "
        "SELECT ?, coalesce(max(seq), 0) + 1, ? FROM events WHERE conversation_id = ?",
        (conversation_id, json.dumps(event, ensure_ascii=False), conversation_id),
    )
    _conn.execute("UPDATE conversations SET last_activity_at = ? WHERE id = ?", (now, conversation_id))
    etype = event.get("type")
    if etype in ("user", "text") and event.get("text"):
        role = "user" if etype == "user" else "assistant"
        _conn.execute(
            "INSERT INTO events_fts (conversation_id, role, text, ts) VALUES (?, ?, ?, ?)",
            (conversation_id, role, event["text"], now),
        )


def event_count(conversation_id: str) -> int:
    return _conn.execute("SELECT count(*) FROM events WHERE conversation_id = ?", (conversation_id,)).fetchone()[0]


def conversation_events(conversation_id: str, after: int = 0) -> list[dict]:
    rows = _conn.execute(
        "SELECT event FROM events WHERE conversation_id = ? AND seq > ? ORDER BY seq",
        (conversation_id, after),
    ).fetchall()
    return [json.loads(r["event"]) for r in rows]


def search_sessions(query: str, limit: int = 15) -> list[dict]:
    # Raw text is not valid FTS5 syntax ("wi-fi" parses as column "fi"), so each word is matched as a quoted phrase.
    match = "text : (" + " ".join('"' + t.replace('"', '""') + '"' for t in query.split()) + ")"
    rows = _conn.execute(
        """
        SELECT events_fts.conversation_id, c.source, c.user_id, c.title, events_fts.role,
               snippet(events_fts, 2, '[', ']', '...', 32) AS snippet,
               events_fts.ts
        FROM events_fts
        JOIN conversations c ON c.id = events_fts.conversation_id
        WHERE events_fts MATCH ?
        ORDER BY events_fts.ts DESC
        LIMIT ?
        """,
        (match, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def audit(
    conversation_id: str,
    user_id: str,
    agent_id: str | None,
    tool_name: str,
    tool_input: dict,
    tool_response,
    error: str | None,
    duration_ms: int | None,
) -> None:
    _conn.execute(
        "INSERT INTO audit (ts, conversation_id, user_id, agent_id, tool_name, tool_input, tool_response, error, duration_ms) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            time.time(),
            conversation_id,
            user_id,
            agent_id,
            tool_name,
            json.dumps(tool_input, ensure_ascii=False),
            None if tool_response is None else json.dumps(tool_response, ensure_ascii=False, default=str),
            error,
            duration_ms,
        ),
    )


def get_chat_state(chat_key: str) -> dict | None:
    row = _conn.execute("SELECT * FROM chat_state WHERE chat_key = ?", (chat_key,)).fetchone()
    return None if row is None else dict(row)


def set_chat_state(chat_key: str, active_conversation_id: str | None = None, model: str | None = None, clear_conversation: bool = False) -> None:
    now = time.time()
    cur = get_chat_state(chat_key)
    if cur is None:
        _conn.execute(
            "INSERT INTO chat_state (chat_key, active_conversation_id, model, updated_at) VALUES (?, ?, ?, ?)",
            (chat_key, None if clear_conversation else active_conversation_id, model, now),
        )
        return
    new_conv = None if clear_conversation else (active_conversation_id if active_conversation_id is not None else cur["active_conversation_id"])
    new_model = model if model is not None else cur["model"]
    _conn.execute(
        "UPDATE chat_state SET active_conversation_id = ?, model = ?, updated_at = ? WHERE chat_key = ?",
        (new_conv, new_model, now, chat_key),
    )


def compute_next_run(kind: str, schedule_expr: str | None, run_at: str | None, now_ts: float | None = None) -> float | None:
    now_dt = datetime.fromtimestamp(now_ts or time.time(), tz=TZ)
    if kind == "cron":
        return croniter(schedule_expr, now_dt).get_next(datetime).timestamp()
    if kind == "interval":
        minutes = int(schedule_expr)
        if minutes < 1:
            raise ValueError(f"interval must be at least 1 minute, got {schedule_expr!r}")
        return (now_dt + timedelta(minutes=minutes)).timestamp()
    if kind == "once":
        dt = datetime.fromisoformat(run_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        if dt <= now_dt:
            raise ValueError(f"run_at is in the past: {run_at}")
        return dt.timestamp()
    raise ValueError(f"Unknown cron kind: {kind}")


def list_cron_jobs() -> list[dict]:
    rows = _conn.execute("SELECT * FROM cron_jobs ORDER BY enabled DESC, next_run_at ASC").fetchall()
    return [dict(r) for r in rows]


def add_cron_job(
    name: str,
    kind: str,
    prompt: str,
    deliver_chat_id: str,
    schedule_expr: str | None = None,
    run_at: str | None = None,
    job_id: str | None = None,
    enabled: bool = True,
) -> dict:
    if DELIVER_TARGET.fullmatch(deliver_chat_id) is None:
        raise ValueError(f"deliver_chat_id must be <chat_id> or <chat_id>:<topic_id>, got {deliver_chat_id!r}")
    jid = job_id or uuid.uuid4().hex[:12]
    next_ts = compute_next_run(kind, schedule_expr, run_at) if enabled else None
    _conn.execute(
        "INSERT OR REPLACE INTO cron_jobs (id, name, enabled, kind, schedule_expr, run_at, prompt, deliver_chat_id, next_run_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (jid, name, 1 if enabled else 0, kind, schedule_expr, run_at, prompt, str(deliver_chat_id), next_ts),
    )
    return dict(_conn.execute("SELECT * FROM cron_jobs WHERE id = ?", (jid,)).fetchone())


def update_cron_job(job_id: str, **fields) -> dict | None:
    row = _conn.execute("SELECT * FROM cron_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    cur = dict(row)
    for k in ("name", "enabled", "kind", "schedule_expr", "run_at", "prompt", "deliver_chat_id"):
        if k in fields and fields[k] is not None:
            cur[k] = 1 if (k == "enabled" and fields[k]) else (0 if k == "enabled" else fields[k])
    if DELIVER_TARGET.fullmatch(cur["deliver_chat_id"]) is None:
        raise ValueError(f"deliver_chat_id must be <chat_id> or <chat_id>:<topic_id>, got {cur['deliver_chat_id']!r}")
    cur["next_run_at"] = compute_next_run(cur["kind"], cur["schedule_expr"], cur["run_at"]) if cur["enabled"] else None
    _conn.execute(
        "UPDATE cron_jobs SET name=?, enabled=?, kind=?, schedule_expr=?, run_at=?, prompt=?, deliver_chat_id=?, next_run_at=? WHERE id=?",
        (cur["name"], cur["enabled"], cur["kind"], cur["schedule_expr"], cur["run_at"], cur["prompt"], str(cur["deliver_chat_id"]), cur["next_run_at"], job_id),
    )
    return dict(_conn.execute("SELECT * FROM cron_jobs WHERE id = ?", (job_id,)).fetchone())


def delete_cron_job(job_id: str) -> bool:
    cur = _conn.execute("DELETE FROM cron_jobs WHERE id = ?", (job_id,))
    return cur.rowcount > 0


def due_cron_jobs(now_ts: float | None = None) -> list[dict]:
    now = now_ts or time.time()
    rows = _conn.execute(
        "SELECT * FROM cron_jobs WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ? ORDER BY next_run_at ASC",
        (now,),
    ).fetchall()
    return [dict(r) for r in rows]


def mark_cron_ran(job: dict, status: str) -> None:
    now = time.time()
    if status == "running":
        # A job stays due while it runs, so a restart in the middle of the run fires it again.
        _conn.execute(
            "UPDATE cron_jobs SET last_run_at = ?, last_status = ? WHERE id = ?",
            (now, status, job["id"]),
        )
    elif job["kind"] == "once":
        _conn.execute(
            "UPDATE cron_jobs SET enabled = 0, last_run_at = ?, last_status = ?, next_run_at = NULL WHERE id = ?",
            (now, status, job["id"]),
        )
    else:
        nxt = compute_next_run(job["kind"], job["schedule_expr"], job["run_at"], now)
        _conn.execute(
            "UPDATE cron_jobs SET last_run_at = ?, last_status = ?, next_run_at = ? WHERE id = ?",
            (now, status, nxt, job["id"]),
        )
