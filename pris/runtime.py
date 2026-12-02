import asyncio
import logging
import time
import uuid
from pathlib import Path

from pris import db
from pris.agent import Turn
from pris.config import CONVERSATIONS_DIR, Config

log = logging.getLogger("pris.runtime")


class Run:
    def __init__(self, turn: Turn) -> None:
        self.changed = asyncio.Event()
        self.turn = turn
        self.task: asyncio.Task | None = None

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()


RUNS: dict[str, Run] = {}


def ensure_conv_dirs(conversation_id: str) -> Path:
    conv = CONVERSATIONS_DIR / conversation_id
    for sub in ("uploads", "out", "work"):
        (conv / sub).mkdir(parents=True, exist_ok=True)
    return conv


def _log_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Turn crashed", exc_info=exc)


async def _drive(conversation_id: str, run: Run) -> None:
    try:
        async for event in run.turn.events():
            db.append_event(conversation_id, event)
            run.notify()
    except asyncio.CancelledError:
        db.append_event(conversation_id, {"type": "error", "message": "interrupted by shutdown"})
        raise
    except Exception as e:
        db.append_event(conversation_id, {"type": "error", "message": f"{type(e).__name__}: {e}"})
        raise
    finally:
        RUNS.pop(conversation_id, None)
        run.notify()


async def start_or_steer(
    cfg: Config,
    conversation_id: str | None,
    source: str,
    user_name: str,
    prompt: str,
    images: list[dict],
    user_event: dict,
    model: str | None = None,
    chat_id: str | None = None,
    thread_id: str | None = None,
    enable_browser: bool = True,
) -> tuple[str, int, Run, bool]:
    """Starts a new turn or steers a running one. Returns (conversation_id, after_seq, run, steered)."""
    chosen_model = model or cfg.default_model
    is_new = conversation_id is None
    if is_new:
        conversation_id = str(uuid.uuid4())
        db.create_conversation(
            conversation_id,
            source=source,
            user_id=user_name,
            title=prompt[:120],
            model=chosen_model,
            chat_id=chat_id,
            thread_id=thread_id,
        )
    else:
        db.touch_conversation(conversation_id, model=chosen_model)

    run = RUNS.get(conversation_id)
    if run is not None and run.turn.finished:
        if run.task is not None:
            await asyncio.wait({run.task})
        run = None

    conv_dir = ensure_conv_dirs(conversation_id)
    after = db.event_count(conversation_id)

    if run is not None:
        await run.turn.steer(prompt, images, user_event)
        return conversation_id, after, run, True

    db.append_event(conversation_id, user_event)
    turn = Turn(
        cfg=cfg,
        conversation_id=conversation_id,
        user_name=user_name,
        channel=source,
        model=chosen_model,
        prompt=prompt,
        images=images,
        conversation=conv_dir,
        resume=not is_new,
        enable_browser=enable_browser,
    )
    run = RUNS[conversation_id] = Run(turn)
    run.task = asyncio.create_task(_drive(conversation_id, run))
    run.task.add_done_callback(_log_failure)
    return conversation_id, after, run, False


async def collect_turn_output(conversation_id: str, after: int) -> tuple[str, list[Path], str | None]:
    """Wait for the running turn to finish. Returns its final answer (the SDK's result text, without the
    narration between tool calls), the files it added to out/, and the error if it failed."""
    out_dir = CONVERSATIONS_DIR / conversation_id / "out"
    before_files = {p.name for p in out_dir.iterdir() if p.is_file()} if out_dir.is_dir() else set()
    final_text = ""
    error: str | None = None
    seen = after

    while True:
        run = RUNS.get(conversation_id)
        changed = None if run is None else run.changed
        for ev in db.conversation_events(conversation_id, seen):
            seen += 1
            if ev["type"] == "error":
                error = ev["message"]
            elif ev["type"] == "result" and ev["interrupted"]:
                # A stop or steer ends the turn with an error_during_execution result; that is not a failure.
                continue
            elif ev["type"] == "result" and ev["is_error"]:
                # A failed API call has no errors list; its message is the result text.
                error = "; ".join(str(x) for x in ev["errors"]) if ev["errors"] else ev["result"]
            elif ev["type"] == "result":
                final_text = ev["result"]
        if changed is None:
            break
        await changed.wait()

    new_files = sorted(
        (p for p in out_dir.iterdir() if p.is_file() and p.name not in before_files),
        key=lambda p: p.stat().st_mtime,
    ) if out_dir.is_dir() else []

    return final_text, new_files, error
