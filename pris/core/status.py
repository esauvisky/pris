import asyncio
import collections
import logging
import threading
import time
from collections.abc import AsyncIterator, Sequence

from pris.core import permissions
from pris.core.config import Config, load_config, scrub_secrets

STARTED_AT: float = time.time()
LOG_BUFFER_MAX: int = 2000
LOG_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
CHANNEL_NAMES: tuple[str, ...] = ("web", "telegram", "voice", "webhook", "cron", "reflect")
_CHANNEL_STATES = frozenset({"starting", "up", "degraded", "down"})


def _resolve_level(min_level: str) -> int:
    upper = min_level.upper()
    if upper not in LOG_LEVELS:
        raise ValueError(f"invalid log level: {min_level!r}")
    return LOG_LEVELS[upper]


class LogBuffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._lock = threading.Lock()
        self._entries: collections.deque[dict] = collections.deque(maxlen=LOG_BUFFER_MAX)
        self._seq: int = 0
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._exc_formatter = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if record.exc_info:
            exc_text = self._exc_formatter.formatException(record.exc_info)
            msg = f"{msg}\n{exc_text}" if msg else exc_text
        elif record.exc_text:
            msg = f"{msg}\n{record.exc_text}" if msg else record.exc_text
        with self._lock:
            self._seq += 1
            self._entries.append({
                "seq": self._seq,
                "ts": record.created,
                "level": record.levelname,
                "levelno": record.levelno,
                "logger": record.name,
                "message": msg,
            })
            waiters = list(self._waiters)
        for loop, ev in waiters:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    # Event loop closed between is_closed() check and call_soon_threadsafe() during shutdown.
                    if not loop.is_closed():
                        raise

    def entries(
        self,
        *,
        min_level: str = "INFO",
        after: int = 0,
        limit: int = 500,
        secrets: Sequence[str] = (),
    ) -> tuple[list[dict], int]:
        min_no = _resolve_level(min_level)
        if limit < 0:
            raise ValueError(f"limit must be >= 0, found {limit}")
        with self._lock:
            snapshot = list(self._entries)
            last_seq = self._seq
        matched = [e for e in snapshot if e["seq"] > after and e["levelno"] >= min_no]
        sliced = matched[-limit:] if limit > 0 else []
        return (
            [e | {"message": scrub_secrets(e["message"], secrets)} for e in sliced],
            last_seq,
        )

    def recent_errors(self, limit: int = 50, secrets: Sequence[str] = ()) -> list[dict]:
        if limit < 0:
            raise ValueError(f"limit must be >= 0, found {limit}")
        if limit == 0:
            return []
        with self._lock:
            snapshot = list(self._entries)
        errors = [e for e in reversed(snapshot) if e["levelno"] >= logging.ERROR][:limit]
        return [e | {"message": scrub_secrets(e["message"], secrets)} for e in errors]

    def stream(
        self,
        *,
        min_level: str = "INFO",
        after: int = 0,
        heartbeat: float = 30.0,
    ) -> AsyncIterator[dict]:
        min_no = _resolve_level(min_level)

        async def _gen() -> AsyncIterator[dict]:
            loop = asyncio.get_running_loop()
            ev = asyncio.Event()
            waiter = (loop, ev)
            with self._lock:
                self._waiters.add(waiter)
                # After a process restart, a reconnecting client's cursor may exceed this process's sequence.
                seen = 0 if after > self._seq else after
            try:
                while True:
                    ev.clear()
                    with self._lock:
                        batch = [e for e in self._entries if e["seq"] > seen]
                        last_seq = self._seq
                    if batch:
                        seen = batch[-1]["seq"]
                        matching = [e for e in batch if e["levelno"] >= min_no]
                        if matching:
                            secrets = load_config().secret_values()
                            for e in matching:
                                yield {"type": "log", **e, "message": scrub_secrets(e["message"], secrets)}
                        continue
                    seen = max(seen, last_seq)
                    try:
                        await asyncio.wait_for(ev.wait(), heartbeat)
                    except TimeoutError:
                        yield {"type": "ping"}
            finally:
                with self._lock:
                    self._waiters.discard(waiter)

        return _gen()


LOG_BUFFER = LogBuffer()


def install_log_buffer() -> LogBuffer:
    """Idempotently attaches LOG_BUFFER to the root logger with level logging.DEBUG."""
    LOG_BUFFER.setLevel(logging.DEBUG)
    root = logging.getLogger()
    if LOG_BUFFER not in root.handlers:
        root.addHandler(LOG_BUFFER)
    return LOG_BUFFER


_state_lock = threading.Lock()
_channel_states: dict[str, dict] = {}
_mcp_states: dict[str, dict] = {}


def set_channel_state(name: str, state: str, detail: str | None = None) -> None:
    """Records runtime state for a channel in CHANNEL_NAMES.
    state must be one of ('starting', 'up', 'degraded', 'down')."""
    if name not in CHANNEL_NAMES:
        raise ValueError(f"unknown channel: {name!r}")
    if state not in _CHANNEL_STATES:
        raise ValueError(f"invalid channel state: {state!r}")
    with _state_lock:
        _channel_states[name] = {
            "state": state,
            "detail": detail,
            "updated_at": time.time(),
        }


def get_channel_states(cfg: Config) -> dict[str, dict]:
    """Returns {name: {'configured': bool, 'state': str, 'detail': str | None, 'updated_at': float | None}}
    for each name in CHANNEL_NAMES. Unconfigured channels have state='disabled'. Configured channels
    not yet reported in this process have state='not_started'."""
    configured_map = {
        "web": cfg.web is not None,
        "telegram": cfg.telegram is not None,
        "voice": cfg.voice is not None,
        "webhook": cfg.webhook is not None,
        "cron": cfg.cron_enabled,
        "reflect": cfg.reflection is not None and cfg.reflection.enabled,
    }
    secrets = cfg.secret_values()
    with _state_lock:
        recorded = {k: dict(v) for k, v in _channel_states.items()}
    out: dict[str, dict] = {}
    for name in CHANNEL_NAMES:
        configured = configured_map[name]
        if not configured:
            out[name] = {
                "configured": False,
                "state": "disabled",
                "detail": None,
                "updated_at": None,
            }
        elif name in recorded:
            rec = recorded[name]
            detail = rec["detail"]
            out[name] = {
                "configured": True,
                "state": rec["state"],
                "detail": None if detail is None else scrub_secrets(detail, secrets),
                "updated_at": rec["updated_at"],
            }
        else:
            out[name] = {
                "configured": True,
                "state": "not_started",
                "detail": None,
                "updated_at": None,
            }
    return out


def record_mcp_servers(servers: Sequence[dict]) -> None:
    """Records observed MCP server statuses from CLI init or get_mcp_status().
    Each server dict has 'name', 'status', and optional 'error'."""
    now = time.time()
    with _state_lock:
        for server in servers:
            name = str(server["name"])
            # The SDK sets "error" only on a failed server.
            error = server["error"] if "error" in server else None
            _mcp_states[name] = {
                "state": str(server["status"]),
                "error": None if error is None else str(error),
                "checked_at": now,
            }


def get_mcp_states(cfg: Config) -> list[dict]:
    """Returns status dicts for built-in 'pris' followed by sorted cfg.mcp_servers:
    {'name': str, 'type': str, 'permission': str | None, 'subagent': bool,
     'state': str, 'error': str | None, 'checked_at': float | None}.
    'permission' is the permission somebody needs for the server; None for pris, which everybody gets.
    Unobserved servers have state='unknown'. 'type' is 'builtin' for pris, 'stdio' if 'command'
    in spec, else spec['type'] (or 'unknown' if neither)."""
    secrets = cfg.secret_values()
    with _state_lock:
        recorded = {k: dict(v) for k, v in _mcp_states.items()}

    def _entry(name: str, server_type: str, permission: str | None, subagent: bool) -> dict:
        if name in recorded:
            rec = recorded[name]
            state = rec["state"]
            error = None if rec["error"] is None else scrub_secrets(rec["error"], secrets)
            checked_at = rec["checked_at"]
        else:
            state = "unknown"
            error = None
            checked_at = None
        return {
            "name": name,
            "type": server_type,
            "permission": permission,
            "subagent": subagent,
            "state": state,
            "error": error,
            "checked_at": checked_at,
        }

    out = [_entry("pris", "builtin", None, True)]
    for name in sorted(cfg.mcp_servers):
        spec = cfg.mcp_servers[name]
        if "command" in spec:
            server_type = "stdio"
        elif "type" in spec:
            server_type = str(spec["type"])
        else:
            server_type = "unknown"
        # "subagent" defaults to True (same as pris/core/agent.py).
        subagent = spec["subagent"] if "subagent" in spec else True
        out.append(_entry(name, server_type, permissions.mcp_server_permission(spec), subagent))
    return out
