import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from pris.core import brain, db, restart
from pris.core.agent import Turn
from pris.core.config import BRAIN_DIR, CHANNEL_AGENT, CONVERSATIONS_DIR, Config

log = logging.getLogger("pris.runtime")


class Run:
    task: asyncio.Task

    def __init__(self, turn: Turn) -> None:
        self.changed = asyncio.Event()
        self.turn = turn

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()


@dataclass(frozen=True)
class Started:
    conversation_id: str
    after: int  # events with seq > after belong to this message
    steered: bool  # True: injected into the turn already running in this conversation
    out_before: dict[str, int]  # out/ file name -> st_mtime_ns when the message was accepted


@dataclass(frozen=True)
class TurnOutput:
    text: str  # result text of the last result that was neither interrupted nor an error; "" if none
    files: list[Path]  # out/ files absent from out_before or with a changed mtime, oldest first
    error: str | None  # failure message; None = the turn did not fail
    interrupted: bool  # the last result seen was ended by a stop or by shutdown
    brain: list[dict]  # {"type": "brain", "commit", "files", "diff"} events from this turn
    notices: list[str]  # text of every {"type": "notice", "text": ...} event from this turn


RUNS: dict[str, Run] = {}


def ensure_conv_dirs(conversation_id: str) -> Path:
    conv = CONVERSATIONS_DIR / conversation_id
    for sub in ("uploads", "out", "work"):
        (conv / sub).mkdir(parents=True, exist_ok=True)
    return conv


def is_running(conversation_id: str) -> bool:
    """A turn is running until its last result is stored or it fails. The CLI is still closing for a moment after that."""
    run = RUNS.get(conversation_id)
    return run is not None and not run.turn.finished and run.turn.failed is None


def list_running_turns() -> list[dict]:
    """Returns active turns in RUNS where not finished and not failed."""
    out: list[dict] = []
    for conversation_id, run in RUNS.items():
        turn = run.turn
        if turn.finished or turn.failed is not None:
            continue
        out.append({
            "conversation_id": conversation_id,
            "source": turn.channel,
            "user_id": turn.user_name,
            "model": turn.profile.model,
            "effort": turn.profile.effort,
            "full_access": turn.full_access,
            "started_at": turn.started_at,
            "interrupting": turn.interrupting,
        })
    return out


async def stop_turn(conversation_id: str) -> bool:
    """Interrupts the running turn. False when there is none."""
    if not is_running(conversation_id):
        return False
    await RUNS[conversation_id].turn.stop()
    return True


def _log_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Turn crashed", exc_info=exc)


def _store_failure(conversation_id: str, run: Run, message: str) -> None:
    # Messages steered into the turn that it never took are part of the history too.
    for _, _, user_event in run.turn.pending:
        db.append_event(conversation_id, user_event)
    db.append_event(conversation_id, {"type": "error", "message": message})


async def _drive(conversation_id: str, run: Run, title: str) -> None:
    try:
        brain.commit_external(BRAIN_DIR)
        async with contextlib.aclosing(run.turn.events()) as events:
            async for event in events:
                db.append_event(conversation_id, event)
                if event["type"] == "result":
                    if run.turn.channel == "reflect":
                        reverted = brain.revert_disallowed(BRAIN_DIR, brain.is_reflect_allowed)
                        if reverted:
                            db.append_event(
                                conversation_id,
                                {"type": "notice", "text": f"reverted disallowed brain changes: {', '.join(reverted)}"},
                            )
                    committed = brain.commit_turn(BRAIN_DIR, run.turn.channel, run.turn.user_name, title)
                    if committed is not None:
                        db.append_event(conversation_id, committed.to_event())
                run.notify()
    except asyncio.CancelledError:
        if run.turn.channel == "reflect":
            reverted = brain.revert_disallowed(BRAIN_DIR, brain.is_reflect_allowed)
            if reverted and not run.turn.finished:
                db.append_event(
                    conversation_id,
                    {"type": "notice", "text": f"reverted disallowed brain changes: {', '.join(reverted)}"},
                )
        # Cancelled while the CLI closes after the last result: that turn is complete and has no failure.
        if not run.turn.finished:
            _store_failure(conversation_id, run, "interrupted by shutdown")
        raise
    except Exception as e:
        if run.turn.channel == "reflect":
            reverted = brain.revert_disallowed(BRAIN_DIR, brain.is_reflect_allowed)
            if reverted and not run.turn.finished:
                db.append_event(
                    conversation_id,
                    {"type": "notice", "text": f"reverted disallowed brain changes: {', '.join(reverted)}"},
                )
        # A teardown error after the last result must not write into a finished or already-undone conversation.
        if not run.turn.finished:
            _store_failure(conversation_id, run, f"{type(e).__name__}: {e}")
        raise
    finally:
        # Followers run only after this task ends, so they see the entry gone either way. Notifying first
        # wakes them even when the delete raises, which it does if two runs were registered under one id.
        run.notify()
        try:
            del RUNS[conversation_id]
        finally:
            db.mark_turn_done(conversation_id)
            restart.notify_changed()


async def start_or_steer(
    cfg: Config,
    conversation_id: str,
    *,
    source: str,
    user_name: str,
    full_access: bool,
    prompt: str,
    images: list[dict],
    user_event: dict,
    model: str | None,
    effort: str | None,
    title: str | None = None,
) -> Started:
    """Gives a message to the conversation: steers the turn running in it, or starts one. The caller chooses the
    id; a conversation that has no row yet is created here. model and effort override the channel's agent
    profile; None means this chat or job has no override. A steered message does not change the running turn's."""
    profile = cfg.agents[CHANNEL_AGENT[source]]
    if model is not None:
        profile = replace(profile, model=model)
    if effort is not None:
        profile = replace(profile, effort=effort)

    if db.get_conversation(conversation_id) is None:
        db.create_conversation(
            conversation_id,
            source=source,
            user_id=user_name,
            title=(user_event["text"] if title is None else title)[:120],
            model=profile.model,
        )
    else:
        db.touch_conversation(conversation_id, profile.model)

    # A finished or failing turn keeps its entry while the CLI closes. Never steer across access levels
    # or between different restricted users: a steered message shares the running CLI process, its tool
    # set, and its pris MCP server's PRIS_USER. RUNS is read again after each wait, and nothing below
    # awaits before the new run is registered, so of two compatible messages waiting here the second
    # steers the turn the first one started.
    while (run := RUNS.get(conversation_id)) is not None and (
        run.turn.finished
        or run.turn.failed is not None
        or run.turn.full_access != full_access
        or (not full_access and run.turn.user_name != user_name)
    ):
        await asyncio.wait({run.task})

    conv_dir = ensure_conv_dirs(conversation_id)
    out_before = {p.name: p.stat().st_mtime_ns for p in (conv_dir / "out").iterdir() if p.is_file()}
    after = db.event_count(conversation_id)
    # Stored only when wrapped differently from text so /retry can replay attachments, replies, or sender headers.
    stored_user = user_event if prompt == user_event["text"] else user_event | {"prompt": prompt}

    if run is not None:
        # The user event is stored when the agent takes the message.
        await run.turn.steer(prompt, images, stored_user)
        return Started(conversation_id, after, True, out_before)

    conv = db.get_conversation(conversation_id)
    db.append_event(conversation_id, stored_user)
    turn = Turn(
        cfg=cfg,
        conversation_id=conversation_id,
        session_id=conv["session_id"],
        resume_at=conv["resume_at"],
        user_name=user_name,
        full_access=full_access,
        channel=source,
        profile=profile,
        prompt=prompt,
        images=images,
        conversation=conv_dir,
    )
    run = RUNS[conversation_id] = Run(turn)
    db.mark_turn_running(conversation_id)
    run.task = asyncio.create_task(_drive(conversation_id, run, conv["title"]))
    run.task.add_done_callback(_log_failure)
    return Started(conversation_id, after, False, out_before)


async def follow(conversation_id: str, after: int, heartbeat: float | None = None) -> AsyncIterator[dict]:
    """Yields the stored events with seq > after as they arrive and ends after the last one of the running
    turn. With a heartbeat, yields {"type": "ping"} after that many seconds without an event."""
    seen = after
    while True:
        # Sampled before the read: an event stored after the read sets this signal, so it is not missed.
        # Keep waiting while a failing turn is still disconnecting so _drive's pending/error events are seen.
        run = RUNS.get(conversation_id)
        running = run is not None and not run.turn.finished
        changed = run.changed if running else None
        for event in db.conversation_events(conversation_id, seen):
            seen += 1
            yield event
        if not running:
            return
        try:
            await asyncio.wait_for(changed.wait(), heartbeat)
        except TimeoutError:
            yield {"type": "ping"}


async def collect_turn_output(started: Started, on_event: Callable[[dict], None] | None = None) -> TurnOutput:
    """Waits for the turn that took the message to end. on_event sees every event as it arrives; it is
    optional because only Telegram shows live progress."""
    text = ""
    error: str | None = None
    interrupted = False
    brain_events: list[dict] = []
    notices: list[str] = []
    async for event in follow(started.conversation_id, started.after):
        if on_event is not None:
            on_event(event)
        if event["type"] == "brain":
            brain_events.append(event)
            continue
        if event["type"] == "notice":
            notices.append(event["text"])
            continue
        if event["type"] == "error":
            error = event["message"]
        if event["type"] != "result":
            continue
        interrupted = event["interrupted"]
        if interrupted:
            # A stop or a steer ends the query with an error_during_execution result; that is not a failure.
            continue
        if not event["is_error"]:
            # ResultMessage.result is optional in the SDK (str | None).
            text = "" if event["result"] is None else event["result"]
            error = None
        else:
            text = ""
            # ResultMessage.errors (list[str] | None) and .result (str | None) are both optional in the SDK.
            if event["errors"]:
                error = "; ".join(event["errors"])
            elif event["result"]:
                error = event["result"]
            else:
                error = event["subtype"]

    before = started.out_before.items()
    out_dir = CONVERSATIONS_DIR / started.conversation_id / "out"
    files = sorted(
        (p for p in out_dir.iterdir() if p.is_file() and (p.name, p.stat().st_mtime_ns) not in before),
        key=lambda p: p.stat().st_mtime_ns,
    )
    return TurnOutput(text, files, error, interrupted, brain_events, notices)
