import json
import os
import re
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from datetime import datetime, timedelta
from threading import local
from zoneinfo import ZoneInfo

from croniter import croniter

from pris.core.config import DB_PATH, load_config

DELIVER_TARGET = re.compile(r"-?\d+(:\d+)?")

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS conversations (
    id               TEXT PRIMARY KEY,
    source           TEXT NOT NULL,
    user_id          TEXT NOT NULL,
    title            TEXT NOT NULL,
    model            TEXT NOT NULL,
    created_at       REAL NOT NULL,
    last_activity_at REAL NOT NULL,
    session_id       TEXT,
    resume_at        TEXT
);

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
    model                  TEXT,            -- NULL = the agent profile's model
    updated_at             REAL NOT NULL,
    effort                 TEXT             -- NULL = the agent profile's effort
);

CREATE TABLE IF NOT EXISTS cron_jobs (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1,
    kind            TEXT NOT NULL,          -- cron | interval | once
    schedule_expr   TEXT,                   -- 5-field cron expression, or interval minutes as a string
    run_at          TEXT,                   -- ISO timestamp for once
    prompt          TEXT NOT NULL,
    deliver_chat_id TEXT NOT NULL,          -- "<chat_id>" or "<chat_id>:<topic_id>"
    next_run_at     REAL,
    last_run_at     REAL,
    last_status     TEXT,
    model           TEXT,                   -- NULL = the cron channel's main role
    owner_user_id   TEXT                    -- users.id; NULL = no owner, runs as the system user 'cron'
);
-- The skills the harness loads into a cron job's prompt, in order. A job without a row loads none.
CREATE TABLE IF NOT EXISTS cron_job_skills (
    job_id TEXT PRIMARY KEY REFERENCES cron_jobs (id),
    skills TEXT NOT NULL                    -- JSON list of skill names
);

-- The subagents and workflow runs a conversation's last or running turn started, for the rail. A new turn starts empty.
CREATE TABLE IF NOT EXISTS conversation_agents (
    conversation_id TEXT NOT NULL REFERENCES conversations (id),
    task_id         TEXT NOT NULL, -- the CLI's; a subagent's is also the id of its transcript
    kind            TEXT NOT NULL, -- subagent or workflow
    label           TEXT NOT NULL,
    agent_type      TEXT,          -- NULL: a workflow, or the call named none
    model           TEXT,          -- NULL: a workflow, or not known yet
    run_id          TEXT,          -- of a workflow, once its tool has answered
    agents          TEXT NOT NULL, -- of a workflow: JSON {index: {label, state}}
    state           TEXT NOT NULL, -- running, done, failed or stopped
    started_at      REAL NOT NULL,
    ended_at        REAL,
    PRIMARY KEY (conversation_id, task_id)
);

CREATE TABLE IF NOT EXISTS active_turns (
    conversation_id TEXT PRIMARY KEY,
    pid             INTEGER NOT NULL,
    started_at      REAL NOT NULL
);

-- Messages that wait for the running turn to end (runtime.deliver_queue), oldest first. held: the person stopped
-- the turn, so they wait until the conversation gets another message.
CREATE TABLE IF NOT EXISTS queued_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused: an old Remove button names no other message
    conversation_id TEXT NOT NULL REFERENCES conversations (id),
    user_id         TEXT NOT NULL,      -- who wrote it: its turn runs as them
    source          TEXT NOT NULL,      -- web | telegram: where it was written, and where its turn is shown
    chat_key        TEXT NOT NULL,      -- Telegram chat_key or "web:<user_id>"
    own_chat        INTEGER NOT NULL,   -- start_or_steer's own_chat
    prompt          TEXT NOT NULL,
    user_event      TEXT NOT NULL,      -- JSON
    held            INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS queued_messages_conversation ON queued_messages (conversation_id, id);

CREATE TABLE IF NOT EXISTS pending_questions (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations (id),
    question        TEXT NOT NULL,
    options         TEXT,           -- JSON {"multi": bool, "items": [{label, description, preview?}]} or NULL (free text)
    answer          TEXT,
    status          TEXT NOT NULL,  -- 'pending' | 'answered' | 'cancelled' | 'timeout'
    created_at      REAL NOT NULL,
    answered_at     REAL
);
CREATE INDEX IF NOT EXISTS pending_questions_conv ON pending_questions (conversation_id, status);

-- What turns asked a helper to run (pris.core.bridge). The status is for display and for the waiting turn: the
-- helper decides by itself whether its owner approved, so changing a row here runs nothing.
CREATE TABLE IF NOT EXISTS bridge_requests (
    id                TEXT PRIMARY KEY,
    helper            TEXT NOT NULL,
    conversation_id   TEXT NOT NULL REFERENCES conversations (id),
    requester_user_id TEXT NOT NULL,
    owner_user_id     TEXT NOT NULL,
    action            TEXT NOT NULL,
    parameters        TEXT NOT NULL,  -- JSON
    reason            TEXT NOT NULL,
    status            TEXT NOT NULL,  -- bridge.OPEN and bridge.CLOSED
    card              TEXT,           -- JSON, from the helper once it asked the owner
    created_at        REAL NOT NULL,
    expires_at        REAL,
    decided_at        REAL,
    decided_via       TEXT,           -- web | system
    finished_at       REAL,
    summary           TEXT,
    data              TEXT            -- JSON
);
CREATE INDEX IF NOT EXISTS bridge_requests_status ON bridge_requests (status);

-- The helpers and what each can run, as it advertised it last.
CREATE TABLE IF NOT EXISTS bridge_helpers (
    name         TEXT PRIMARY KEY,
    last_seen_at REAL NOT NULL,
    actions      TEXT NOT NULL        -- JSON
);

-- What waits to be fetched by a helper, oldest first.
CREATE TABLE IF NOT EXISTS bridge_messages (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    helper  TEXT NOT NULL,
    message TEXT NOT NULL             -- JSON
);

CREATE TABLE IF NOT EXISTS usage (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id       TEXT NOT NULL REFERENCES conversations (id),
    source                TEXT NOT NULL,
    user_id               TEXT NOT NULL,
    model                 TEXT NOT NULL,
    input_tokens          INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_creation_tokens INTEGER NOT NULL,
    cost_usd              REAL,            -- NULL when the SDK reports no total_cost_usd
    created_at            REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_created ON usage (created_at);

CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,            -- str(uuid.uuid4())
    name          TEXT NOT NULL,
    name_key      TEXT NOT NULL UNIQUE,        -- name.casefold()
    telegram_id   TEXT UNIQUE,                 -- numeric string; NULL = no Telegram
    is_admin      INTEGER NOT NULL,            -- 0 | 1
    profile_path  TEXT NOT NULL,               -- brain-relative POSIX path
    created_at    REAL NOT NULL,
    linked_at     REAL                         -- when telegram_id was last set; NULL = never
);

CREATE TABLE IF NOT EXISTS web_sessions (
    id           TEXT PRIMARY KEY,             -- uuid.uuid4().hex
    token_hash   TEXT NOT NULL UNIQUE,         -- hashlib.sha256(token.encode()).hexdigest()
    display_name TEXT NOT NULL,
    user_id      TEXT REFERENCES users (id) ON DELETE CASCADE,   -- NULL until linked
    created_at   REAL NOT NULL,
    last_seen_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS link_codes (
    code       TEXT PRIMARY KEY,               -- 6 characters of websessions.LINK_CODE_ALPHABET
    session_id TEXT NOT NULL REFERENCES web_sessions (id) ON DELETE CASCADE,
    expires_at REAL NOT NULL
);

-- The web push subscription of a web session's browser (pris.core.push).
CREATE TABLE IF NOT EXISTS push_subscriptions (
    session_id TEXT PRIMARY KEY REFERENCES web_sessions (id) ON DELETE CASCADE,
    endpoint   TEXT NOT NULL UNIQUE,           -- the push service's address for this browser
    p256dh     TEXT NOT NULL,
    auth       TEXT NOT NULL,
    host       TEXT NOT NULL                   -- of the page that subscribed
);

CREATE TABLE IF NOT EXISTS telegram_messages (
    chat_key        TEXT NOT NULL,             -- "<chat_id>" or "<chat_id>:<topic_id>"
    message_id      INTEGER NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations (id),
    PRIMARY KEY (chat_key, message_id)
);
CREATE INDEX IF NOT EXISTS telegram_messages_conversation ON telegram_messages (conversation_id, message_id);
CREATE TABLE IF NOT EXISTS chat_sessions (
    chat_key        TEXT NOT NULL,             -- Telegram chat_key or "web:<user_id>"
    seq             INTEGER NOT NULL,          -- 1, 2, 3... per chat_key
    conversation_id TEXT NOT NULL UNIQUE REFERENCES conversations (id),
    PRIMARY KEY (chat_key, seq)
);
CREATE TABLE IF NOT EXISTS telegram_topics (
    chat_id          INTEGER NOT NULL,
    topic_id         INTEGER NOT NULL,
    name             TEXT NOT NULL,
    created_at       REAL NOT NULL,
    last_activity_at REAL NOT NULL,
    deleted_at       REAL,                         -- NULL while live on Telegram
    PRIMARY KEY (chat_id, topic_id)
);
CREATE INDEX IF NOT EXISTS telegram_topics_active ON telegram_topics (deleted_at, last_activity_at);
-- A /resume turn: a throwaway conversation that searches the earlier sessions and records the one picked.
-- Kept for usage and audit, left out of session search and the conversation lists.
CREATE TABLE IF NOT EXISTS resume_searches (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id),
    target_id       TEXT REFERENCES conversations (id)  -- NULL until the person picks a session
);
-- Effort frozen on a conversation's first turn so later turns keep the prompt cache warm.
CREATE TABLE IF NOT EXISTS conversation_efforts (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id),
    effort          TEXT NOT NULL
);
-- Conversations the model names (started without a title of their own) and how many messages they had.
CREATE TABLE IF NOT EXISTS conversation_titles (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id),
    messages        INTEGER NOT NULL
);
-- Model switched to by a skill's frontmatter, kept for later turns of the conversation so the prompt cache stays warm.
CREATE TABLE IF NOT EXISTS conversation_models (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id),
    model           TEXT NOT NULL
);
-- What each conversation's last or running turn runs on: the model and effort asked for, a skill's switch of them
-- included, and the model the API answered with (NULL until it answers).
CREATE TABLE IF NOT EXISTS conversation_turn_profiles (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id),
    model           TEXT NOT NULL,
    effort          TEXT NOT NULL,
    served_model    TEXT
);
-- The conversation each /fork copy was made from.
CREATE TABLE IF NOT EXISTS conversation_forks (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id),
    source_id       TEXT NOT NULL REFERENCES conversations (id)
);
-- Favorites in the owner's web chat. A favorite without a custom marker is a star.
CREATE TABLE IF NOT EXISTS conversation_favorites (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id)
);
CREATE TABLE IF NOT EXISTS conversation_favorite_markers (
    conversation_id TEXT PRIMARY KEY REFERENCES conversation_favorites (conversation_id) ON DELETE CASCADE,
    marker          TEXT NOT NULL
);
-- How each person arranged the web chat's conversation list: its filters and folded sections, the same on all their
-- devices. No row: nothing arranged.
CREATE TABLE IF NOT EXISTS list_prefs (
    user_id TEXT PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    prefs   TEXT NOT NULL                    -- JSON: the fields of app.ListPrefsIn that were ever set
);
-- Conversations with an answer their owner has not read; seq is the event of the newest one. No row: read.
CREATE TABLE IF NOT EXISTS conversation_unread (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations (id),
    seq             INTEGER NOT NULL
);

-- One eval run of a skill (pris.core.skill_evals): queued by the admin panel, the skill_eval_run tool or
-- reflection, run one at a time by skill_evals.eval_loop. result is the run's JSON (cases, totals).
CREATE TABLE IF NOT EXISTS skill_eval_runs (
    id           TEXT PRIMARY KEY,
    skill        TEXT NOT NULL,
    trigger      TEXT NOT NULL,    -- admin | tool | reflect
    requested_by TEXT NOT NULL,    -- users.id or a system id
    status       TEXT NOT NULL,    -- queued | running | done | failed
    created_at   REAL NOT NULL,
    started_at   REAL,
    finished_at  REAL,
    result       TEXT,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS skill_eval_runs_skill ON skill_eval_runs (skill, created_at);

-- One run of a reflection eval case (pris.core.reflection_evals), queued by the admin panel or the
-- reflection_eval_run tool and run by skill_evals' loop. conversation_id is the run's reflection turn, set
-- before it starts so its tool server knows it is a test (close_topic only records, below).
CREATE TABLE IF NOT EXISTS reflection_eval_runs (
    id              TEXT PRIMARY KEY,
    case_name       TEXT NOT NULL,
    requested_by    TEXT NOT NULL,
    status          TEXT NOT NULL,    -- queued | running | done | failed
    created_at      REAL NOT NULL,
    started_at      REAL,
    finished_at     REAL,
    conversation_id TEXT,
    result          TEXT,
    error           TEXT
);
CREATE INDEX IF NOT EXISTS reflection_eval_runs_case ON reflection_eval_runs (case_name, created_at);

CREATE TABLE IF NOT EXISTS reflection_eval_closes (
    run_id                TEXT NOT NULL REFERENCES reflection_eval_runs (id),
    topic_conversation_id TEXT NOT NULL,
    at                    REAL NOT NULL
);
"""

class _ThreadLocalConn:
    """One SQLite connection per thread so concurrent FastAPI workers never share statement state."""

    def __init__(self) -> None:
        self._local = local()

    def _get(self) -> sqlite3.Connection:
        # Each thread opens its own connection lazily on first query.
        if not hasattr(self._local, "conn"):
            conn = sqlite3.connect(str(DB_PATH), timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = NORMAL")
            self._local.conn = conn
        return self._local.conn

    def execute(self, *args, **kwargs) -> sqlite3.Cursor:
        return self._get().execute(*args, **kwargs)

    def executescript(self, sql_script: str) -> sqlite3.Cursor:
        return self._get().executescript(sql_script)


DB_PATH.parent.mkdir(parents=True, exist_ok=True)
_conn = _ThreadLocalConn()
_conn.executescript(SCHEMA)


def _tz() -> ZoneInfo:
    return load_config().timezone


def create_conversation(
    conversation_id: str,
    source: str,
    user_id: str,
    title: str,
    model: str,
) -> None:
    now = time.time()
    _conn.execute(
        "INSERT INTO conversations (id, source, user_id, title, model, created_at, last_activity_at, session_id, resume_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, source, user_id, title, model, now, now, conversation_id, None),
    )


def get_conversation(conversation_id: str) -> dict | None:
    row = _conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    return None if row is None else dict(row)


def touch_conversation(conversation_id: str, model: str) -> None:
    _conn.execute(
        "UPDATE conversations SET last_activity_at = ?, model = ? WHERE id = ?",
        (time.time(), model, conversation_id),
    )


def set_conversation_session(conversation_id: str, session_id: str, resume_at: str | None) -> None:
    cur = _conn.execute(
        "UPDATE conversations SET session_id = ?, resume_at = ? WHERE id = ?",
        (session_id, resume_at, conversation_id),
    )
    if cur.rowcount == 0:
        raise KeyError(conversation_id)


def set_conversation_title(conversation_id: str, title: str) -> None:
    cur = _conn.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id))
    if cur.rowcount == 0:
        raise KeyError(conversation_id)


def start_titling(conversation_id: str) -> None:
    """Marks a new conversation as one the model names (see pris.core.naming)."""
    _conn.execute("INSERT INTO conversation_titles (conversation_id, messages) VALUES (?, 0)", (conversation_id,))


def count_titled_message(conversation_id: str) -> int | None:
    """Counts one more message of a conversation the model names and returns the new count; None for a
    conversation that keeps the title it was given."""
    row = _conn.execute(
        "UPDATE conversation_titles SET messages = messages + 1 WHERE conversation_id = ? RETURNING messages",
        (conversation_id,),
    ).fetchone()
    return None if row is None else row["messages"]


def recent_user_texts(conversation_id: str, limit: int) -> list[str]:
    """Text of the conversation's last `limit` user events, oldest first."""
    rows = _conn.execute(
        "SELECT json_extract(event, '$.text') AS text FROM events "
        "WHERE conversation_id = ? AND json_extract(event, '$.type') = 'user' ORDER BY seq DESC LIMIT ?",
        (conversation_id, limit),
    ).fetchall()
    return [r["text"] for r in reversed(rows)]


def user_texts(conversation_ids: Sequence[str]) -> dict[str, list[str]]:
    """Text of the user events of each conversation, oldest first, read from the search index."""
    texts: dict[str, list[str]] = {conversation_id: [] for conversation_id in conversation_ids}
    # The index is written in event order, a rewind included, so rowid order is event order.
    for row in _conn.execute(
        "SELECT conversation_id, text FROM events_fts WHERE role = 'user' "
        f"AND conversation_id IN ({', '.join('?' * len(texts))}) ORDER BY rowid",
        list(texts),
    ):
        texts[row["conversation_id"]].append(row["text"])
    return texts


def conversation_effort(conversation_id: str) -> str | None:
    """Effort frozen for `conversation_id` on turn 1, or None when none is stored."""
    row = _conn.execute(
        "SELECT effort FROM conversation_efforts WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    return None if row is None else row["effort"]


def set_conversation_effort(conversation_id: str, effort: str) -> None:
    _conn.execute(
        "INSERT INTO conversation_efforts (conversation_id, effort) VALUES (?, ?) "
        "ON CONFLICT(conversation_id) DO UPDATE SET effort = excluded.effort",
        (conversation_id, effort),
    )


def clear_conversation_effort(conversation_id: str) -> None:
    _conn.execute("DELETE FROM conversation_efforts WHERE conversation_id = ?", (conversation_id,))


def conversation_model(conversation_id: str) -> str | None:
    """Sticky model set by a skill's frontmatter for `conversation_id`, or None."""
    row = _conn.execute(
        "SELECT model FROM conversation_models WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    return None if row is None else row["model"]


def set_conversation_model(conversation_id: str, model: str) -> None:
    _conn.execute(
        "INSERT INTO conversation_models (conversation_id, model) VALUES (?, ?) "
        "ON CONFLICT(conversation_id) DO UPDATE SET model = excluded.model",
        (conversation_id, model),
    )


def clear_conversation_model(conversation_id: str) -> None:
    _conn.execute("DELETE FROM conversation_models WHERE conversation_id = ?", (conversation_id,))


def turn_profile(conversation_id: str) -> dict | None:
    """{model, effort, served_model} of the conversation's last or running turn, or None when it has had none."""
    row = _conn.execute(
        "SELECT model, effort, served_model FROM conversation_turn_profiles WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    return None if row is None else dict(row)


def set_turn_profile(conversation_id: str, model: str, effort: str) -> None:
    """Records the model and effort a turn starts on."""
    _conn.execute(
        "INSERT OR REPLACE INTO conversation_turn_profiles (conversation_id, model, effort) VALUES (?, ?, ?)",
        (conversation_id, model, effort),
    )


def update_turn_profile(conversation_id: str, **columns: str | None) -> None:
    """Changes columns of the running turn's profile (model, effort, served_model)."""
    assignments = ", ".join(f"{name} = ?" for name in columns)
    _conn.execute(
        f"UPDATE conversation_turn_profiles SET {assignments} WHERE conversation_id = ?",
        (*columns.values(), conversation_id),
    )


def set_favorite(conversation_id: str, marker: str) -> None:
    _conn.execute("BEGIN IMMEDIATE")
    try:
        # Replacing a favorite cascades the removal of its previous marker.
        _conn.execute("INSERT OR REPLACE INTO conversation_favorites (conversation_id) VALUES (?)", (conversation_id,))
        if marker != "star":
            _conn.execute(
                "INSERT INTO conversation_favorite_markers (conversation_id, marker) VALUES (?, ?)",
                (conversation_id, marker),
            )
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def remove_favorite(conversation_id: str) -> None:
    _conn.execute("DELETE FROM conversation_favorites WHERE conversation_id = ?", (conversation_id,))


def favorite_markers(user_id: str) -> dict[str, str]:
    rows = _conn.execute(
        "SELECT c.id, COALESCE(m.marker, 'star') FROM conversation_favorites f "
        "JOIN conversations c ON c.id = f.conversation_id "
        "LEFT JOIN conversation_favorite_markers m ON m.conversation_id = f.conversation_id WHERE c.user_id = ?",
        (user_id,),
    )
    return dict(rows)


def list_prefs(user_id: str) -> dict:
    """What `user_id` arranged in the web chat's conversation list."""
    row = _conn.execute("SELECT prefs FROM list_prefs WHERE user_id = ?", (user_id,)).fetchone()
    return {} if row is None else json.loads(row["prefs"])


def update_list_prefs(user_id: str, change: dict) -> None:
    """Each field of `change` replaces the stored one whole; the others stay, so two devices changing different
    fields do not undo each other."""
    _conn.execute(
        "INSERT INTO list_prefs (user_id, prefs) VALUES (?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET prefs = json_patch(prefs, excluded.prefs)",
        (user_id, json.dumps(change)),
    )


def mark_unread(conversation_id: str, seq: int) -> None:
    """The answer stored as event `seq` is new to the conversation's owner."""
    _conn.execute(
        "INSERT INTO conversation_unread (conversation_id, seq) VALUES (?, ?) "
        "ON CONFLICT (conversation_id) DO UPDATE SET seq = excluded.seq",
        (conversation_id, seq),
    )


def mark_read(conversation_id: str, up_to: int = sys.maxsize) -> None:
    """The owner read the conversation up to event `up_to`, by default all of it: a newer answer stays unread."""
    _conn.execute("DELETE FROM conversation_unread WHERE conversation_id = ? AND seq <= ?", (conversation_id, up_to))


def unread_seqs(user_id: str) -> dict[str, int]:
    """The unread conversations of `user_id`, each with the event of its newest answer."""
    rows = _conn.execute(
        "SELECT u.conversation_id, u.seq FROM conversation_unread u JOIN conversations c ON c.id = u.conversation_id "
        "WHERE c.user_id = ?",
        (user_id,),
    ).fetchall()
    return {r["conversation_id"]: r["seq"] for r in rows}


def list_conversations(
    limit: int = 200,
    *,
    source: str | None = None,
    user_id: str | None = None,
    offset: int = 0,
    favorites_only: bool = False,
    unread_only: bool = False,
) -> list[dict]:
    """Lists conversations ordered by last_activity_at DESC, optionally filtered by source, user_id, favorite
    and/or unread."""
    clauses: list[str] = []
    params: list = []
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(user_id)
    if favorites_only:
        clauses.append("id IN (SELECT conversation_id FROM conversation_favorites)")
    if unread_only:
        clauses.append("id IN (SELECT conversation_id FROM conversation_unread)")
    clauses.append("id NOT IN (SELECT conversation_id FROM resume_searches)")
    where = f"WHERE {' AND '.join(clauses)} "
    params.extend((limit, offset))
    rows = _conn.execute(
        "SELECT id, source, user_id, title, model, created_at, last_activity_at "
        f"FROM conversations {where}ORDER BY last_activity_at DESC LIMIT ? OFFSET ?",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def recent_conversations(
    user_ids: Sequence[str], sources: Sequence[str], *, since: float, limit: int, exclude_conversation_id: str
) -> list[dict]:
    """The conversations of these users on these channels active after `since`, newest first."""
    rows = _conn.execute(
        "SELECT id, source, title, last_activity_at FROM conversations "
        f"WHERE user_id IN ({', '.join('?' * len(user_ids))}) AND source IN ({', '.join('?' * len(sources))}) "
        "AND last_activity_at > ? AND id != ? AND id NOT IN (SELECT conversation_id FROM resume_searches) "
        "ORDER BY last_activity_at DESC LIMIT ?",
        (*user_ids, *sources, since, exclude_conversation_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def list_conversation_facets() -> dict:
    """Returns {'sources': sorted distinct sources, 'users': sorted distinct user_ids} from conversations."""
    sources = [r[0] for r in _conn.execute("SELECT DISTINCT source FROM conversations ORDER BY source").fetchall()]
    users = [r[0] for r in _conn.execute("SELECT DISTINCT user_id FROM conversations ORDER BY user_id").fetchall()]
    return {"sources": sources, "users": users}


def search_conversations(
    query: str,
    *,
    source: str | None = None,
    user_id: str | None = None,
    limit: int = 100,
    always: Collection[str] = (),
) -> list[dict]:
    """Conversations with a message, or a title, that holds every word of `query`, newest activity first, filtered by
    optional source and user_id. A word matches anywhere in a message whatever its case (ASCII letters), and at the
    start of a word whatever its case and accents. `limit` rows are listed, and past it those whose id is in
    `always`. Empty/whitespace query delegates to list_conversations(...).
    Each item has: id, source, user_id, title, model, created_at, last_activity_at, snippet (of the newest matching
    message, the words in [ ]; None when only the title matched)."""
    terms = query.split()
    if not terms:
        rows = list_conversations(limit=limit, source=source, user_id=user_id)
        return [row | {"snippet": None} for row in rows]
    # The word index, by prefix: it folds case and accents of any script, which LIKE does not.
    match = "text : (" + " ".join('"' + t.replace('"', '""') + '"*' for t in terms) + ")"
    # LIKE finds what is inside a word, which the index cannot. It reads every message, once.
    likes = ["%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for t in terms]
    every_like = " AND ".join("text LIKE ? ESCAPE '\\'" for _ in terms)
    clauses = ["c.id NOT IN (SELECT conversation_id FROM resume_searches)"]
    params: list = []
    if source is not None:
        clauses.append("c.source = ?")
        params.append(source)
    if user_id is not None:
        clauses.append("c.user_id = ?")
        params.append(user_id)
    where = " AND ".join(clauses)
    columns = "c.id, c.source, c.user_id, c.title, c.model, c.created_at, c.last_activity_at"
    # hit: the rowid of the conversation's newest matching message (sqlite takes it from the row of max(ts)).
    found = {
        row["id"]: dict(row)
        for row in _conn.execute(
            f"SELECT {columns}, m.hit FROM ("
            "SELECT conversation_id, rowid AS hit, max(ts) FROM events_fts "
            f"WHERE rowid IN (SELECT rowid FROM events_fts WHERE events_fts MATCH ?) OR ({every_like}) "
            "GROUP BY conversation_id) m "
            f"JOIN conversations c ON c.id = m.conversation_id WHERE {where}",
            [match, *likes, *params],
        )
    }
    # A title the model wrote is not message text: conversations whose title has every word match too.
    every_title = " AND ".join("c.title LIKE ? ESCAPE '\\'" for _ in terms)
    for row in _conn.execute(
        f"SELECT {columns}, NULL AS hit FROM conversations c WHERE {every_title} AND {where}", [*likes, *params]
    ):
        found.setdefault(row["id"], dict(row))
    ordered = sorted(found.values(), key=lambda row: row["last_activity_at"], reverse=True)
    listed = ordered[:limit] + [row for row in ordered[limit:] if row["id"] in always]
    snippets = _snippets(match, terms, [row["hit"] for row in listed if row["hit"] is not None])
    for row in listed:
        hit = row.pop("hit")
        row["snippet"] = None if hit is None else snippets[hit]
    return listed


def _snippets(match: str, terms: list[str], rowids: list[int]) -> dict[int, str]:
    """The excerpt of each of these search rows around what matched, by rowid."""
    marks = ", ".join("?" for _ in rowids)
    # The + keeps FTS5 from being asked row by row, which takes seconds for a short word.
    snippets = dict(_conn.execute(
        "SELECT rowid, snippet(events_fts, 2, '[', ']', '...', 32) FROM events_fts "
        f"WHERE events_fts MATCH ? AND +rowid IN ({marks})",
        [match, *rowids],
    ))
    # The rest matched inside a word, where FTS5 has nothing to mark.
    words = re.compile("|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)), re.IGNORECASE)
    for rowid, text in _conn.execute(f"SELECT rowid, text FROM events_fts WHERE rowid IN ({marks})", rowids):
        if rowid in snippets:
            continue
        at = words.search(text).start()
        head = re.sub(r"\s+", " ", text[max(0, at - 200):at])
        tail = re.sub(r"\s+", " ", text[at:at + 400])
        head = "..." + head[-30:] if len(head) > 30 else head
        tail = tail[:90] + "..." if len(tail) > 90 else tail
        snippets[rowid] = words.sub(lambda m: f"[{m[0]}]", head + tail)
    return snippets


def append_event(conversation_id: str, event: dict) -> int:
    """Stores the event as the conversation's next one and returns its seq."""
    now = time.time()
    seq = _conn.execute(
        "INSERT INTO events (conversation_id, seq, event) "
        "SELECT ?, coalesce(max(seq), 0) + 1, ? FROM events WHERE conversation_id = ? RETURNING seq",
        (conversation_id, json.dumps(event), conversation_id),
    ).fetchall()[0]["seq"]
    _conn.execute("UPDATE conversations SET last_activity_at = ? WHERE id = ?", (now, conversation_id))
    etype = event["type"]
    if etype in ("user", "text") and event["text"]:
        role = "user" if etype == "user" else "assistant"
        # sqlite cannot bind a lone surrogate (tool output cut in the middle of an emoji): the index gets "?"
        # in its place, the event row above keeps the original as a JSON escape.
        indexed = event["text"].encode("utf-8", "replace").decode("utf-8")
        _conn.execute(
            "INSERT INTO events_fts (conversation_id, role, text, ts) VALUES (?, ?, ?, ?)",
            (conversation_id, role, indexed, now),
        )
    return seq


def event_count(conversation_id: str) -> int:
    return _conn.execute("SELECT count(*) FROM events WHERE conversation_id = ?", (conversation_id,)).fetchone()[0]


def conversation_events(conversation_id: str, after: int = 0) -> list[dict]:
    rows = _conn.execute(
        "SELECT event FROM events WHERE conversation_id = ? AND seq > ? ORDER BY seq",
        (conversation_id, after),
    ).fetchall()
    return [json.loads(r["event"]) for r in rows]


def conversation_events_with_seq(conversation_id: str, after: int = 0) -> list[tuple[int, dict]]:
    rows = _conn.execute(
        "SELECT seq, event FROM events WHERE conversation_id = ? AND seq > ? ORDER BY seq",
        (conversation_id, after),
    ).fetchall()
    return [(r["seq"], json.loads(r["event"])) for r in rows]


def mark_continued(conversation_id: str, seq: int) -> None:
    _conn.execute(
        "UPDATE events SET event = json_set(event, '$.continued', json('true')) WHERE conversation_id = ? AND seq = ?",
        (conversation_id, seq),
    )


def delete_events_from(conversation_id: str, from_seq: int) -> None:
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute("SELECT created_at FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        if row is None:
            raise KeyError(conversation_id)
        # Each turn's indexed events inherit its user event's timestamp (created_at before any user event).
        ts = row["created_at"]
        _conn.execute("DELETE FROM events WHERE conversation_id = ? AND seq >= ?", (conversation_id, from_seq))
        _conn.execute("DELETE FROM events_fts WHERE conversation_id = ?", (conversation_id,))
        # An unread answer that is removed leaves nothing to read.
        _conn.execute("DELETE FROM conversation_unread WHERE conversation_id = ? AND seq >= ?", (conversation_id, from_seq))
        rows = _conn.execute(
            "SELECT event FROM events WHERE conversation_id = ? ORDER BY seq",
            (conversation_id,),
        ).fetchall()
        for r in rows:
            ev = json.loads(r["event"])
            etype = ev["type"]
            if etype == "user":
                ts = ev["at"]
            if etype in ("user", "text") and ev["text"]:
                role = "user" if etype == "user" else "assistant"
                # sqlite cannot bind a lone surrogate (tool output cut in the middle of an emoji): the index gets "?"
                # in its place, the event row keeps the original as a JSON escape.
                indexed = ev["text"].encode("utf-8", "replace").decode("utf-8")
                _conn.execute(
                    "INSERT INTO events_fts (conversation_id, role, text, ts) VALUES (?, ?, ?, ?)",
                    (conversation_id, role, indexed, ts),
                )
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def replace_answer_text(conversation_id: str, seq: int, text: str) -> None:
    """Gives the assistant's text event at `seq` a new text: in the event, in its search row and in the result
    that repeats it. All of it or nothing."""
    # sqlite cannot bind a lone surrogate: see append_event.
    def indexed(value: str) -> str:
        return value.encode("utf-8", "replace").decode("utf-8")

    def store(at: int, event: dict) -> None:
        _conn.execute(
            "UPDATE events SET event = ? WHERE conversation_id = ? AND seq = ?",
            (json.dumps(event), conversation_id, at),
        )

    _conn.execute("BEGIN IMMEDIATE")
    try:
        events = conversation_events_with_seq(conversation_id, seq - 1)
        event = events[0][1]
        old = event["text"]
        # Search rows carry no seq: of equal texts it does not matter which one changes.
        cur = _conn.execute(
            "UPDATE events_fts SET text = ? WHERE rowid = (SELECT rowid FROM events_fts "
            "WHERE conversation_id = ? AND role = 'assistant' AND text = ? LIMIT 1)",
            (indexed(text), conversation_id, indexed(old)),
        )
        if cur.rowcount != 1:
            raise LookupError(f"event {seq} of conversation {conversation_id} has no search row")
        store(seq, event | {"text": text})
        # The result of a turn repeats the texts it ends with: those with no tool call after them.
        for at, later in events[1:]:
            if later["type"] in ("tool_use", "user"):
                break
            if later["type"] == "result":
                if later["result"] is not None:
                    store(at, later | {"result": later["result"].replace(old, text, 1)})
                break
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def copy_conversation(
    source_id: str,
    conversation_id: str,
    *,
    source: str,
    user_id: str,
    title: str,
    session_id: str,
    rewrite: Callable[[str], str],
) -> None:
    """The rows of a /fork: a new conversation with `source_id`'s events, each as `rewrite` gives it back, their
    search index, the effort and model it froze and the link between the two. All of it or nothing."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        model = _conn.execute("SELECT model FROM conversations WHERE id = ?", (source_id,)).fetchone()["model"]
        create_conversation(conversation_id, source, user_id, title, model)
        set_conversation_session(conversation_id, session_id, resume_at=None)
        _conn.execute(
            "INSERT INTO conversation_forks (conversation_id, source_id) VALUES (?, ?)", (conversation_id, source_id)
        )
        rows = _conn.execute("SELECT seq, event FROM events WHERE conversation_id = ?", (source_id,)).fetchall()
        for row in rows:
            _conn.execute(
                "INSERT INTO events (conversation_id, seq, event) VALUES (?, ?, ?)",
                (conversation_id, row["seq"], rewrite(row["event"])),
            )
        _conn.execute(
            "INSERT INTO events_fts (conversation_id, role, text, ts) "
            "SELECT ?, role, text, ts FROM events_fts WHERE conversation_id = ?",
            (conversation_id, source_id),
        )
        for table, column in (("conversation_efforts", "effort"), ("conversation_models", "model")):
            _conn.execute(
                f"INSERT INTO {table} (conversation_id, {column}) SELECT ?, {column} FROM {table} WHERE conversation_id = ?",
                (conversation_id, source_id),
            )
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def forked_ids() -> set[str]:
    """The conversations that are /fork copies."""
    return {r[0] for r in _conn.execute("SELECT conversation_id FROM conversation_forks")}


def fork_links(conversation_id: str, user_id: str) -> tuple[bool, dict | None, list[dict]]:
    """Both directions of /fork for a conversation of `user_id`: whether it is a copy, what it was copied from (None
    unless that is the user's too) and the user's copies of it, oldest first."""
    source = _conn.execute(
        "SELECT c.id, c.title, c.user_id FROM conversation_forks f JOIN conversations c ON c.id = f.source_id "
        "WHERE f.conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    copies = _conn.execute(
        "SELECT c.id, c.title, c.created_at FROM conversation_forks f JOIN conversations c ON c.id = f.conversation_id "
        "WHERE f.source_id = ? AND c.user_id = ? ORDER BY c.created_at",
        (conversation_id, user_id),
    ).fetchall()
    shown = None
    if source is not None and source["user_id"] == user_id:
        shown = {"id": source["id"], "title": source["title"]}
    return source is not None, shown, [dict(r) for r in copies]


def search_sessions(query: str, *, limit: int, user_id: str | None, exclude_conversation_id: str) -> list[dict]:
    """Past conversation text matching every word of `query`, newest first. `exclude_conversation_id` is the
    searching conversation itself; /resume search turns are left out too."""
    # Raw text is not valid FTS5 syntax ("wi-fi" parses as column "fi"), so each word is matched as a quoted phrase.
    match = "text : (" + " ".join('"' + t.replace('"', '""') + '"' for t in query.split()) + ")"
    # user_id is None for search_all (all conversations) and set for search_own (caller's own only).
    user_filter = "" if user_id is None else "AND c.user_id = ?"
    params = (match, exclude_conversation_id, limit) if user_id is None else (match, exclude_conversation_id, user_id, limit)
    rows = _conn.execute(
        f"""
        SELECT events_fts.conversation_id, c.source, c.user_id, c.title, events_fts.role,
               snippet(events_fts, 2, '[', ']', '...', 32) AS snippet,
               events_fts.ts
        FROM events_fts
        JOIN conversations c ON c.id = events_fts.conversation_id
        WHERE events_fts MATCH ? AND c.id != ?
          AND c.id NOT IN (SELECT conversation_id FROM resume_searches) {user_filter}
        ORDER BY events_fts.ts DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def first_audit_at() -> float:
    """When the oldest recorded tool call was made; now when there is none."""
    ts = _conn.execute("SELECT MIN(ts) FROM audit").fetchone()[0]
    return time.time() if ts is None else ts


def count_conversations_since(source: str, since: float) -> int:
    return _conn.execute(
        "SELECT COUNT(*) FROM conversations WHERE source = ? AND created_at > ?", (source, since)
    ).fetchone()[0]


def tool_uses_by_conversation(source: str, since: float) -> list[dict]:
    """The main agent's MCP tool calls on a channel, one row per tool and conversation: calls, first_at, last_at,
    after_skill (a skill was loaded before the first one) and tool_calls (every tool call of the conversation)."""
    rows = _conn.execute(
        "WITH calls AS (SELECT a.conversation_id, a.tool_name, a.ts FROM audit a "
        "JOIN conversations c ON c.id = a.conversation_id WHERE c.source = ? AND a.ts > ? AND a.agent_id IS NULL), "
        "per_conversation AS (SELECT conversation_id, COUNT(*) AS tool_calls, "
        "MIN(CASE WHEN tool_name = 'Skill' THEN ts END) AS skill_at FROM calls GROUP BY conversation_id) "
        "SELECT calls.tool_name, COUNT(*) AS calls, MIN(calls.ts) AS first_at, MAX(calls.ts) AS last_at, "
        "COALESCE(p.skill_at < MIN(calls.ts), 0) AS after_skill, p.tool_calls "
        "FROM calls JOIN per_conversation p ON p.conversation_id = calls.conversation_id "
        "WHERE calls.tool_name LIKE 'mcp\\_\\_%' ESCAPE '\\' GROUP BY calls.conversation_id, calls.tool_name",
        (source, since),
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
            json.dumps(tool_input),
            None if tool_response is None else json.dumps(tool_response, default=str),
            error,
            duration_ms,
        ),
    )


def skill_usage() -> dict[str, dict]:
    """Queries audit WHERE tool_name = 'Skill' grouped by json_extract(tool_input, '$.skill').
    Returns {skill_name: {'last_used_at': float, 'use_count': int}}."""
    rows = _conn.execute(
        """
        SELECT json_extract(tool_input, '$.skill') AS skill,
               MAX(ts) AS last_used_at,
               COUNT(*) AS use_count
        FROM audit
        WHERE tool_name = 'Skill' AND json_extract(tool_input, '$.skill') IS NOT NULL
        GROUP BY skill
        """
    ).fetchall()
    return {
        str(r["skill"]): {"last_used_at": float(r["last_used_at"]), "use_count": int(r["use_count"])}
        for r in rows
    }


def get_chat_state(chat_key: str) -> dict | None:
    row = _conn.execute("SELECT * FROM chat_state WHERE chat_key = ?", (chat_key,)).fetchone()
    return None if row is None else dict(row)


def set_chat_state(
    chat_key: str,
    active_conversation_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    clear_conversation: bool = False,
) -> None:
    now = time.time()
    cur = get_chat_state(chat_key)
    if cur is None:
        _conn.execute(
            "INSERT INTO chat_state (chat_key, active_conversation_id, model, effort, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (chat_key, None if clear_conversation else active_conversation_id, model, effort, now),
        )
        return
    new_conv = (
        None
        if clear_conversation
        else (active_conversation_id if active_conversation_id is not None else cur["active_conversation_id"])
    )
    new_model = model if model is not None else cur["model"]
    new_effort = effort if effort is not None else cur["effort"]
    _conn.execute(
        "UPDATE chat_state SET active_conversation_id = ?, model = ?, effort = ?, updated_at = ? WHERE chat_key = ?",
        (new_conv, new_model, new_effort, now, chat_key),
    )


def clear_chat_override(chat_key: str, field: str) -> None:
    if field not in ("model", "effort"):
        raise ValueError(f"chat override field must be model or effort, got {field!r}")
    _conn.execute(f"UPDATE chat_state SET {field} = NULL, updated_at = ? WHERE chat_key = ?", (time.time(), chat_key))


def list_chat_overrides() -> list[dict]:
    rows = _conn.execute(
        "SELECT chat_key, model, effort, updated_at FROM chat_state "
        "WHERE model IS NOT NULL OR effort IS NOT NULL ORDER BY updated_at DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def last_result_cost(conversation_id: str) -> float | None:
    """Cumulative total_cost_usd of the newest stored result event in `conversation_id` that carries one, or None."""
    row = _conn.execute(
        "SELECT json_extract(event, '$.total_cost_usd') AS cost FROM events "
        "WHERE conversation_id = ? AND json_extract(event, '$.type') = 'result' "
        "AND json_extract(event, '$.total_cost_usd') IS NOT NULL "
        "ORDER BY seq DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    return None if row is None else float(row["cost"])


def insert_usage(
    conversation_id: str,
    source: str,
    user_id: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    cost_usd: float | None,
) -> None:
    _conn.execute(
        "INSERT INTO usage (conversation_id, source, user_id, model, input_tokens, output_tokens, "
        "cache_read_tokens, cache_creation_tokens, cost_usd, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, source, user_id, model, input_tokens, output_tokens,
         cache_read_tokens, cache_creation_tokens, cost_usd, time.time()),
    )


def usage_report(days: int) -> dict:
    if days < 1:
        raise ValueError(f"days must be >= 1, got {days}")
    tz = _tz()
    rows = _conn.execute(
        "SELECT source, model, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, "
        "cost_usd, created_at FROM usage WHERE created_at >= ?",
        (time.time() - days * 86400,),
    ).fetchall()

    def blank() -> dict:
        return {"turns": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                "cache_creation_tokens": 0, "cost_usd": 0.0}

    def add(acc: dict, row: sqlite3.Row) -> None:
        acc["turns"] += 1
        for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
            acc[k] += row[k]
        if row["cost_usd"] is not None:
            acc["cost_usd"] += row["cost_usd"]

    totals = blank()
    by_day: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    by_channel: dict[str, dict] = {}
    for row in rows:
        day = datetime.fromtimestamp(row["created_at"], tz=tz).strftime("%Y-%m-%d")
        add(totals, row)
        add(by_day.setdefault(day, blank()), row)
        add(by_model.setdefault(row["model"], blank()), row)
        add(by_channel.setdefault(row["source"], blank()), row)

    def ranked(groups: dict[str, dict], key: str) -> list[dict]:
        out = [{key: name} | acc for name, acc in groups.items()]
        out.sort(key=lambda r: (r["cost_usd"], r["input_tokens"] + r["output_tokens"]), reverse=True)
        return out

    return {
        "days": days,
        "totals": totals,
        "by_day": [{"day": d} | by_day[d] for d in sorted(by_day)],
        "by_model": ranked(by_model, "model"),
        "by_channel": ranked(by_channel, "source"),
    }


def compute_next_run(kind: str, schedule_expr: str | None, run_at: str | None) -> float:
    tz = _tz()
    now_dt = datetime.now(tz)
    if kind == "cron":
        if schedule_expr is None:
            raise ValueError("kind cron needs schedule_expr")
        if len(schedule_expr.split()) != 5:
            raise ValueError(f"cron expression must have exactly 5 fields, got {schedule_expr!r}")
        return croniter(schedule_expr, now_dt).get_next(datetime).timestamp()
    if kind == "interval":
        if schedule_expr is None:
            raise ValueError("kind interval needs schedule_expr (minutes)")
        minutes = int(schedule_expr)
        if minutes < 1:
            raise ValueError(f"interval must be at least 1 minute, got {schedule_expr!r}")
        return (now_dt + timedelta(minutes=minutes)).timestamp()
    if kind == "once":
        if run_at is None:
            raise ValueError("kind once needs run_at")
        dt = datetime.fromisoformat(run_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        if dt <= now_dt:
            raise ValueError(f"run_at is in the past: {run_at}")
        return dt.timestamp()
    raise ValueError(f"Unknown cron kind: {kind}")


# A cron_jobs row with its `skills` list ([] for a job without a cron_job_skills row).
_CRON_JOB = "SELECT c.*, s.skills FROM cron_jobs c LEFT JOIN cron_job_skills s ON s.job_id = c.id"


def _cron_job(row: sqlite3.Row) -> dict:
    job = dict(row)
    job["skills"] = [] if job["skills"] is None else json.loads(job["skills"])
    return job


def _set_cron_job_skills(job_id: str, skills: Sequence[str]) -> None:
    _conn.execute("DELETE FROM cron_job_skills WHERE job_id = ?", (job_id,))
    if skills:
        _conn.execute("INSERT INTO cron_job_skills (job_id, skills) VALUES (?, ?)", (job_id, json.dumps(list(skills))))


def list_cron_jobs(owner_user_id: str | None = None) -> list[dict]:
    """Every job, or the jobs of one owner."""
    # None is the caller that sees every job: the admin panel, the scheduler, a person with reminders_all.
    if owner_user_id is None:
        rows = _conn.execute(_CRON_JOB + " ORDER BY c.enabled DESC, c.next_run_at ASC").fetchall()
    else:
        rows = _conn.execute(
            _CRON_JOB + " WHERE c.owner_user_id = ? ORDER BY c.enabled DESC, c.next_run_at ASC",
            (owner_user_id,),
        ).fetchall()
    return [_cron_job(r) for r in rows]


def get_cron_job(job_id: str) -> dict | None:
    """Returns the job (its cron_jobs row plus `skills`), or None if not found."""
    row = _conn.execute(_CRON_JOB + " WHERE c.id = ?", (job_id,)).fetchone()
    return None if row is None else _cron_job(row)


def add_cron_job(
    name: str,
    kind: str,
    prompt: str,
    deliver_chat_id: str,
    schedule_expr: str | None,
    run_at: str | None,
    model: str | None,
    owner_user_id: str | None,
    skills: Sequence[str] = (),
) -> dict:
    """owner_user_id is a users.id, or None for a job that runs as the system user. `skills` are the skill names
    the harness loads into the prompt, in order; the caller checks they exist (skills.require_loadable)."""
    if DELIVER_TARGET.fullmatch(deliver_chat_id) is None:
        raise ValueError(f"deliver_chat_id must be <chat_id> or <chat_id>:<topic_id>, got {deliver_chat_id!r}")
    model = None if model == "" else model
    jid = uuid.uuid4().hex[:12]
    _conn.execute(
        "INSERT INTO cron_jobs (id, name, enabled, kind, schedule_expr, run_at, prompt, deliver_chat_id, next_run_at, "
        "model, owner_user_id) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
        (jid, name, kind, schedule_expr, run_at, prompt, deliver_chat_id,
         compute_next_run(kind, schedule_expr, run_at), model, owner_user_id),
    )
    _set_cron_job_skills(jid, skills)
    return get_cron_job(jid)


def update_cron_job(
    job_id: str,
    *,
    name: str | None = None,
    enabled: bool | None = None,
    kind: str | None = None,
    schedule_expr: str | None = None,
    run_at: str | None = None,
    prompt: str | None = None,
    deliver_chat_id: str | None = None,
    model: str | None = None,
    owner_user_id: str | None = None,
    skills: list[str] | None = None,
) -> dict | None:
    """A None argument leaves that column unchanged; "" clears model or owner_user_id, [] clears skills. Returns
    None when there is no such job."""
    cur = get_cron_job(job_id)
    if cur is None:
        return None
    before = (cur["enabled"], cur["kind"], cur["schedule_expr"], cur["run_at"])
    given = {
        "name": name,
        "kind": kind,
        "schedule_expr": schedule_expr,
        "run_at": run_at,
        "prompt": prompt,
        "deliver_chat_id": deliver_chat_id,
    }
    cur.update({k: v for k, v in given.items() if v is not None})
    if model is not None:
        cur["model"] = None if model == "" else model
    if owner_user_id is not None:
        cur["owner_user_id"] = None if owner_user_id == "" else owner_user_id
    if kind is not None and kind != before[1]:
        if kind == "once":
            cur["schedule_expr"] = None
        elif kind in ("cron", "interval"):
            cur["run_at"] = None
    if cur["kind"] not in ("cron", "interval", "once"):
        raise ValueError(f"Unknown cron kind: {cur['kind']}")
    if DELIVER_TARGET.fullmatch(cur["deliver_chat_id"]) is None:
        raise ValueError(f"deliver_chat_id must be <chat_id> or <chat_id>:<topic_id>, got {cur['deliver_chat_id']!r}")
    if enabled is not None:
        cur["enabled"] = int(enabled)
    elif cur["kind"] == "once" and cur["run_at"] != before[3]:
        # A one-shot that already ran is disabled: giving it a new time arms it again.
        cur["enabled"] = 1
    # An edit that leaves the schedule alone keeps next_run_at, so renaming an interval job does not restart its interval.
    if (cur["enabled"], cur["kind"], cur["schedule_expr"], cur["run_at"]) != before:
        cur["next_run_at"] = compute_next_run(cur["kind"], cur["schedule_expr"], cur["run_at"]) if cur["enabled"] else None
    _conn.execute(
        "UPDATE cron_jobs SET name=?, enabled=?, kind=?, schedule_expr=?, run_at=?, prompt=?, deliver_chat_id=?, "
        "next_run_at=?, model=?, owner_user_id=? WHERE id=?",
        (cur["name"], cur["enabled"], cur["kind"], cur["schedule_expr"], cur["run_at"], cur["prompt"],
         cur["deliver_chat_id"], cur["next_run_at"], cur["model"], cur["owner_user_id"], job_id),
    )
    if skills is not None:
        _set_cron_job_skills(job_id, skills)
    return get_cron_job(job_id)


def delete_cron_job(job_id: str) -> bool:
    _conn.execute("DELETE FROM cron_job_skills WHERE job_id = ?", (job_id,))
    cur = _conn.execute("DELETE FROM cron_jobs WHERE id = ?", (job_id,))
    return cur.rowcount > 0


def orphan_cron_jobs(owner_user_id: str) -> int:
    """Takes the owner off every job of a user that is being deleted and disables those jobs. Returns how many."""
    cur = _conn.execute(
        "UPDATE cron_jobs SET owner_user_id = NULL, enabled = 0, next_run_at = NULL WHERE owner_user_id = ?",
        (owner_user_id,),
    )
    return cur.rowcount


def due_cron_jobs() -> list[dict]:
    rows = _conn.execute(
        _CRON_JOB + " WHERE c.enabled = 1 AND c.next_run_at IS NOT NULL AND c.next_run_at <= ? ORDER BY c.next_run_at ASC",
        (time.time(),),
    ).fetchall()
    return [_cron_job(r) for r in rows]


def mark_cron_ran(job: dict, status: str) -> None:
    """job is the row as it was when the job became due. 'running' marks the start, any other status the end."""
    now = time.time()
    if status == "running":
        # A job stays due while it runs, so a restart in the middle of the run fires it again.
        _conn.execute("UPDATE cron_jobs SET last_run_at = ?, last_status = ? WHERE id = ?", (now, status, job["id"]))
        return
    row = _conn.execute("SELECT enabled, kind, schedule_expr, run_at FROM cron_jobs WHERE id = ?", (job["id"],)).fetchone()
    if row is None:
        # The job deleted itself (or was deleted from another chat) during the run.
        return
    if tuple(row) != (job["enabled"], job["kind"], job["schedule_expr"], job["run_at"]):
        # Edited during the run: that edit already set enabled and next_run_at, and they are not overwritten.
        _conn.execute("UPDATE cron_jobs SET last_run_at = ?, last_status = ? WHERE id = ?", (now, status, job["id"]))
        return
    if job["kind"] != "once":
        next_run = compute_next_run(job["kind"], job["schedule_expr"], job["run_at"]) if job["enabled"] else None
        _conn.execute(
            "UPDATE cron_jobs SET last_run_at = ?, last_status = ?, next_run_at = ? WHERE id = ?",
            (now, status, next_run, job["id"]),
        )
        return
    if status == "ok":
        delete_cron_job(job["id"])
        return
    # A one-shot that failed stays listed, disabled, with its status.
    _conn.execute(
        "UPDATE cron_jobs SET enabled = 0, last_run_at = ?, last_status = ?, next_run_at = NULL WHERE id = ?",
        (now, status, job["id"]),
    )


def _queued(row: sqlite3.Row) -> dict:
    return dict(row) | {"own_chat": bool(row["own_chat"]), "held": bool(row["held"]), "user_event": json.loads(row["user_event"])}


def add_queued(
    conversation_id: str, *, user_id: str, source: str, chat_key: str, own_chat: bool, prompt: str, user_event: dict
) -> None:
    _conn.execute(
        "INSERT INTO queued_messages (conversation_id, user_id, source, chat_key, own_chat, prompt, user_event) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, user_id, source, chat_key, own_chat, prompt, json.dumps(user_event)),
    )


def queued_messages(conversation_id: str) -> list[dict]:
    rows = _conn.execute("SELECT * FROM queued_messages WHERE conversation_id = ? ORDER BY id", (conversation_id,))
    return [_queued(r) for r in rows.fetchall()]


def chat_queued_messages(chat_key: str, conversation_id: str | None) -> list[dict]:
    """What waits that was written in this chat, or in the chat's active conversation from anywhere."""
    rows = _conn.execute(
        "SELECT * FROM queued_messages WHERE chat_key = ? OR conversation_id = ? ORDER BY id", (chat_key, conversation_id)
    )
    return [_queued(r) for r in rows.fetchall()]


def get_queued(queued_id: int) -> dict | None:
    row = _conn.execute("SELECT * FROM queued_messages WHERE id = ?", (queued_id,)).fetchone()
    return None if row is None else _queued(row)


def next_queued(conversation_id: str) -> dict | None:
    """The message that goes when the running turn ends; None when nothing waits or what waits is held."""
    row = _conn.execute(
        "SELECT * FROM queued_messages WHERE conversation_id = ? AND held = 0 ORDER BY id LIMIT 1", (conversation_id,)
    ).fetchone()
    return None if row is None else _queued(row)


def queued_conversations() -> list[str]:
    rows = _conn.execute("SELECT DISTINCT conversation_id FROM queued_messages WHERE held = 0").fetchall()
    return [r["conversation_id"] for r in rows]


def claim_queued(queued_id: int, *, held_too: bool) -> bool:
    """Takes a message off the queue to give it to a turn. False when it is gone, or held and held_too is not set."""
    cur = _conn.execute("DELETE FROM queued_messages WHERE id = ? AND held <= ?", (queued_id, int(held_too)))
    return cur.rowcount == 1


def delete_queued(queued_id: int) -> None:
    _conn.execute("DELETE FROM queued_messages WHERE id = ?", (queued_id,))


def hold_queue(conversation_id: str) -> None:
    _conn.execute("UPDATE queued_messages SET held = 1 WHERE conversation_id = ?", (conversation_id,))


def release_queue(conversation_id: str) -> None:
    _conn.execute("UPDATE queued_messages SET held = 0 WHERE conversation_id = ?", (conversation_id,))


def mark_turn_running(conversation_id: str) -> None:
    """INSERT OR REPLACE into active_turns (conversation_id, pid=os.getpid(), started_at=time.time())."""
    _conn.execute(
        "INSERT OR REPLACE INTO active_turns (conversation_id, pid, started_at) VALUES (?, ?, ?)",
        (conversation_id, os.getpid(), time.time()),
    )


def mark_turn_done(conversation_id: str) -> None:
    """DELETE FROM active_turns WHERE conversation_id = ?."""
    _conn.execute("DELETE FROM active_turns WHERE conversation_id = ?", (conversation_id,))


def is_turn_active(conversation_id: str) -> bool:
    """Returns True iff a row exists in active_turns for conversation_id."""
    row = _conn.execute("SELECT 1 FROM active_turns WHERE conversation_id = ?", (conversation_id,)).fetchone()
    return row is not None


def clear_agents(conversation_id: str) -> None:
    """Forgets the subagents and workflow runs of the conversation's last turn."""
    _conn.execute("DELETE FROM conversation_agents WHERE conversation_id = ?", (conversation_id,))


def start_agent(conversation_id: str, task_id: str, kind: str, label: str, agent_type: str | None) -> None:
    """A subagent or workflow run starts, or one that had ended runs on (a subagent sent another message)."""
    _conn.execute(
        "INSERT INTO conversation_agents (conversation_id, task_id, kind, label, agent_type, agents, state, started_at) "
        "VALUES (?, ?, ?, ?, ?, '{}', 'running', ?) "
        "ON CONFLICT (conversation_id, task_id) DO UPDATE SET state = 'running', started_at = excluded.started_at, ended_at = NULL",
        (conversation_id, task_id, kind, label, agent_type, time.time()),
    )


def update_agent(conversation_id: str, task_id: str, **columns: str) -> None:
    """Changes columns (model, run_id) of a subagent or workflow run."""
    assignments = ", ".join(f"{name} = ?" for name in columns)
    _conn.execute(
        f"UPDATE conversation_agents SET {assignments} WHERE conversation_id = ? AND task_id = ?",
        (*columns.values(), conversation_id, task_id),
    )


def update_workflow_agents(conversation_id: str, task_id: str, changed: list[dict]) -> None:
    """Merges what a workflow reports of its agents ({index, label, state}), those that changed since the last time."""
    patch = {str(agent["index"]): {"label": agent["label"], "state": agent["state"]} for agent in changed}
    _conn.execute(
        "UPDATE conversation_agents SET agents = json_patch(agents, ?) WHERE conversation_id = ? AND task_id = ?",
        (json.dumps(patch), conversation_id, task_id),
    )


def end_agent(conversation_id: str, task_id: str, state: str) -> None:
    _conn.execute(
        "UPDATE conversation_agents SET state = ?, ended_at = ? "
        "WHERE conversation_id = ? AND task_id = ? AND ended_at IS NULL",
        (state, time.time(), conversation_id, task_id),
    )


def stop_agents(conversation_id: str) -> None:
    """The turn is over: what had not ended by itself was stopped with it."""
    _conn.execute(
        "UPDATE conversation_agents SET state = 'stopped', ended_at = ? WHERE conversation_id = ? AND ended_at IS NULL",
        (time.time(), conversation_id),
    )


def _agent_row(row: sqlite3.Row) -> dict:
    agents = json.loads(row["agents"])
    return dict(row) | {"agents": [{"index": int(index)} | agents[index] for index in sorted(agents, key=int)]}


def list_agents(conversation_ids: list[str]) -> dict[str, list[dict]]:
    """The subagents and workflow runs of these conversations, by conversation, in the order they first started."""
    out: dict[str, list[dict]] = {}
    for row in _conn.execute(
        "SELECT * FROM conversation_agents WHERE conversation_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY rowid",
        (json.dumps(conversation_ids),),
    ):
        out.setdefault(row["conversation_id"], []).append(_agent_row(row))
    return out


def get_agent(conversation_id: str, task_id: str) -> dict | None:
    row = _conn.execute(
        "SELECT * FROM conversation_agents WHERE conversation_id = ? AND task_id = ?", (conversation_id, task_id)
    ).fetchone()
    return None if row is None else _agent_row(row)


def clear_active_turns() -> None:
    """Clears active_turns, cancels orphaned pending_questions and ends the agents of any prior process."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        _conn.execute("DELETE FROM active_turns")
        _conn.execute("UPDATE conversation_agents SET state = 'stopped', ended_at = ? WHERE ended_at IS NULL", (time.time(),))
        rows = _conn.execute(
            "SELECT id, conversation_id FROM pending_questions WHERE status = 'pending' ORDER BY created_at ASC"
        ).fetchall()
        if rows:
            now = time.time()
            _conn.execute("UPDATE pending_questions SET status = 'cancelled', answered_at = ? WHERE status = 'pending'", (now,))
            for r in rows:
                append_event(
                    r["conversation_id"],
                    {"type": "question_answered", "id": r["id"], "answer": None, "status": "cancelled"},
                )
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def _decode_bridge_request(row: sqlite3.Row) -> dict:
    decoded = dict(row)
    for column in ("parameters", "card", "data"):
        decoded[column] = None if row[column] is None else json.loads(row[column])
    return decoded


def create_bridge_request(request: dict, message: dict) -> None:
    """Stores a new request together with the message that brings it to its helper."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        _conn.execute(
            "INSERT INTO bridge_requests (id, helper, conversation_id, requester_user_id, owner_user_id, action, "
            "parameters, reason, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?)",
            (request["id"], request["helper"], request["conversation_id"], request["requester_user_id"],
             request["owner_user_id"], request["action"], json.dumps(request["parameters"]), request["reason"], time.time()),
        )
        add_bridge_message(request["helper"], message)
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def get_bridge_request(request_id: str) -> dict | None:
    row = _conn.execute("SELECT * FROM bridge_requests WHERE id = ?", (request_id,)).fetchone()
    return None if row is None else _decode_bridge_request(row)


def list_bridge_requests(statuses: Collection[str] | None = None, limit: int = 100) -> list[dict]:
    """The newest requests, newest first; statuses None: of any status."""
    where = "" if statuses is None else f"WHERE status IN ({', '.join('?' * len(statuses))})"
    rows = _conn.execute(
        f"SELECT * FROM bridge_requests {where} ORDER BY created_at DESC LIMIT ?", (*(statuses or ()), limit)
    ).fetchall()
    return [_decode_bridge_request(row) for row in rows]


def move_bridge_request(request_id: str, before: Collection[str], event: Callable[[dict], dict] | None, **columns) -> bool:
    """Updates a request that is in one of the statuses `before` and stores event(updated row) in its conversation.
    False, and nothing changes, when it is in another status."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute(
            f"UPDATE bridge_requests SET {', '.join(f'{c} = ?' for c in columns)} "
            f"WHERE id = ? AND status IN ({', '.join('?' * len(before))}) RETURNING *",
            (*columns.values(), request_id, *before),
        ).fetchone()
        if row is not None and event is not None:
            append_event(row["conversation_id"], event(_decode_bridge_request(row)))
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise
    return row is not None


def add_bridge_message(helper: str, message: dict) -> None:
    _conn.execute("INSERT INTO bridge_messages (helper, message) VALUES (?, ?)", (helper, json.dumps(message)))


def take_bridge_message(helper: str) -> dict | None:
    """Removes and returns the oldest message for a helper."""
    # Asked several times a second: only a message there is takes the write lock.
    if _conn.execute("SELECT 1 FROM bridge_messages WHERE helper = ? LIMIT 1", (helper,)).fetchone() is None:
        return None
    row = _conn.execute(
        "DELETE FROM bridge_messages WHERE id = (SELECT min(id) FROM bridge_messages WHERE helper = ?) RETURNING message",
        (helper,),
    ).fetchone()
    return None if row is None else json.loads(row["message"])


def clear_bridge_messages(helper: str) -> None:
    _conn.execute("DELETE FROM bridge_messages WHERE helper = ?", (helper,))


def save_bridge_helper(name: str, actions: list[dict]) -> None:
    _conn.execute(
        "INSERT INTO bridge_helpers (name, last_seen_at, actions) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO UPDATE SET last_seen_at = excluded.last_seen_at, actions = excluded.actions",
        (name, time.time(), json.dumps(actions)),
    )


def touch_bridge_helper(name: str) -> None:
    _conn.execute("UPDATE bridge_helpers SET last_seen_at = ? WHERE name = ?", (time.time(), name))


def list_bridge_helpers() -> list[dict]:
    rows = _conn.execute("SELECT * FROM bridge_helpers ORDER BY name").fetchall()
    return [dict(row) | {"actions": json.loads(row["actions"])} for row in rows]


def _decode_question(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "question": row["question"],
        "options": None if row["options"] is None else json.loads(row["options"])["items"],
        "multi": False if row["options"] is None else json.loads(row["options"])["multi"],
        "answer": row["answer"],
        "status": row["status"],
        "created_at": row["created_at"],
        "answered_at": row["answered_at"],
    }


def create_pending_question(conversation_id: str, question: str, options: list[dict] | None, multi: bool) -> dict:
    """options: [{label, description, preview (absent without one)}], None for a free-text question; multi: several options may be picked."""
    return create_pending_questions(conversation_id, [(question, options, multi)])[0]


def create_pending_questions(conversation_id: str, questions: list[tuple[str, list[dict] | None, bool]]) -> list[dict]:
    """The questions of one ask_user call, each (question, options, multi) as for create_pending_question. Stored
    together: whoever sees the first, sees how many there are."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        rows = []
        for question, options, multi in questions:
            qid = uuid.uuid4().hex[:12]
            now = time.time()
            options_json = None if options is None else json.dumps({"multi": multi, "items": options})
            _conn.execute(
                "INSERT INTO pending_questions (id, conversation_id, question, options, answer, status, created_at, answered_at) "
                "VALUES (?, ?, ?, ?, NULL, 'pending', ?, NULL)",
                (qid, conversation_id, question, options_json, now),
            )
            append_event(
                conversation_id,
                {"type": "question", "id": qid, "question": question, "options": options, "multi": multi},
            )
            rows.append(_conn.execute("SELECT * FROM pending_questions WHERE id = ?", (qid,)).fetchone())
        _conn.execute("COMMIT")
        return [_decode_question(row) for row in rows]
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def get_pending_question(question_id: str) -> dict | None:
    row = _conn.execute("SELECT * FROM pending_questions WHERE id = ?", (question_id,)).fetchone()
    return None if row is None else _decode_question(row)


def active_pending_question(conversation_id: str) -> dict | None:
    row = _conn.execute(
        "SELECT * FROM pending_questions WHERE conversation_id = ? AND status = 'pending' ORDER BY created_at ASC, rowid ASC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    return None if row is None else _decode_question(row)


def list_pending_questions() -> list[dict]:
    rows = _conn.execute(
        "SELECT * FROM pending_questions WHERE status = 'pending' ORDER BY created_at ASC"
    ).fetchall()
    return [_decode_question(r) for r in rows]


def answer_pending_question(question_id: str, answer: str) -> dict:
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute("SELECT * FROM pending_questions WHERE id = ?", (question_id,)).fetchone()
        if row is None:
            raise KeyError(question_id)
        if row["status"] != "pending":
            raise ValueError(f"question {question_id} is {row['status']}")
        now = time.time()
        _conn.execute(
            "UPDATE pending_questions SET status = 'answered', answer = ?, answered_at = ? WHERE id = ?",
            (answer, now, question_id),
        )
        append_event(
            row["conversation_id"],
            {"type": "question_answered", "id": question_id, "answer": answer, "status": "answered"},
        )
        updated = _conn.execute("SELECT * FROM pending_questions WHERE id = ?", (question_id,)).fetchone()
        _conn.execute("COMMIT")
        return _decode_question(updated)
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def cancel_pending_question(question_id: str) -> dict:
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute("SELECT * FROM pending_questions WHERE id = ?", (question_id,)).fetchone()
        if row is None:
            raise KeyError(question_id)
        if row["status"] != "pending":
            raise ValueError(f"question {question_id} is {row['status']}")
        now = time.time()
        _conn.execute(
            "UPDATE pending_questions SET status = 'cancelled', answered_at = ? WHERE id = ?",
            (now, question_id),
        )
        append_event(
            row["conversation_id"],
            {"type": "question_answered", "id": question_id, "answer": None, "status": "cancelled"},
        )
        updated = _conn.execute("SELECT * FROM pending_questions WHERE id = ?", (question_id,)).fetchone()
        _conn.execute("COMMIT")
        return _decode_question(updated)
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def cancel_pending_questions_for_conversation(conversation_id: str) -> list[str]:
    _conn.execute("BEGIN IMMEDIATE")
    try:
        rows = _conn.execute(
            "SELECT id FROM pending_questions WHERE conversation_id = ? AND status = 'pending' ORDER BY created_at ASC",
            (conversation_id,),
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            now = time.time()
            _conn.execute(
                "UPDATE pending_questions SET status = 'cancelled', answered_at = ? WHERE conversation_id = ? AND status = 'pending'",
                (now, conversation_id),
            )
            for qid in ids:
                append_event(
                    conversation_id,
                    {"type": "question_answered", "id": qid, "answer": None, "status": "cancelled"},
                )
        _conn.execute("COMMIT")
        return ids
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def timeout_pending_question(question_id: str) -> bool:
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute(
            "SELECT conversation_id, status FROM pending_questions WHERE id = ?",
            (question_id,),
        ).fetchone()
        if row is None or row["status"] != "pending":
            _conn.execute("COMMIT")
            return False
        now = time.time()
        _conn.execute(
            "UPDATE pending_questions SET status = 'timeout', answered_at = ? WHERE id = ?",
            (now, question_id),
        )
        append_event(
            row["conversation_id"],
            {"type": "question_answered", "id": question_id, "answer": None, "status": "timeout"},
        )
        _conn.execute("COMMIT")
        return True
    except BaseException:
        _conn.execute("ROLLBACK")
        raise



def list_active_turn_ids() -> list[str]:
    """Returns conversation_ids from active_turns whose recorded pid is still alive.
    Rows whose pid raises ProcessLookupError on os.kill(pid, 0) are deleted and omitted."""
    rows = _conn.execute("SELECT conversation_id, pid FROM active_turns ORDER BY started_at ASC").fetchall()
    alive: list[str] = []
    stale: list[str] = []
    for row in rows:
        cid = row["conversation_id"]
        pid = int(row["pid"])
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            stale.append(cid)
            continue
        except PermissionError:
            # Process exists under another uid.
            pass
        alive.append(cid)
    for cid in stale:
        _conn.execute("DELETE FROM active_turns WHERE conversation_id = ?", (cid,))
    return alive


def add_telegram_message(chat_key: str, message_id: int, conversation_id: str) -> None:
    """Records which conversation a Telegram message belongs to: one a person sent into it, or one sent for it."""
    # A message sent for the conversation, or by a person into it: it is being read on Telegram.
    mark_read(conversation_id)
    _conn.execute(
        "INSERT INTO telegram_messages (chat_key, message_id, conversation_id) VALUES (?, ?, ?)",
        (chat_key, message_id, conversation_id),
    )


def telegram_message_conversation(chat_key: str, message_id: int) -> str | None:
    """The conversation a Telegram message belongs to, or None for a message no conversation was recorded for."""
    row = _conn.execute(
        "SELECT conversation_id FROM telegram_messages WHERE chat_key = ? AND message_id = ?",
        (chat_key, message_id),
    ).fetchone()
    return None if row is None else row["conversation_id"]


def telegram_message_owner(chat_id: int, message_id: int) -> tuple[str, str] | None:
    """(chat_key, conversation_id) the Telegram message was recorded under in chat_id, any of its topics included,
    or None for a message no conversation was recorded for. A message id is unique within a chat."""
    row = _conn.execute(
        "SELECT chat_key, conversation_id FROM telegram_messages WHERE message_id = ? AND (chat_key = ? OR chat_key LIKE ?)",
        (message_id, str(chat_id), f"{chat_id}:%"),
    ).fetchone()
    return None if row is None else (row["chat_key"], row["conversation_id"])


def chat_key_for_conversation(conversation_id: str) -> str | None:
    """The chat the conversation is a numbered session of (chat_sessions), or None when it is in none. Numbered
    as its first turn starts, before any message of it is recorded. A chat runs several conversations at once,
    so chat_state's active one does not answer this."""
    row = _conn.execute(
        "SELECT chat_key FROM chat_sessions WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    return None if row is None else row["chat_key"]


def get_telegram_topic(chat_id: int, topic_id: int) -> dict | None:
    row = _conn.execute(
        "SELECT * FROM telegram_topics WHERE chat_id = ? AND topic_id = ?",
        (chat_id, topic_id),
    ).fetchone()
    return None if row is None else dict(row)


def upsert_telegram_topic(chat_id: int, topic_id: int, *, name: str | None = None) -> dict:
    """Records a Telegram topic on first sight, or marks it active (and live) again. `name` replaces its
    name; None keeps the stored one ("" for a topic first seen without a name)."""
    now = time.time()
    _conn.execute(
        "INSERT INTO telegram_topics (chat_id, topic_id, name, created_at, last_activity_at, deleted_at) "
        "VALUES (?, ?, ?, ?, ?, NULL) "
        "ON CONFLICT (chat_id, topic_id) DO UPDATE SET last_activity_at = excluded.last_activity_at, deleted_at = NULL",
        (chat_id, topic_id, "" if name is None else name, now, now),
    )
    if name is not None:
        _conn.execute(
            "UPDATE telegram_topics SET name = ? WHERE chat_id = ? AND topic_id = ?",
            (name, chat_id, topic_id),
        )
    row = _conn.execute(
        "SELECT * FROM telegram_topics WHERE chat_id = ? AND topic_id = ?",
        (chat_id, topic_id),
    ).fetchone()
    return dict(row)


# A private chat's id is the user's id, always positive; a group forum's id is negative, and its topics belong to
# the group. A live bot-DM topic always has its session in chat_state: the turn that opens it records it there.
_LIVE_DM_TOPICS = """
    SELECT t.chat_id, t.topic_id, t.name, cs.active_conversation_id AS conversation_id,
           c.created_at, c.last_activity_at
    FROM telegram_topics t
    JOIN chat_state cs ON cs.chat_key = t.chat_id || ':' || t.topic_id
    JOIN conversations c ON c.id = cs.active_conversation_id
    WHERE t.chat_id > 0 AND t.deleted_at IS NULL
"""


def live_dm_topics() -> list[dict]:
    """Live bot-DM topics as `{chat_id, topic_id, name, conversation_id, created_at, last_activity_at}` (the
    times of the topic's session), oldest activity first."""
    rows = _conn.execute(_LIVE_DM_TOPICS + " ORDER BY c.last_activity_at ASC").fetchall()
    return [dict(r) for r in rows]


def live_dm_topic_of_conversation(conversation_id: str) -> dict | None:
    """The live bot-DM topic whose session `conversation_id` is (fields as live_dm_topics), or None."""
    row = _conn.execute(_LIVE_DM_TOPICS + " AND cs.active_conversation_id = ?", (conversation_id,)).fetchone()
    return None if row is None else dict(row)


def mark_telegram_topic_deleted(chat_id: int, topic_id: int) -> None:
    """Marks the topic deleted on Telegram and clears its session from chat_state; the transcript stays."""
    _conn.execute(
        "UPDATE telegram_topics SET deleted_at = ? WHERE chat_id = ? AND topic_id = ?",
        (time.time(), chat_id, topic_id),
    )
    set_chat_state(f"{chat_id}:{topic_id}", clear_conversation=True)


def ensure_chat_session(chat_key: str, conversation_id: str) -> int:
    """Returns the per-chat session number (1, 2, 3...) of `conversation_id`, assigning the next one for
    `chat_key` on first sight. The conversation row must already exist."""
    row = _conn.execute(
        "SELECT seq FROM chat_sessions WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    if row is not None:
        return row["seq"]
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute(
            "SELECT seq FROM chat_sessions WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if row is not None:
            _conn.execute("COMMIT")
            return row["seq"]
        next_seq = _conn.execute(
            "SELECT coalesce(max(seq), 0) + 1 FROM chat_sessions WHERE chat_key = ?",
            (chat_key,),
        ).fetchone()[0]
        _conn.execute(
            "INSERT INTO chat_sessions (chat_key, seq, conversation_id) VALUES (?, ?, ?)",
            (chat_key, next_seq, conversation_id),
        )
        _conn.execute("COMMIT")
        return next_seq
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def chat_session_number(conversation_id: str) -> int | None:
    """The per-chat session number of `conversation_id`, or None if it has not been numbered."""
    row = _conn.execute(
        "SELECT seq FROM chat_sessions WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    return None if row is None else row["seq"]






def recent_messages(conversation_id: str, limit: int) -> list[tuple[str, str]]:
    """The newest `limit` texts of a conversation as (role, text), oldest first; role is user or assistant.
    Reads the indexed events table in reverse seq order and skips subagent text blocks."""
    out: list[tuple[str, str]] = []
    cur = _conn.execute(
        "SELECT event FROM events WHERE conversation_id = ? ORDER BY seq DESC",
        (conversation_id,),
    )
    try:
        for row in cur:
            ev = json.loads(row["event"])
            etype = ev["type"]
            if etype == "user" and ev["text"]:
                out.append(("user", ev["text"]))
            elif etype == "text" and ev["agent"] is None and ev["text"]:
                out.append(("assistant", ev["text"]))
            else:
                continue
            if len(out) >= limit:
                break
    finally:
        cur.close()
    out.reverse()
    return out


def recent_topic_messages(conversation_id: str, limit: int) -> list[tuple[str, str]]:
    """recent_messages for nightly reflection's view of a topic, plus a ("harness", "turn stopped before it
    finished") entry after each stopped turn, so a request the person stopped does not read as one still open."""
    out: list[tuple[str, str]] = []
    cur = _conn.execute(
        "SELECT event FROM events WHERE conversation_id = ? ORDER BY seq DESC",
        (conversation_id,),
    )
    try:
        for row in cur:
            ev = json.loads(row["event"])
            etype = ev["type"]
            if etype == "user" and ev["text"]:
                out.append(("user", ev["text"]))
            elif etype == "text" and ev["agent"] is None and ev["text"]:
                out.append(("assistant", ev["text"]))
            elif etype == "result" and ev["interrupted"]:
                out.append(("harness", "turn stopped before it finished"))
            else:
                continue
            if len(out) >= limit:
                break
    finally:
        cur.close()
    out.reverse()
    return out


def conversations_in_window(
    start_ts: float,
    end_ts: float,
    *,
    exclude_sources: Sequence[str] = (),
) -> list[dict]:
    """Returns conversation rows (all columns) with last_activity_at >= start_ts AND created_at < end_ts
    and source NOT IN exclude_sources, ordered by created_at ASC."""
    clauses = ["last_activity_at >= ?", "created_at < ?"]
    params: list = [start_ts, end_ts]
    if exclude_sources:
        placeholders = ", ".join("?" for _ in exclude_sources)
        clauses.append(f"source NOT IN ({placeholders})")
        params.extend(exclude_sources)
    where = " AND ".join(clauses)
    rows = _conn.execute(
        f"SELECT * FROM conversations WHERE {where} ORDER BY created_at ASC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


_USER_UPDATABLE = frozenset(
    {"name", "name_key", "telegram_id", "is_admin", "profile_path", "linked_at"}
)


def insert_user(row: dict) -> None:
    """row has the 8 users columns. sqlite3.IntegrityError on a duplicate id, name_key or telegram_id."""
    _conn.execute(
        "INSERT INTO users (id, name, name_key, telegram_id, is_admin, profile_path, created_at, linked_at) "
        "VALUES (:id, :name, :name_key, :telegram_id, :is_admin, :profile_path, :created_at, :linked_at)",
        row,
    )


def get_user_row(user_id: str) -> dict | None:
    row = _conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return None if row is None else dict(row)


def get_user_row_by_name_key(name_key: str) -> dict | None:
    row = _conn.execute("SELECT * FROM users WHERE name_key = ?", (name_key,)).fetchone()
    return None if row is None else dict(row)


def get_user_row_by_telegram_id(telegram_id: str) -> dict | None:
    row = _conn.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
    return None if row is None else dict(row)


def list_user_rows() -> list[dict]:
    """Accounts by name_key."""
    rows = _conn.execute("SELECT * FROM users ORDER BY name_key").fetchall()
    return [dict(r) for r in rows]


def update_user_row(user_id: str, **columns) -> None:
    """Sets the given columns; a None value stores NULL. ValueError on a column that cannot be updated,
    KeyError when there is no such row."""
    unknown = sorted(set(columns) - _USER_UPDATABLE)
    if unknown:
        raise ValueError(f"users columns cannot be updated: {', '.join(unknown)}")
    assignments = ", ".join(f"{name} = ?" for name in columns)
    cur = _conn.execute(f"UPDATE users SET {assignments} WHERE id = ?", (*columns.values(), user_id))
    if cur.rowcount == 0:
        raise KeyError(user_id)


def delete_user_row(user_id: str) -> None:
    cur = _conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    if cur.rowcount == 0:
        raise KeyError(user_id)


def last_activity_by_user() -> dict[str, float]:
    """conversations.user_id -> newest last_activity_at of that user's conversations."""
    rows = _conn.execute("SELECT user_id, MAX(last_activity_at) AS at FROM conversations GROUP BY user_id").fetchall()
    return {r["user_id"]: r["at"] for r in rows}


def insert_web_session(session_id: str, token_hash: str, display_name: str) -> dict:
    now = time.time()
    _conn.execute(
        "INSERT INTO web_sessions (id, token_hash, display_name, user_id, created_at, last_seen_at) "
        "VALUES (?, ?, ?, NULL, ?, ?)",
        (session_id, token_hash, display_name, now, now),
    )
    return dict(_conn.execute("SELECT * FROM web_sessions WHERE id = ?", (session_id,)).fetchone())


def get_web_session(session_id: str) -> dict | None:
    row = _conn.execute("SELECT * FROM web_sessions WHERE id = ?", (session_id,)).fetchone()
    return None if row is None else dict(row)


def get_web_session_by_token_hash(token_hash: str) -> dict | None:
    row = _conn.execute("SELECT * FROM web_sessions WHERE token_hash = ?", (token_hash,)).fetchone()
    return None if row is None else dict(row)


def touch_web_session(session_id: str) -> None:
    _conn.execute("UPDATE web_sessions SET last_seen_at = ? WHERE id = ?", (time.time(), session_id))


def list_web_sessions() -> list[dict]:
    rows = _conn.execute("SELECT * FROM web_sessions ORDER BY last_seen_at DESC").fetchall()
    return [dict(r) for r in rows]


def delete_web_session(session_id: str) -> bool:
    cur = _conn.execute("DELETE FROM web_sessions WHERE id = ?", (session_id,))
    return cur.rowcount > 0


def set_web_session_user(session_id: str, user_id: str) -> None:
    cur = _conn.execute("UPDATE web_sessions SET user_id = ? WHERE id = ?", (user_id, session_id))
    if cur.rowcount == 0:
        raise KeyError(session_id)


def replace_link_code(session_id: str, code: str, expires_at: float) -> None:
    """Stores the session's one live code. Its earlier code goes, and so does every expired code of any
    session, so a dead code never blocks a new one with the same characters."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        _conn.execute("DELETE FROM link_codes WHERE session_id = ? OR expires_at <= ?", (session_id, time.time()))
        _conn.execute(
            "INSERT INTO link_codes (code, session_id, expires_at) VALUES (?, ?, ?)",
            (code, session_id, expires_at),
        )
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


def take_link_code(code: str) -> str | None:
    """Deletes the code. Returns its session id when the code existed and had not expired."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute("SELECT session_id, expires_at FROM link_codes WHERE code = ?", (code,)).fetchone()
        _conn.execute("DELETE FROM link_codes WHERE code = ?", (code,))
        _conn.execute("COMMIT")
    except BaseException:
        _conn.execute("ROLLBACK")
        raise
    # No row: nobody holds this code. An expired code is deleted above and links nothing.
    if row is None or row["expires_at"] <= time.time():
        return None
    return row["session_id"]


def set_push_subscription(session_id: str, endpoint: str, p256dh: str, auth: str, host: str) -> None:
    """Stores the session's one subscription, in place of its earlier one and of any other session's with the same
    endpoint (the same browser under a new session)."""
    _conn.execute(
        "INSERT OR REPLACE INTO push_subscriptions (session_id, endpoint, p256dh, auth, host) VALUES (?, ?, ?, ?, ?)",
        (session_id, endpoint, p256dh, auth, host),
    )


def session_push_endpoint(session_id: str) -> str | None:
    row = _conn.execute("SELECT endpoint FROM push_subscriptions WHERE session_id = ?", (session_id,)).fetchone()
    return None if row is None else row["endpoint"]


def push_subscriptions_of_user(user_id: str) -> list[dict]:
    rows = _conn.execute(
        "SELECT p.* FROM push_subscriptions p JOIN web_sessions s ON s.id = p.session_id WHERE s.user_id = ?",
        (user_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def push_session_ids() -> set[str]:
    return {r["session_id"] for r in _conn.execute("SELECT session_id FROM push_subscriptions").fetchall()}


def delete_push_subscription(endpoint: str) -> None:
    _conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))


def delete_session_push_subscription(session_id: str) -> None:
    _conn.execute("DELETE FROM push_subscriptions WHERE session_id = ?", (session_id,))


def start_resume_search(conversation_id: str) -> None:
    """Marks `conversation_id` as a /resume search turn. Its row must exist (start_or_steer creates it)."""
    _conn.execute("INSERT INTO resume_searches (conversation_id) VALUES (?)", (conversation_id,))


def is_resume_search(conversation_id: str) -> bool:
    row = _conn.execute("SELECT 1 FROM resume_searches WHERE conversation_id = ?", (conversation_id,)).fetchone()
    return row is not None


def set_resume_pick(conversation_id: str, target_id: str) -> None:
    cur = _conn.execute(
        "UPDATE resume_searches SET target_id = ? WHERE conversation_id = ?", (target_id, conversation_id)
    )
    if cur.rowcount == 0:
        raise KeyError(conversation_id)


def finish_resume_search(conversation_id: str) -> str | None:
    """Ends /resume search `conversation_id` once its turn is over: returns the session picked, or None when none
    was. Its Telegram messages are forgotten, so a reply to one of them is a new message, not a turn of the search."""
    row = _conn.execute("SELECT target_id FROM resume_searches WHERE conversation_id = ?", (conversation_id,)).fetchone()
    if row is None:
        raise KeyError(conversation_id)
    _conn.execute("DELETE FROM telegram_messages WHERE conversation_id = ?", (conversation_id,))
    return row["target_id"]


def move_chat_session(chat_key: str, conversation_id: str) -> int:
    """Makes `conversation_id` a numbered session of `chat_key`, where /resume continues it, and returns its number
    there: its own when it already is one, else the next one (it leaves the chat it was numbered in, if any)."""
    _conn.execute("BEGIN IMMEDIATE")
    try:
        row = _conn.execute(
            "SELECT chat_key, seq FROM chat_sessions WHERE conversation_id = ?", (conversation_id,)
        ).fetchone()
        if row is not None and row["chat_key"] == chat_key:
            _conn.execute("COMMIT")
            return row["seq"]
        next_seq = _conn.execute(
            "SELECT coalesce(max(seq), 0) + 1 FROM chat_sessions WHERE chat_key = ?", (chat_key,)
        ).fetchone()[0]
        _conn.execute("DELETE FROM chat_sessions WHERE conversation_id = ?", (conversation_id,))
        _conn.execute(
            "INSERT INTO chat_sessions (chat_key, seq, conversation_id) VALUES (?, ?, ?)",
            (chat_key, next_seq, conversation_id),
        )
        _conn.execute("COMMIT")
        return next_seq
    except BaseException:
        _conn.execute("ROLLBACK")
        raise


SKILL_EVAL_TRIGGERS: tuple[str, ...] = ("admin", "tool", "reflect")


def _skill_eval_run(row: sqlite3.Row) -> dict:
    run = dict(row)
    run["result"] = None if row["result"] is None else json.loads(row["result"])
    return run


def queue_skill_eval(skill: str, trigger: str, requested_by: str) -> dict:
    """Queues an eval run of `skill`. A skill with a run already queued or running gets that run back instead."""
    if trigger not in SKILL_EVAL_TRIGGERS:
        raise ValueError(f"trigger must be one of {', '.join(SKILL_EVAL_TRIGGERS)}, got {trigger!r}")
    row = _conn.execute(
        "SELECT * FROM skill_eval_runs WHERE skill = ? AND status IN ('queued', 'running') ORDER BY created_at LIMIT 1",
        (skill,),
    ).fetchone()
    if row is not None:
        return _skill_eval_run(row)
    run_id = uuid.uuid4().hex[:12]
    _conn.execute(
        "INSERT INTO skill_eval_runs (id, skill, trigger, requested_by, status, created_at) VALUES (?, ?, ?, ?, 'queued', ?)",
        (run_id, skill, trigger, requested_by, time.time()),
    )
    return get_skill_eval_run(run_id)


def get_skill_eval_run(run_id: str) -> dict:
    """KeyError when there is no such run."""
    row = _conn.execute("SELECT * FROM skill_eval_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise KeyError(f"no skill eval run {run_id!r}")
    return _skill_eval_run(row)


def list_skill_eval_runs(skill: str | None = None, limit: int = 20) -> list[dict]:
    """Newest first; every skill's when skill is None."""
    if skill is None:
        rows = _conn.execute("SELECT * FROM skill_eval_runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    else:
        rows = _conn.execute(
            "SELECT * FROM skill_eval_runs WHERE skill = ? ORDER BY created_at DESC LIMIT ?", (skill, limit)
        ).fetchall()
    return [_skill_eval_run(r) for r in rows]


def claim_next_skill_eval() -> dict | None:
    """Marks the oldest queued run running and returns it; None when nothing is queued."""
    row = _conn.execute("SELECT id FROM skill_eval_runs WHERE status = 'queued' ORDER BY created_at LIMIT 1").fetchone()
    if row is None:
        return None
    _conn.execute(
        "UPDATE skill_eval_runs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
        (time.time(), row["id"]),
    )
    return get_skill_eval_run(row["id"])


def finish_skill_eval(run_id: str, result: dict) -> None:
    _conn.execute(
        "UPDATE skill_eval_runs SET status = 'done', finished_at = ?, result = ? WHERE id = ? AND status = 'running'",
        (time.time(), json.dumps(result, ensure_ascii=False), run_id),
    )


def fail_skill_eval(run_id: str, error: str, result: dict | None) -> None:
    """result keeps the cases that finished before the failure; None when none did."""
    _conn.execute(
        "UPDATE skill_eval_runs SET status = 'failed', finished_at = ?, error = ?, result = ? WHERE id = ? AND status = 'running'",
        (time.time(), error, None if result is None else json.dumps(result, ensure_ascii=False), run_id),
    )


def fail_interrupted_skill_evals() -> int:
    """At startup: a run still marked running was cut off by a restart. Returns how many were marked failed."""
    cur = _conn.execute(
        "UPDATE skill_eval_runs SET status = 'failed', finished_at = ?, error = 'interrupted by a restart' "
        "WHERE status = 'running'",
        (time.time(),),
    )
    return cur.rowcount


def conversation_usage(conversation_id: str) -> dict:
    """Token and cost totals of one conversation from the usage table. cost_usd is None when no turn reported one."""
    row = _conn.execute(
        "SELECT COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens, "
        "COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens, "
        "COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens, SUM(cost_usd) AS cost_usd "
        "FROM usage WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    return dict(row)


def _reflection_eval_run(row: sqlite3.Row) -> dict:
    run = dict(row)
    run["result"] = None if row["result"] is None else json.loads(row["result"])
    return run


def queue_reflection_eval(case_name: str, requested_by: str) -> dict:
    """Queues a run of a reflection eval case. A case with a run already queued or running gets that run back."""
    row = _conn.execute(
        "SELECT * FROM reflection_eval_runs WHERE case_name = ? AND status IN ('queued', 'running') "
        "ORDER BY created_at LIMIT 1",
        (case_name,),
    ).fetchone()
    if row is not None:
        return _reflection_eval_run(row)
    run_id = uuid.uuid4().hex[:12]
    _conn.execute(
        "INSERT INTO reflection_eval_runs (id, case_name, requested_by, status, created_at) VALUES (?, ?, ?, 'queued', ?)",
        (run_id, case_name, requested_by, time.time()),
    )
    return get_reflection_eval_run(run_id)


def get_reflection_eval_run(run_id: str) -> dict:
    """KeyError when there is no such run."""
    row = _conn.execute("SELECT * FROM reflection_eval_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise KeyError(f"no reflection eval run {run_id!r}")
    return _reflection_eval_run(row)


def list_reflection_eval_runs(case_name: str | None = None, limit: int = 20) -> list[dict]:
    """Newest first; every case's when case_name is None."""
    if case_name is None:
        rows = _conn.execute("SELECT * FROM reflection_eval_runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    else:
        rows = _conn.execute(
            "SELECT * FROM reflection_eval_runs WHERE case_name = ? ORDER BY created_at DESC LIMIT ?", (case_name, limit)
        ).fetchall()
    return [_reflection_eval_run(r) for r in rows]


def claim_next_reflection_eval() -> dict | None:
    """Marks the oldest queued run running and returns it; None when nothing is queued."""
    row = _conn.execute(
        "SELECT id FROM reflection_eval_runs WHERE status = 'queued' ORDER BY created_at LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    _conn.execute(
        "UPDATE reflection_eval_runs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
        (time.time(), row["id"]),
    )
    return get_reflection_eval_run(row["id"])


def set_reflection_eval_conversation(run_id: str, conversation_id: str) -> None:
    _conn.execute("UPDATE reflection_eval_runs SET conversation_id = ? WHERE id = ?", (conversation_id, run_id))


def reflection_eval_run_of_conversation(conversation_id: str) -> dict | None:
    """The running reflection eval whose turn is this conversation; None for any other conversation."""
    row = _conn.execute(
        "SELECT * FROM reflection_eval_runs WHERE conversation_id = ? AND status = 'running'", (conversation_id,)
    ).fetchone()
    return None if row is None else _reflection_eval_run(row)


def record_reflection_eval_close(run_id: str, topic_conversation_id: str) -> None:
    _conn.execute(
        "INSERT INTO reflection_eval_closes (run_id, topic_conversation_id, at) VALUES (?, ?, ?)",
        (run_id, topic_conversation_id, time.time()),
    )


def reflection_eval_closes(run_id: str) -> list[str]:
    """Topic conversation ids the run's close_topic calls named, first call first, each once."""
    rows = _conn.execute(
        "SELECT topic_conversation_id FROM reflection_eval_closes WHERE run_id = ? ORDER BY at", (run_id,)
    ).fetchall()
    return list(dict.fromkeys(r["topic_conversation_id"] for r in rows))


def finish_reflection_eval(run_id: str, result: dict) -> None:
    _conn.execute(
        "UPDATE reflection_eval_runs SET status = 'done', finished_at = ?, result = ? WHERE id = ? AND status = 'running'",
        (time.time(), json.dumps(result, ensure_ascii=False), run_id),
    )


def fail_reflection_eval(run_id: str, error: str) -> None:
    _conn.execute(
        "UPDATE reflection_eval_runs SET status = 'failed', finished_at = ?, error = ? WHERE id = ? AND status = 'running'",
        (time.time(), error, run_id),
    )


def fail_interrupted_reflection_evals() -> int:
    """At startup: a run still marked running was cut off by a restart. Returns how many were marked failed."""
    cur = _conn.execute(
        "UPDATE reflection_eval_runs SET status = 'failed', finished_at = ?, error = 'interrupted by a restart' "
        "WHERE status = 'running'",
        (time.time(),),
    )
    return cur.rowcount
