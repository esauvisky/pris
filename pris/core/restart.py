import asyncio
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import secrets
import subprocess
import threading
import time

from pris.core import db
from pris.core.config import DATA_DIR, PRIS_ROOT, load_config

RESTART_REQUEST_PATH = DATA_DIR / "restart.json"
SRC_DIR = Path(__file__).resolve().parents[2]
DEFAULT_SERVICE_UNIT = "pris.service"
DEFAULT_HEALTH_TIMEOUT = 60

_REQUEST_STATUSES = frozenset({"pending", "restarting"})

_running_commit: str | None = None
_waiters_lock = threading.Lock()
_waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()


@dataclass(frozen=True)
class RestartRequest:
    status: str                    # "pending" | "restarting"
    requested_at: float
    requested_by: str
    conversation_id: str | None
    source: str | None
    telegram_chat_key: str | None
    continue_prompt: str | None
    previous_commit: str | None


def service_unit() -> str:
    """Returns os.environ['PRIS_SERVICE_UNIT'] when set and non-empty, else DEFAULT_SERVICE_UNIT ('pris.service')."""
    # PRIS_SERVICE_UNIT is optional by design so test roots can target a throwaway unit instead of pris.service.
    val = os.environ["PRIS_SERVICE_UNIT"].strip() if "PRIS_SERVICE_UNIT" in os.environ else ""
    return val if val else DEFAULT_SERVICE_UNIT


def record_running_commit(src_dir: Path = SRC_DIR) -> str | None:
    """Records and returns `git -C src_dir rev-parse HEAD` (40-char SHA) in module state when (src_dir / '.git').exists(),
    else records and returns None. Raises RuntimeError if .git exists and rev-parse fails."""
    global _running_commit
    # Source checkout may be installed without a .git directory.
    if not (src_dir / ".git").exists():
        _running_commit = None
        return None
    res = subprocess.run(
        ["git", "-C", str(src_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        detail = "\n".join(part.strip() for part in (res.stderr, res.stdout) if part.strip())
        raise RuntimeError(f"git rev-parse HEAD failed ({res.returncode}): {detail}")
    sha = res.stdout.strip()
    if len(sha) != 40:
        raise RuntimeError(f"unexpected commit sha from git rev-parse HEAD: {sha!r}")
    _running_commit = sha
    return sha


def running_commit() -> str | None:
    """Returns the commit SHA captured at startup by record_running_commit(), or None."""
    return _running_commit


def _write_request(path: Path, req: RestartRequest, *, exclusive: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(req), indent=2, ensure_ascii=False) + "\n"
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if exclusive:
            try:
                os.link(tmp, path)
            except FileExistsError as e:
                raise FileExistsError("restart is already pending") from e
            tmp.unlink()
        else:
            os.replace(tmp, path)
    except BaseException:
        if fd != -1:
            os.close(fd)
        if tmp.exists():
            tmp.unlink()
        raise


def load_request(path: Path = RESTART_REQUEST_PATH) -> RestartRequest | None:
    """Reads and validates path if it exists, else returns None."""
    # restart.json exists only while a restart is pending or in progress.
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("restart request must be a JSON object")
    status = data["status"]
    if status not in _REQUEST_STATUSES:
        raise ValueError(f"invalid restart request status: {status!r}")
    requested_at = data["requested_at"]
    if isinstance(requested_at, bool) or not isinstance(requested_at, (int, float)):
        raise ValueError(f"invalid restart requested_at: {requested_at!r}")
    requested_by = data["requested_by"]
    if not isinstance(requested_by, str) or not requested_by:
        raise ValueError(f"invalid restart requested_by: {requested_by!r}")
    conversation_id = data["conversation_id"]
    if conversation_id is not None and not isinstance(conversation_id, str):
        raise ValueError(f"invalid restart conversation_id: {conversation_id!r}")
    source = data["source"]
    if source is not None and not isinstance(source, str):
        raise ValueError(f"invalid restart source: {source!r}")
    if conversation_id is not None and not source:
        raise ValueError("restart request with conversation_id must specify source")
    telegram_chat_key = data["telegram_chat_key"]
    if telegram_chat_key is not None and not isinstance(telegram_chat_key, str):
        raise ValueError(f"invalid restart telegram_chat_key: {telegram_chat_key!r}")
    continue_prompt = data["continue_prompt"]
    if continue_prompt is not None and not isinstance(continue_prompt, str):
        raise ValueError(f"invalid restart continue_prompt: {continue_prompt!r}")
    previous_commit = data["previous_commit"]
    if previous_commit is not None and not isinstance(previous_commit, str):
        raise ValueError(f"invalid restart previous_commit: {previous_commit!r}")
    return RestartRequest(
        status=status,
        requested_at=float(requested_at),
        requested_by=requested_by,
        conversation_id=conversation_id,
        source=source,
        telegram_chat_key=telegram_chat_key,
        continue_prompt=continue_prompt,
        previous_commit=previous_commit,
    )


def status_view(path: Path = RESTART_REQUEST_PATH) -> dict | None:
    """Returns JSON-serializable summary for /api/admin/status, or None when no request exists."""
    req = load_request(path)
    if req is None:
        return None
    return {
        "status": req.status,
        "requested_at": req.requested_at,
        "requested_by": req.requested_by,
        "conversation_id": req.conversation_id,
        "source": req.source,
        "has_continuation": req.continue_prompt is not None,
    }


def request_restart(
    *,
    requested_by: str,
    conversation_id: str | None = None,
    continue_prompt: str | None = None,
    reject_other_turns: bool = False,
    path: Path = RESTART_REQUEST_PATH,
) -> RestartRequest:
    """Records a pending restart request atomically (mode 0o600) at path."""
    if path.exists():
        raise FileExistsError("restart is already pending")
    if not isinstance(requested_by, str) or not requested_by.strip():
        raise ValueError("requested_by must be a non-empty string")
    if reject_other_turns:
        others = [cid for cid in db.list_active_turn_ids() if cid != conversation_id]
        if others:
            raise RuntimeError(f"other turns are running: {', '.join(others)}")
    if conversation_id is not None:
        if not isinstance(continue_prompt, str) or not continue_prompt.strip():
            raise ValueError("continue_prompt must be a non-empty string")
        conv = db.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(conversation_id)
        source = conv["source"]
        telegram_chat_key = None
        if source == "telegram":
            telegram_chat_key = db.chat_key_for_conversation(conversation_id)
            if telegram_chat_key is None:
                raise RuntimeError(f"no Telegram chat state for conversation {conversation_id}")
    else:
        if continue_prompt is not None:
            raise ValueError("continue_prompt requires conversation_id")
        source = None
        telegram_chat_key = None

    req = RestartRequest(
        status="pending",
        requested_at=time.time(),
        requested_by=requested_by,
        conversation_id=conversation_id,
        source=source,
        telegram_chat_key=telegram_chat_key,
        continue_prompt=continue_prompt,
        previous_commit=None,
    )
    _write_request(path, req, exclusive=True)
    notify_changed()
    return req


def cancel_request(path: Path = RESTART_REQUEST_PATH) -> bool:
    """Deletes a 'pending' restart request. Returns False if no request exists.
    Raises RuntimeError('restart already in progress') if status == 'restarting'.
    Notifies in-process waiters and returns True when cancelled."""
    req = load_request(path)
    if req is None:
        return False
    if req.status == "restarting":
        raise RuntimeError("restart already in progress")
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    notify_changed()
    return True


def mark_restarting(
    path: Path = RESTART_REQUEST_PATH,
    previous_commit: str | None = None,
) -> RestartRequest:
    """Atomically updates an existing 'pending' request to status='restarting' and sets previous_commit.
    Raises FileNotFoundError if missing, RuntimeError if status != 'pending'."""
    req = load_request(path)
    if req is None:
        raise FileNotFoundError(f"restart request not found: {path}")
    if req.status != "pending":
        raise RuntimeError(f"restart request is not pending (status: {req.status})")
    updated = replace(req, status="restarting", previous_commit=previous_commit)
    _write_request(path, updated, exclusive=False)
    notify_changed()
    return updated


def consume_request(path: Path = RESTART_REQUEST_PATH) -> RestartRequest | None:
    """Reads path if present, unlinks it immediately, and returns the RestartRequest (or None if absent).
    Called once on supervisor startup."""
    req = load_request(path)
    if req is None:
        return None
    try:
        path.unlink()
    except FileNotFoundError:
        return None
    notify_changed()
    return req


def launch_helper(
    *,
    unit: str | None = None,
    src_dir: Path = SRC_DIR,
    root_dir: Path = PRIS_ROOT,
    previous_commit: str | None = None,
    timeout: int = DEFAULT_HEALTH_TIMEOUT,
) -> str:
    """Invokes `systemd-run` to run deploy/pris-restart outside the service cgroup.
    Raises RuntimeError on non-zero exit. Returns the transient unit name."""
    target_unit = service_unit() if unit is None else unit
    helper_path = src_dir / "deploy" / "pris-restart"
    if not helper_path.is_file():
        raise FileNotFoundError(f"restart helper not found: {helper_path}")
    transient_unit = f"pris-restart-{int(time.time() * 1000)}"
    cmd = [
        "systemd-run",
        f"--unit={transient_unit}",
        "--description=Pris safe restart with rollback",
        "--property=Type=oneshot",
        "--collect",
        "--no-block",
        "/usr/bin/python3",
        str(helper_path),
        "--unit",
        target_unit,
        "--src",
        str(src_dir),
        "--root",
        str(root_dir),
        "--timeout",
        str(timeout),
        "--telegram-api-base",
        load_config().telegram_api_url,
    ]
    if previous_commit is not None:
        cmd.extend(["--previous-commit", previous_commit])
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        detail = "\n".join(part.strip() for part in (res.stderr, res.stdout) if part.strip())
        raise RuntimeError(f"systemd-run failed ({res.returncode}): {detail}")
    return transient_unit


def notify_changed() -> None:
    """Wakes any in-process coroutine awaiting wait_changed()."""
    with _waiters_lock:
        waiters = list(_waiters)
    for loop, ev in waiters:
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                # Event loop closed between is_closed() check and call_soon_threadsafe() during shutdown.
                if not loop.is_closed():
                    raise


async def wait_changed(timeout: float) -> None:
    """Waits up to timeout seconds for notify_changed()."""
    loop = asyncio.get_running_loop()
    ev = asyncio.Event()
    waiter = (loop, ev)
    with _waiters_lock:
        _waiters.add(waiter)
    try:
        try:
            await asyncio.wait_for(ev.wait(), timeout)
        except TimeoutError:
            return
    finally:
        with _waiters_lock:
            _waiters.discard(waiter)
