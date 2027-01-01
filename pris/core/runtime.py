import asyncio
import base64
import contextlib
import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from pris.core import brain, bridge, db, decision, naming, push, restart, skills, users, workflows
from pris.core.agent import (
    Turn,
    cli_session_exists,
    close_warm_client,
    close_warm_clients,
    fork_cli_session,
    rewritten_cli_reply,
    sent_prompt,
    side_query,
    suggestion,
)
from pris.core.config import (
    BRAIN_DIR,
    CONVERSATIONS_DIR,
    SKILL_EVAL_CHANNEL,
    Config,
    SubagentProfile,
    TurnProfile,
    accepted_efforts,
    load_config,
    load_prompt,
    model_efforts,
    snap_effort,
)
from pris.core.speculation import READ_ONLY_TOOLS
from pris.core.users import Actor

log = logging.getLogger("pris.runtime")

STOP_SOFT_TIMEOUT = 2.0
_QUESTION_WATCH_INTERVAL = 0.05
_TRACKED_FOREGROUND_TOOLS = frozenset({"Agent", "Bash", "Monitor"})
# Tools that block on a row another process changes (a user's answer): while one runs, the turn
# polls the conversation for the events those changes store, so followers see them at once.
_WATCHED_TOOLS = frozenset({"mcp__pris__ask_user"})
# Turns nobody waits for: cron jobs, reflection and skill evals. Only what they ask is notified, not their end.
_UNATTENDED_CHANNELS = frozenset({"cron", "reflect", SKILL_EVAL_CHANNEL})


class Run:
    task: asyncio.Task

    def __init__(self, turn: Turn) -> None:
        self.changed = asyncio.Event()
        self.turn = turn
        self.stop_requested: bool = False
        self.cancel_sent: bool = False
        # Whoever started the turn sends what it asks and answers to Telegram: no web notification.
        self.told_in_telegram: bool = False
        self.active_tasks: dict[str, dict] = {}
        self.last_tool: str | None = None  # the newest tool call of the main agent
        # How much of brain.accepted the snapshot its current stretch started from already has.
        self.brain_seen: int = len(brain.accepted)
        # For the rail's rows of subagents and workflow runs (_record_agents): the type each Agent call asked for, by
        # tool use; the task of each call; and the subagents whose model is not known yet.
        self.agent_types: dict[str, str] = {}
        self.agent_tasks: dict[str, str] = {}
        self.modelless: set[str] = set()
        # Live text deltas for a consumer that speaks the reply while it is generated. Never stored.
        self.delta_queues: list[asyncio.Queue] = []
        # User events of the messages steered in from the web chat, and what a stop found the turn had not taken.
        self.web_steered: list[dict] = []
        self.dropped: list[tuple[str, list[dict], dict]] = []
        # The delivery of the queued message that goes after this turn, and this turn's last event seq. Both are
        # set when the turn ends with such a message waiting: followers must not read into the next turn.
        self.next: asyncio.Task | None = None
        self.end: int | None = None

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()

    def cancel(self) -> None:
        """Terminates the CLI subprocess and cancels the turn task at most once so teardown finishes immediately."""
        if not self.cancel_sent:
            self.cancel_sent = True
            self.turn.terminate()
            self.task.cancel()


@dataclass(frozen=True)
class Started:
    conversation_id: str
    after: int  # events with seq > after belong to this message
    steered: bool  # True: injected into the turn already running in this conversation
    out_before: dict[str, int]  # out/ file name -> st_mtime_ns when the message was accepted
    # Of the turn that takes the message: a steered message runs on the running turn's model and effort.
    model: str
    effort: str


@dataclass(frozen=True)
class TurnOutput:
    text: str  # result text of the last result that was neither interrupted nor an error; "" if none
    files: list[Path]  # out/ files absent from out_before or with a changed mtime, oldest first
    error: str | None  # failure message; None = the turn did not fail
    interrupted: bool  # the last result seen was ended by a stop or by shutdown
    notices: list[str]  # text of every {"type": "notice", "text": ...} event from this turn


@dataclass(frozen=True)
class RewoundTurn:
    from_seq: int
    user_event: dict
    note: str
    is_first_turn: bool
    # The text of kept messages the next CLI session does not hold: none of them got an answer. "" when it holds them.
    unanswered: str


RUNS: dict[str, Run] = {}
# The /btw side questions being answered, each with the event that stops it. They are no turns: nothing in RUNS.
_SIDE: dict[asyncio.Task, asyncio.Event] = {}

# Shows the turn of a queued message on the channel it was written in, by channel. The web chat has none: its
# page follows the conversation itself.
queue_followers: dict[str, Callable[[dict, Started], Awaitable[None]]] = {}
# The queue's deliveries that have not started their turn yet, by conversation.
_starting: dict[str, asyncio.Task] = {}
# The running queue_followers, awaited at shutdown.
follower_tasks: set[asyncio.Task] = set()
_queues_closed = False


def running_activity(conversation_id: str) -> dict | None:
    """What the running turn of a conversation is doing, for a list of conversations: when it started and the tool
    its main agent called last. None while no turn runs (is_running)."""
    # One read of RUNS: the web app asks from a worker thread, and the turn can end in between.
    run = RUNS.get(conversation_id)
    if run is None or run.turn.finished or run.turn.failed is not None:
        return None
    return {"started_at": run.turn.started_at, "last_tool": run.last_tool}


def ensure_conv_dirs(conversation_id: str) -> Path:
    conv = CONVERSATIONS_DIR / conversation_id
    for sub in ("uploads", "out", "work", "tool-images"):
        (conv / sub).mkdir(parents=True, exist_ok=True)
    return conv


def is_running(conversation_id: str) -> bool:
    """A turn is running until its last result is stored or it fails. The CLI is still closing for a moment after that."""
    run = RUNS.get(conversation_id)
    return run is not None and not run.turn.finished and run.turn.failed is None


def subscribe_deltas(conversation_id: str) -> asyncio.Queue:
    """Queue of the running turn's {"type": "delta"} events; None marks the end of the turn. Call it right after
    start_or_steer, before awaiting anything else, so no delta is missed."""
    queue: asyncio.Queue = asyncio.Queue()
    RUNS[conversation_id].delta_queues.append(queue)
    return queue


def notify_conversation(conversation_id: str) -> None:
    """Wakes any followers waiting on events for conversation_id."""
    run = RUNS.get(conversation_id)
    if run is not None:
        run.notify()


def _task_kind(value: str | None) -> str:
    if value is None:
        return "task"
    low = value.lower()
    if value == "Agent" or "agent" in low or "teammate" in low:
        return "subagent"
    if value == "Bash" or "bash" in low or "shell" in low:
        return "shell"
    if value == "Monitor" or "monitor" in low:
        return "monitor"
    if "workflow" in low:
        return "workflow"
    return "task"


def _tool_description(name: str, tool_input: dict) -> str:
    # ToolUseBlock.input comes from the model and varies by tool (description, command, prompt).
    for key in ("description", "command", "prompt"):
        val = tool_input.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped.splitlines()[0].strip()[:120]
    return name


def _update_active_tasks(active: dict[str, dict], ev: dict) -> None:
    etype = ev["type"]
    if etype == "tool_use":
        agent = ev["agent"]
        if agent is None:
            name = ev["name"]
            if name in _TRACKED_FOREGROUND_TOOLS:
                tid = ev["id"]
                active[tid] = {
                    "id": tid,
                    "tool_use_id": tid,
                    "kind": _task_kind(name),
                    "description": _tool_description(name, ev["input"]),
                    "last_tool": None,
                    "status": "running",
                    "started_at": time.time(),
                    "workflow_name": None,
                    "agents": {},
                }
        else:
            for item in active.values():
                if item["tool_use_id"] == agent:
                    item["last_tool"] = ev["name"]
        return

    if etype == "tool_result":
        active.pop(ev["tool_use_id"], None)
        return

    if etype != "task":
        return

    phase = ev["phase"]
    task_id = ev["task_id"]
    tool_use_id = ev["tool_use_id"]
    if phase == "done":
        active.pop(task_id, None)
        if tool_use_id is not None:
            active.pop(tool_use_id, None)
        return

    if tool_use_id is not None and tool_use_id in active and tool_use_id != task_id:
        migrated = active.pop(tool_use_id)
        if task_id not in active:
            migrated["id"] = task_id
            active[task_id] = migrated

    if task_id not in active:
        # TaskUpdatedMessage delta patches may omit description or status.
        description = ev["description"]
        status = ev["status"]
        active[task_id] = {
            "id": task_id,
            "tool_use_id": tool_use_id,
            "kind": _task_kind(ev["task_type"]),
            "description": description if description is not None and description != "" else task_id,
            "last_tool": ev["last_tool"],
            "status": status if status is not None and status != "" else "running",
            "started_at": time.time(),
            # Of a workflow: the name in its script, and the state of each of its agents by its number.
            "workflow_name": ev["workflow_name"],
            "agents": {},
        }

    item = active[task_id]
    if tool_use_id is not None:
        item["tool_use_id"] = tool_use_id
    if ev["task_type"] is not None:
        item["kind"] = _task_kind(ev["task_type"])
    if ev["description"] is not None and ev["description"] != "":
        item["description"] = ev["description"]
    if ev["last_tool"] is not None:
        item["last_tool"] = ev["last_tool"]
    if ev["status"] is not None and ev["status"] != "":
        item["status"] = ev["status"]
    if ev["workflow_name"] is not None:
        item["workflow_name"] = ev["workflow_name"]
    if ev["workflow"] is not None:
        item["agents"].update((agent["index"], agent["state"]) for agent in ev["workflow"])


_AGENT_END = {"completed": "done", "failed": "failed"}  # any other end was a stop
_RUN_ID_RE = re.compile(r"\bRun ID: (wf_[A-Za-z0-9-]+)")


async def _record_agents(conversation_id: str, run: Run, ev: dict) -> None:
    """Keeps the subagents and workflow runs of the turn for the rail."""
    etype = ev["type"]
    if etype == "tool_use" and ev["name"] == "Agent" and "subagent_type" in ev["input"]:
        run.agent_types[ev["id"]] = ev["input"]["subagent_type"]
    elif etype == "tool_result" and ev["tool_use_id"] in run.agent_tasks:
        started = _RUN_ID_RE.search(ev["content"])
        if started is not None:
            db.update_agent(conversation_id, run.agent_tasks[ev["tool_use_id"]], run_id=started.group(1))
    if etype != "task":
        return
    task_id, call = ev["task_id"], ev["tool_use_id"]
    if ev["phase"] == "started":
        kind = _task_kind(ev["task_type"])
        if kind not in ("subagent", "workflow"):
            return
        label = ev["workflow_name"] if kind == "workflow" else ev["description"]
        db.start_agent(conversation_id, task_id, kind, label, run.agent_types.get(call))
        run.agent_tasks[call] = task_id
        if kind == "subagent":
            run.modelless.add(task_id)
        return
    if ev["workflow"] is not None:
        db.update_workflow_agents(conversation_id, task_id, ev["workflow"])
    if task_id in run.modelless:
        model = await asyncio.to_thread(workflows.subagent_model, task_id)
        if model is not None:
            db.update_agent(conversation_id, task_id, model=model)
            run.modelless.remove(task_id)
    if ev["phase"] == "done":
        db.end_agent(conversation_id, task_id, _AGENT_END.get(ev["status"], "stopped"))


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
            "user_id": turn.actor.user_id,
            "user_name": turn.actor.name,
            "model": turn.profile.model,
            "effort": turn.profile.effort,
            "started_at": turn.started_at,
            "interrupting": turn.interrupting or run.stop_requested,
            "active_tasks": [
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "description": item["description"],
                    "last_tool": item["last_tool"],
                    "status": item["status"],
                    "started_at": item["started_at"],
                    "workflow_name": item["workflow_name"],
                    # A call the CLI has not reported as a task is listed by its own id and cannot be stopped alone.
                    "stoppable": item["id"] != item["tool_use_id"],
                    # How many agents of a workflow are in each state; all 0 for any other task.
                    "agents": {
                        state: sum(s == state for s in item["agents"].values())
                        for state in ("running", "queued", "done", "failed")
                    },
                }
                for item in run.active_tasks.values()
            ],
        })
    return out


async def stop_turn(conversation_id: str) -> bool:
    """Interrupts the running turn, escalating to task cancellation if needed. False when there is none."""
    if not is_running(conversation_id):
        return False
    run = RUNS[conversation_id]
    if db.cancel_pending_questions_for_conversation(conversation_id):
        run.notify()
    bridge.cancel_for_conversation(conversation_id)
    already_stopping = run.stop_requested
    run.stop_requested = True
    if already_stopping:
        run.cancel()
        await asyncio.wait({run.task}, timeout=2.0)
        return True
    # stop() empties it; _hold_untaken gets what was there.
    run.dropped = list(run.turn.pending)
    try:
        await asyncio.wait_for(run.turn.stop(), timeout=1.0)
    except Exception as e:
        log.warning("Turn %s soft stop failed (%s: %s); cancelling task", conversation_id, type(e).__name__, e)
        run.cancel()
        await asyncio.wait({run.task}, timeout=2.0)
        return True
    await asyncio.wait({run.task}, timeout=STOP_SOFT_TIMEOUT)
    if not run.turn.finished and not run.task.done() and not run.cancel_sent:
        log.warning("Turn %s did not finish within %.1fs after interrupt; cancelling task", conversation_id, STOP_SOFT_TIMEOUT)
        run.cancel()
        await asyncio.wait({run.task}, timeout=2.0)
    return True


async def stop_task(conversation_id: str, task_id: str) -> bool:
    """Stops one task of the running turn, which goes on. False when it is not running."""
    if not is_running(conversation_id) or task_id not in RUNS[conversation_id].active_tasks:
        return False
    await RUNS[conversation_id].turn.stop_task(task_id)
    return True


async def background_task(conversation_id: str, task_id: str) -> bool:
    """Lets the running turn go on while the task it waits on runs. False when the turn does not wait on it."""
    if not is_running(conversation_id) or task_id not in RUNS[conversation_id].active_tasks:
        return False
    run = RUNS[conversation_id]
    return await run.turn.background_task(run.active_tasks[task_id]["tool_use_id"])


def message_view(user_event: dict) -> dict:
    """A waiting message as the web chat lists it and takes it back."""
    view = {k: user_event[k] for k in ("text", "images", "files")}
    # Only a message of the web composer numbers its images.
    if "image_numbers" in user_event:
        view["image_numbers"] = user_event["image_numbers"]
    return view


def queue_view(conversation_id: str) -> list[dict]:
    """What waits in the conversation, as the web chat lists it."""
    return [
        {"id": q["id"], "held": q["held"]} | message_view(q["user_event"])
        for q in db.queued_messages(conversation_id)
    ]


def label_images(prompt: str, user_event: dict) -> str:
    """The prompt of a web message, naming its images by the tokens the composer wrote into the text for them."""
    if "image_numbers" not in user_event:
        return prompt
    labels = ", ".join(f"[Image #{n}]" for n in user_event["image_numbers"])
    return load_prompt("attached-images", text=prompt, labels=labels)


def is_starting(conversation_id: str) -> bool:
    """True while the turn of a queued message is on its way."""
    return conversation_id in _starting


def queue_waits(conversation_id: str) -> bool:
    """True when a message queued now has something to wait for: a running turn, or a message queued before it."""
    return is_running(conversation_id) or db.next_queued(conversation_id) is not None


def enqueue(
    conversation_id: str, *, source: str, actor: Actor, chat_key: str, own_chat: bool, prompt: str, user_event: dict
) -> None:
    """Queues a message for when the running turn ends; with no turn running it goes at once."""
    stored = user_event if prompt == user_event["text"] else user_event | {"prompt": prompt}
    db.add_queued(
        conversation_id,
        user_id=actor.user_id,
        source=source,
        chat_key=chat_key,
        own_chat=own_chat,
        prompt=prompt,
        user_event=stored,
    )
    notify_conversation(conversation_id)
    if not is_running(conversation_id):
        deliver_queue(conversation_id)


async def send_queued(queued: dict, *, send_now: bool) -> Started | None:
    """Gives a queued message to its conversation. send_now: like any message, it steers a running turn; else it
    waits for the turn to end and starts its own. None: it was removed or held meanwhile and stays unsent."""
    cfg = load_config()
    conversation_id = queued["conversation_id"]
    user_event = queued["user_event"] | {"at": time.time()}
    st = db.get_chat_state(queued["chat_key"])
    model = None if st is None else st["model"]
    effort = None if st is None else st["effort"]
    if not is_running(conversation_id):
        # Attachments sent with no words have only the prompt to go by.
        message = user_event["text"] if user_event["text"] else queued["prompt"]
        effort = await decision.turn_effort(
            cfg, queued["source"], conversation_id, message, model=model, effort=effort
        )
    started = await start_or_steer(
        cfg,
        conversation_id,
        source=queued["source"],
        actor=users.actor_for_id(queued["user_id"]),
        own_chat=queued["own_chat"],
        prompt=queued["prompt"],
        images=load_event_images(conversation_id, user_event["images"]),
        user_event=user_event,
        model=model,
        effort=effort,
        queued_id=queued["id"],
        send_now=send_now,
    )
    if started is None:
        return None
    notify_conversation(conversation_id)
    if queued["source"] != "web":
        task = asyncio.create_task(queue_followers[queued["source"]](queued, started))
        follower_tasks.add(task)
        task.add_done_callback(follower_tasks.discard)
        task.add_done_callback(_log_failure)
    return started


async def _start_queued(conversation_id: str) -> Run | None:
    try:
        while not _queues_closed and (queued := db.next_queued(conversation_id)) is not None:
            if await send_queued(queued, send_now=False) is not None:
                return RUNS[conversation_id]
        return None
    except Exception:
        # Nothing would try again before the next turn: held, the messages say that they are not on their way.
        db.hold_queue(conversation_id)
        raise
    finally:
        del _starting[conversation_id]


def deliver_queue(conversation_id: str) -> asyncio.Task | None:
    """Starts the turn of the oldest waiting message, in the background. The task gives that turn's Run, or None
    when nothing was sent. None instead of a task: nothing is due."""
    if conversation_id in _starting:
        return _starting[conversation_id]
    if _queues_closed or db.next_queued(conversation_id) is None:
        return None
    # A turn that asked for a restart goes on after it (its continuation): what was queued goes after that.
    request = restart.load_request()
    if request is not None and request.conversation_id == conversation_id:
        return None
    task = _starting[conversation_id] = asyncio.create_task(_start_queued(conversation_id))
    task.add_done_callback(_log_failure)
    return task


def resume_queues(skip: str | None) -> None:
    """At startup: sends what a restart left waiting. skip: the conversation a continuation goes to first."""
    for conversation_id in db.queued_conversations():
        if conversation_id != skip:
            deliver_queue(conversation_id)


def close_queues() -> None:
    """At shutdown: what waits stays in the table, for the next process."""
    global _queues_closed
    _queues_closed = True


async def stop_and_wait(conversation_id: str) -> None:
    """Stops any running turn in conversation_id and waits until teardown removes it from RUNS."""
    # The caller rewrites the history: no queued message may start a turn under it. Its own message releases them.
    db.hold_queue(conversation_id)
    while (run := RUNS.get(conversation_id)) is not None:
        if not run.turn.finished and run.turn.failed is None:
            await stop_turn(conversation_id)
        if not run.task.done():
            await asyncio.wait({run.task})
    # Yield once so followers of the stopped run observe its end before callers modify stored events.
    await asyncio.sleep(0)


def _locate_rewind(conversation_id: str, user_seq: int | None) -> tuple[dict, list[tuple[int, dict]], int]:
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise KeyError(conversation_id)
    rows = db.conversation_events_with_seq(conversation_id)
    target_idx: int | None = None
    if user_seq is None:
        for idx in range(len(rows) - 1, -1, -1):
            if rows[idx][1]["type"] == "user":
                target_idx = idx
                break
        if target_idx is None:
            raise ValueError("nothing to rewind")
    else:
        for idx, (seq, ev) in enumerate(rows):
            if seq == user_seq:
                if ev["type"] != "user":
                    raise ValueError(f"event {user_seq} is not a user message")
                target_idx = idx
                break
        if target_idx is None:
            raise KeyError(f"user event {user_seq} not found")

    return conv, rows, target_idx


def check_rewind(conversation_id: str, user_seq: int | None = None) -> bool:
    """Raises KeyError/ValueError unless conversation_id can be rewound to user_seq (or its last user event).
    Returns True when rewinding removes turn 1 (leaving no earlier turn)."""
    _, _, target_idx = _locate_rewind(conversation_id, user_seq)
    return target_idx == 0


def rewind_conversation(conversation_id: str, user_seq: int | None = None) -> RewoundTurn:
    """Removes the targeted user event and everything after it, rewinding the CLI session to before it.
    What the removed turns did (brain edits included) stays done. Raises RuntimeError if a turn is still running."""
    run = RUNS.get(conversation_id)
    if run is not None and not run.turn.finished:
        raise RuntimeError("cannot rewind while a turn is running")
    conv, rows, target_idx = _locate_rewind(conversation_id, user_seq)
    kept = rows[:target_idx]
    tail = rows[target_idx:]
    from_seq, undone_user = rows[target_idx]

    answered = [ev["msg_id"] for _, ev in kept if "msg_id" in ev and ev["msg_id"] is not None]
    unanswered = ""
    if answered:
        new_session_id = conv["session_id"]
        new_resume_at: str | None = answered[-1]
    else:
        # No kept exchange to resume at (turn 1 is removed, or what stays was stopped or failed before the model said
        # anything): rotate session_id so the next turn starts a fresh CLI session, and tell it what was asked.
        new_session_id = str(uuid.uuid4())
        new_resume_at = None
        unanswered = "\n\n".join(ev["text"] for _, ev in kept if ev["type"] == "user")

    side_effects: list[str] = []
    removed_turns = 0
    for _, ev in tail:
        if ev["type"] == "user":
            removed_turns += 1
        elif ev["type"] == "tool_use" and ev["name"] not in READ_ONLY_TOOLS and ev["name"] not in side_effects:
            side_effects.append(ev["name"])

    db.delete_events_from(conversation_id, from_seq)
    db.set_conversation_session(conversation_id, new_session_id, resume_at=new_resume_at)
    if not kept:
        # Turn 1 is gone: the fresh CLI session picks its own effort and model again.
        db.clear_conversation_effort(conversation_id)
        db.clear_conversation_model(conversation_id)

    turns_word = "turns" if removed_turns > 1 else "turn"
    note = f"note: what the removed {turns_word} did was not undone ({', '.join(side_effects)})" if side_effects else ""
    return RewoundTurn(
        from_seq=from_seq, user_event=undone_user, note=note, is_first_turn=not kept, unanswered=unanswered
    )


class RecoveryConflict(Exception):
    pass


@dataclass(frozen=True)
class Recovery:
    stop_seq: int
    user_at: float  # edits reuse the seq of the replaced message
    undo_seq: int | None = None

    def check(self, conversation_id: str) -> list[dict]:
        events = db.conversation_events(conversation_id)
        messages = [i for i, ev in enumerate(events) if ev["type"] == "user"]
        if not messages or events[messages[-1]]["at"] != self.user_at or is_starting(conversation_id):
            raise RecoveryConflict("The conversation changed. Reload it before continuing.")
        if self.undo_seq is not None:
            i = messages.pop()
            if not messages or i + 1 != self.undo_seq or not events[i].get("steered"):
                raise RecoveryConflict("Only the last interruption can be undone.")
            events = events[:i]
        elif is_running(conversation_id):
            raise RecoveryConflict("The conversation is already running.")
        kept = events[messages[-1]:]
        if not messages[-1] + 1 < self.stop_seq <= len(events):
            raise RecoveryConflict("That turn is no longer the stopped turn.")
        stop = events[self.stop_seq - 1]
        if stop["type"] != "result" or not stop["interrupted"] or stop.get("continued"):
            raise RecoveryConflict("That turn is not stopped.")
        return kept

    async def prepare(self, conversation_id: str, prompt: str) -> tuple[str, list[dict]]:
        kept = self.check(conversation_id)
        if conversation_id in RUNS:
            await stop_and_wait(conversation_id)
            kept = self.check(conversation_id)
            if conversation_id in RUNS:
                raise RecoveryConflict("Another turn started while stopping the last one.")
        images = []
        # Before the first saved step a rewind has no checkpoint containing the request itself.
        if not any("msg_id" in ev for ev in kept):
            original = kept[0]
            prompt = original.get("prompt", original["text"])
            images = load_event_images(conversation_id, original["images"])
        if self.undo_seq is not None:
            rewind_conversation(conversation_id, self.undo_seq)
        db.mark_continued(conversation_id, self.stop_seq)
        return prompt, images


def full_prompt(conversation_id: str, seq: int) -> dict:
    """Everything the model was given with the user message stored as event `seq`: "message" as it was sent, and
    "sent" with the rest (agent.sent_prompt), None when the CLI's transcript does not have it (nothing answered the
    message yet, or the transcript was deleted). KeyError when the event is not a user message."""
    events = db.conversation_events_with_seq(conversation_id, seq - 1)
    if not events or events[0][0] != seq or events[0][1]["type"] != "user":
        raise KeyError(f"no user message {seq} in conversation {conversation_id}")
    user_event = events[0][1]
    # "prompt" is stored only when it differs from the text.
    message = user_event["prompt"] if "prompt" in user_event else user_event["text"]
    session_id = db.get_conversation(conversation_id)["session_id"]
    sent = None
    for _, event in events[1:]:
        if event["type"] in ("result", "error"):
            break
        if event["type"] in ("text", "thinking", "tool_use") and event["agent"] is None and "msg_id" in event:
            sent = sent_prompt(session_id, event["msg_id"], message)
            break
    return {"message": message, "sent": sent}


async def edit_answer(conversation_id: str, seq: int, text: str) -> None:
    """Rewrites one of the assistant's answers in place, in the stored events and in the CLI session, so the model
    reads the new text from then on. Raises KeyError for an unknown event, ValueError for one that is no answer and
    RuntimeError while a turn runs or when the session is not as expected. Nothing is changed then."""
    while True:
        if is_running(conversation_id):
            raise RuntimeError("cannot edit while a turn is running")
        run = RUNS.get(conversation_id)
        if run is not None:
            # The turn has answered and its CLI is still closing.
            await asyncio.wait({run.task})
        elif not await close_warm_client(conversation_id):
            break
    # No await from here on: no turn can start between these checks and the writes.
    events = dict(db.conversation_events_with_seq(conversation_id))
    if seq not in events:
        raise KeyError(f"event {seq} not found")
    event = events[seq]
    # Without a msg_id (a /fork of a message the CLI had not saved yet) there is nothing to find in the session.
    if event["type"] != "text" or event["agent"] is not None or "msg_id" not in event:
        raise ValueError(f"event {seq} is not an answer that can be edited")
    # A message with several text blocks is stored as one event each.
    blocks = [n for n, ev in events.items() if ev["type"] == "text" and "msg_id" in ev and ev["msg_id"] == event["msg_id"]]
    session_id = db.get_conversation(conversation_id)["session_id"]
    try:
        with rewritten_cli_reply(session_id, event["msg_id"], [events[n]["text"] for n in blocks], blocks.index(seq), text):
            db.replace_answer_text(conversation_id, seq, text)
    except RuntimeError:
        log.exception("Answer %s of conversation %s was not rewritten", seq, conversation_id)
        raise


async def fork_conversation(conversation_id: str, *, source: str, actor: Actor, prompt: str, rename: bool) -> str:
    """/fork: copies the conversation as it is now into a new one of `actor`'s, with its own events, files and CLI
    session, and returns its id. A turn running in the original goes on there; the copy gets what that turn has
    stored so far and is idle. The caller sends `prompt` to the copy; here it only names it. rename: the naming
    model may retitle the copy. Raises ValueError, saying why, when there is nothing to fork."""
    conv = db.get_conversation(conversation_id)
    if conv is None or not any(ev["type"] == "user" for ev in db.conversation_events(conversation_id)):
        raise ValueError("nothing to fork yet: send a message first")
    # Not written before the first turn reaches the CLI, and the CLI deletes old ones.
    if not cli_session_exists(conv["session_id"]):
        raise ValueError("cannot fork: this conversation has no saved session")
    fork_id = str(uuid.uuid4())
    # In a thread: a turn's scratch files can be large.
    await asyncio.to_thread(
        shutil.copytree, CONVERSATIONS_DIR / conversation_id, CONVERSATIONS_DIR / fork_id, symlinks=True
    )
    # No await from here on: the events copied are those of one moment, and so is whether a turn runs.
    conv = db.get_conversation(conversation_id)
    events = db.conversation_events(conversation_id)
    # The copy names its own files, in stored prompts, tool calls and the CLI's history alike.
    moved = {
        f"{CONVERSATIONS_DIR.name}/{conversation_id}": f"{CONVERSATIONS_DIR.name}/{fork_id}",
        f"api/files/{conversation_id}/": f"api/files/{fork_id}/",
    }
    session_id, uuids = fork_cli_session(conv["session_id"], conv["resume_at"], moved)

    def copied(stored: str) -> str:
        for old, new in moved.items():
            stored = stored.replace(old, new)
        ev = json.loads(stored)
        if "msg_id" in ev:
            # A message the CLI had not written yet is in no session of the copy's: it is no point to rewind to.
            if ev["msg_id"] in uuids:
                ev["msg_id"] = uuids[ev["msg_id"]]
            else:
                del ev["msg_id"]
        # The CLI counts the copy's cost from zero, not from what the original had reached.
        if ev["type"] == "result":
            ev["total_cost_usd"] = None
        return json.dumps(ev)

    # Marked in front: the conversation list cuts a long title at its end.
    origin = conv["title"].removeprefix("Fork: ")
    if len(origin) > 64:
        origin = f"{origin[:64]}..."
    title = f"Fork: {origin} [{' '.join(prompt.split())}]" if prompt else f"Fork: {origin}"
    db.copy_conversation(
        conversation_id, fork_id, source=source, user_id=actor.user_id,
        title=title[:120], session_id=session_id, rewrite=copied,
    )
    if rename:
        db.start_titling(fork_id)
    note = f'Forked from "{origin}".'
    if is_running(conversation_id):
        # The turn is cut here: its questions are answered in the original only, and it gets an end.
        answered = {ev["id"] for ev in events if ev["type"] == "question_answered"}
        for ev in events:
            if ev["type"] == "question" and ev["id"] not in answered:
                db.append_event(
                    fork_id, {"type": "question_answered", "id": ev["id"], "answer": None, "status": "cancelled"}
                )
        db.append_event(fork_id, {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "errors": None,
            "result": "",
            "duration_ms": int((time.time() - RUNS[conversation_id].turn.started_at) * 1000),
            "num_turns": 0,
            "usage": None,
            "total_cost_usd": None,
            "interrupted": False,
            "waiting": False,
        })
        note += " Its turn was still running and goes on there."
    db.append_event(fork_id, {"type": "notice", "text": note})
    return fork_id


def wrap_carried(prompt: str, user_event: dict) -> str:
    """The prompt built anew for a user event, with what its text does not say: that it runs in a /fork, any /btw
    side chat carried into that fork, and the earlier messages a fresh CLI session does not hold (see
    RewoundTurn.unanswered)."""
    if "btw" in user_event:
        earlier = "\n\n".join(
            load_prompt("btw-earlier", question=e["question"], answer=e["answer"]) for e in user_event["btw"]
        )
        prompt = load_prompt("fork-btw", earlier=earlier, text=prompt)
    if "fork" in user_event:
        prompt = load_prompt("fork", text=prompt)
    if "unanswered" in user_event:
        prompt = load_prompt("unanswered", earlier=user_event["unanswered"], text=prompt)
    return prompt


def load_event_images(conversation_id: str, image_names: list[str]) -> list[dict]:
    """Reads stored upload images back into base64 payloads for retrying or editing a turn."""
    uploads_dir = CONVERSATIONS_DIR / conversation_id / "uploads"
    images: list[dict] = []
    for name in image_names:
        path = uploads_dir / name
        media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        images.append({
            "media_type": media_type,
            "data": base64.b64encode(path.read_bytes()).decode("ascii"),
        })
    return images


def _record_usage(
    conversation_id: str, run: Run, usage: dict, cost: float | None, prev_cost: float | None
) -> None:
    # ResultMessage.usage is per-result (not cumulative), while total_cost_usd accumulates across the whole
    # CLI session (including across --resume processes and restarts), so only cost is differenced.
    def count(key: str) -> int:
        # The API omits the cache counters when caching is unused.
        return usage[key] if key in usage else 0

    if cost is None:
        delta_cost = None
    elif prev_cost is not None and cost >= prev_cost:
        delta_cost = cost - prev_cost
    else:
        delta_cost = cost

    db.insert_usage(
        conversation_id,
        run.turn.channel,
        run.turn.actor.user_id,
        run.turn.profile.model,
        count("input_tokens"),
        count("output_tokens"),
        count("cache_read_input_tokens"),
        count("cache_creation_input_tokens"),
        delta_cost,
    )


def _notify_result(conversation_id: str, run: Run, event: dict) -> None:
    """A web notification for a result that ends the turn."""
    # No end: a stop or a steer, an answer given while a background task runs, or a steered message still to be taken.
    if event["interrupted"] or event["waiting"] or run.turn.pending:
        return
    if run.told_in_telegram or run.turn.channel in _UNATTENDED_CHANNELS:
        return
    if event["is_error"]:
        # ResultMessage.errors and .result are both optional in the SDK.
        detail = "; ".join(event["errors"]) if event["errors"] else (event["result"] or event["subtype"])
        push.notify(conversation_id, f"Turn failed: {push.one_line(detail)}")
        return
    line = "" if event["result"] is None else push.one_line(event["result"])
    push.notify(conversation_id, f"Done: {line}" if line else "Done")


def _log_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Turn crashed", exc_info=exc)


def _hold_untaken(conversation_id: str, run: Run) -> None:
    """A stopped turn drops what was steered into it and not taken yet. The web chat emptied its composer of it, so
    it waits like any message a stop holds. Telegram still shows what was typed there."""
    # pending too: a message steered in while the turn was starting reaches it after the stop.
    untaken = [
        (prompt, user_event) for prompt, _, user_event in run.dropped + run.turn.pending
        if any(user_event is typed for typed in run.web_steered)
    ]
    for prompt, user_event in untaken:
        db.add_queued(
            conversation_id, user_id=run.turn.actor.user_id, source="web", chat_key=f"web:{run.turn.actor.user_id}",
            own_chat=run.turn.own_chat, prompt=prompt, user_event=user_event,
        )
    if untaken:
        run.dropped, run.web_steered = [], []
        db.hold_queue(conversation_id)


def _store_failure(conversation_id: str, run: Run, message: str) -> None:
    # Messages steered into the turn that it never took are part of the history too.
    for _, _, user_event in run.turn.pending:
        db.append_event(conversation_id, user_event)
    db.mark_unread(conversation_id, db.append_event(conversation_id, {"type": "error", "message": message}))


def _turn_may_change(turn: Turn, rel_path: str) -> bool:
    # A person's turn may change every brain path. Reflection is not a person: it has its own list of paths.
    # A skill eval turn is a test run: it may change nothing.
    if turn.channel == SKILL_EVAL_CHANNEL:
        return False
    return turn.channel != "reflect" or brain.is_reflect_allowed(rel_path)


def _settle_brain(conversation_id: str, run: Run, before: str, head_before: str) -> str:
    """Ends a stretch of a turn: puts back the brain changes no running turn may make, stores what the stretch
    changed as a brain event, and reports a commit made behind the harness's back. Nothing is committed: the
    changes wait in the admin inbox. Returns the snapshot the next stretch starts from. All turns share one
    working tree, so a path is kept when any turn still running may change it; that turn's own end checks again.
    What another turn or an admin finished changing during the stretch (brain.accepted) is kept as it was then."""
    def is_allowed(rel: str) -> bool:
        return any(_turn_may_change(r.turn, rel) for r in RUNS.values() if r is run or not r.turn.finished)

    with brain.lock:
        now = brain.snapshot(BRAIN_DIR)
        accepted = {rel: tree for tree, files in brain.accepted[run.brain_seen:] for rel in files}
        reverted: list[str] = []
        for tree in dict.fromkeys((before, *accepted.values())):
            changed = brain.changes_between(BRAIN_DIR, tree, now)
            files = () if changed is None else changed.files
            wrong = [rel for rel in files if accepted.get(rel, before) == tree and not is_allowed(rel)]
            brain.restore(BRAIN_DIR, tree, wrong)
            reverted += wrong
        after = brain.snapshot(BRAIN_DIR)
        kept = brain.changes_between(BRAIN_DIR, before, after)
        own = () if kept is None else tuple(rel for rel in kept.files if _turn_may_change(run.turn, rel))
        if own:
            brain.accepted.append((after, own))
        run.brain_seen = len(brain.accepted)
        head_now = brain.head(BRAIN_DIR)
    skills.sync_workspace_skills()
    if not run.turn.finished:
        if reverted:
            db.append_event(conversation_id, {"type": "notice", "text": f"reverted disallowed brain changes: {', '.join(reverted)}"})
        if kept is not None:
            db.append_event(conversation_id, kept.to_event())
        # The admin panel commits while turns run; any other new commit was made by a tool call.
        if head_now != head_before and head_now != brain.own_head:
            log.error("Brain HEAD moved during turn %s: %s -> %s", conversation_id, head_before, head_now)
            db.append_event(conversation_id, {"type": "notice", "text": f"brain was committed outside the harness: {head_before[:7]} -> {head_now[:7]}"})
    return after


def _out_snapshot(out_dir: Path) -> dict[str, int]:
    return {p.name: p.stat().st_mtime_ns for p in out_dir.iterdir() if p.is_file()}


async def _drive(conversation_id: str, run: Run) -> None:
    active_ask_user: set[str] = set()
    notified_ask_user: set[str] = set()
    question_watcher: asyncio.Task | None = None

    async def _watch_questions(start_seq: int) -> None:
        last_seq = start_seq
        while active_ask_user and not run.turn.finished and not run.stop_requested:
            new_events = db.conversation_events(conversation_id, last_seq)
            if new_events:
                last_seq += len(new_events)
                if any(ev["type"] in ("question", "question_answered") for ev in new_events):
                    run.notify()
            # One notification per ask_user call, however many questions it asks. Read from the table, not from
            # new_events: the tool server can store the question before this watcher starts.
            if not run.told_in_telegram and not active_ask_user <= notified_ask_user:
                question = db.active_pending_question(conversation_id)
                if question is not None:
                    notified_ask_user.update(active_ask_user)
                    more = sum(q["conversation_id"] == conversation_id for q in db.list_pending_questions()) - 1
                    suffix = f" (+{more} more)" if more else ""
                    push.notify(conversation_id, f"Question: {push.one_line(question['question'])}{suffix}")
            await asyncio.sleep(_QUESTION_WATCH_INTERVAL)

    with brain.lock:
        before = brain.snapshot(BRAIN_DIR)
        run.brain_seen = len(brain.accepted)
    head_before = brain.head(BRAIN_DIR)
    out_dir = run.turn.conversation / "out"
    out_seen = _out_snapshot(out_dir)
    try:
        async with contextlib.aclosing(run.turn.events()) as events:
            async for event in events:
                if event["type"] == "delta":
                    for queue in run.delta_queues:
                        queue.put_nowait(event)
                    continue
                _update_active_tasks(run.active_tasks, event)
                await _record_agents(conversation_id, run, event)
                etype = event["type"]
                if etype == "tool_use" and event["agent"] is None:
                    run.last_tool = event["name"]
                prev_cost = db.last_result_cost(conversation_id) if etype == "result" else None
                if etype == "result":
                    # Files written or changed in out/ since the last answer are delivered with this one.
                    out_now = _out_snapshot(out_dir)
                    new_files = sorted((n for n in out_now.items() if n not in out_seen.items()), key=lambda n: n[1])
                    out_seen = out_now
                    if new_files:
                        db.append_event(conversation_id, {"type": "out_files", "files": [n for n, _ in new_files]})
                if etype == "text" and event["agent"] is None:
                    event["at"] = time.time()
                if etype == "user" and any(event is typed for typed in run.web_steered):
                    event["steered"] = True
                seq = db.append_event(conversation_id, event)
                # Before the followers hear of the result: they read the queue then.
                if etype == "result" and run.stop_requested:
                    _hold_untaken(conversation_id, run)
                if etype == "tool_use" and event["name"] in _WATCHED_TOOLS:
                    active_ask_user.add(event["id"])
                    if question_watcher is None or question_watcher.done():
                        if question_watcher is not None and not question_watcher.cancelled():
                            exc = question_watcher.exception()
                            if exc is not None:
                                raise exc
                        question_watcher = asyncio.create_task(_watch_questions(db.event_count(conversation_id)))
                elif etype == "tool_result" and event["tool_use_id"] in active_ask_user:
                    active_ask_user.discard(event["tool_use_id"])
                    if not active_ask_user and question_watcher is not None:
                        if not question_watcher.done():
                            question_watcher.cancel()
                        try:
                            await question_watcher
                        except asyncio.CancelledError:
                            pass
                        question_watcher = None
                elif etype == "result":
                    # A stopped turn brought no answer, and whoever stopped it was there.
                    if not event["interrupted"]:
                        db.mark_unread(conversation_id, seq)
                    usage = event["usage"]
                    # None on a synthetic interrupted result (stopped before the CLI answered): nothing was spent.
                    if usage is not None:
                        _record_usage(conversation_id, run, usage, event["total_cost_usd"], prev_cost)
                    before = _settle_brain(conversation_id, run, before, head_before)
                    head_before = brain.head(BRAIN_DIR)
                    _notify_result(conversation_id, run, event)
                run.notify()
    except asyncio.CancelledError:
        _settle_brain(conversation_id, run, before, head_before)
        if not run.turn.finished and run.stop_requested:
            db.append_event(
                conversation_id,
                {
                    "type": "result",
                    "subtype": "interrupted",
                    "is_error": False,
                    "errors": None,
                    "result": "",
                    "duration_ms": int((time.time() - run.turn.started_at) * 1000),
                    "num_turns": 0,
                    "usage": None,
                    "total_cost_usd": None,
                    "interrupted": True,
                    "waiting": False,
                },
            )
            run.turn.finished = True
            return
        # Cancelled while the CLI closes after the last result: that turn is complete and has no failure.
        if not run.turn.finished:
            _store_failure(conversation_id, run, "interrupted by shutdown")
        raise
    except Exception as e:
        _settle_brain(conversation_id, run, before, head_before)
        # A teardown error after the last result must not write into a finished or already-undone conversation.
        if not run.turn.finished:
            _store_failure(conversation_id, run, f"{type(e).__name__}: {e}")
            if not (run.stop_requested or run.told_in_telegram or run.turn.channel in _UNATTENDED_CHANNELS):
                push.notify(conversation_id, f"Turn failed: {push.one_line(f'{type(e).__name__}: {e}')}")
        raise
    finally:
        try:
            if question_watcher is not None:
                if not question_watcher.done():
                    question_watcher.cancel()
                try:
                    await question_watcher
                except asyncio.CancelledError:
                    pass
                question_watcher = None
            active_ask_user.clear()
        finally:
            run.active_tasks.clear()
            db.stop_agents(conversation_id)
            for queue in run.delta_queues:
                queue.put_nowait(None)
            db.cancel_pending_questions_for_conversation(conversation_id)
            bridge.cancel_for_conversation(conversation_id)
            # A stopped turn that was cancelled or failed had no result to do this at.
            if run.stop_requested:
                _hold_untaken(conversation_id, run)
            # Followers run only after this task ends, so they see the entry gone either way. Notifying first
            # wakes them even when the delete raises, which it does if two runs were registered under one id.
            run.notify()
            try:
                del RUNS[conversation_id]
            finally:
                db.mark_turn_done(conversation_id)
                restart.notify_changed()
                # A stop holds the queue: the person stopped the turn, so what goes next is theirs to say.
                if run.stop_requested:
                    db.hold_queue(conversation_id)
                else:
                    run.next = deliver_queue(conversation_id)
                    if run.next is not None:
                        run.end = db.event_count(conversation_id)


async def start_or_steer(
    cfg: Config,
    conversation_id: str,
    *,
    source: str,
    actor: Actor,
    prompt: str,
    images: list[dict],
    user_event: dict | Recovery,
    model: str | None,
    effort: str | None,
    title: str | None = None,
    exclude_skills: tuple[str, ...] = (),
    own_chat: bool = False,
    queued_id: int | None = None,
    send_now: bool = False,
    told_in_telegram: bool = False,
) -> Started | None:
    """Gives a message to the conversation: steers the turn running in it, or starts one. The caller chooses the
    id; a conversation that has no row yet is created here. The turn runs on the roles its channel (`source`)
    picks; model and effort override the main agent's, None meaning this chat or job has no override.
    A Recovery continues the stopped message after checking and stopping any steer, without storing a new message.
    Each runs its effort snapped to the efforts its model accepts. A steered message does not change the running turn's.
    exclude_skills: skills the turn does not load (a skill eval's run without the skill).
    own_chat: the message was typed where only its author reads the answer (the web chat, a private Telegram chat).
    Private MCP servers need it, so a caller that does not say it gets none of them.
    queued_id: the message comes off the queue (send_queued). Without send_now it never steers and waits for any
    running turn; None is returned when it was removed or held during the wait.
    told_in_telegram: the caller sends the turn's answer to Telegram, so no web notification follows it. A turn of
    the telegram channel is one without saying so."""
    channel = cfg.channels[source]
    role = cfg.models[channel.main.role]
    profile = TurnProfile(
        model=role.model,
        effort=channel.main.effort,
        subagent=SubagentProfile(
            model=cfg.models[channel.subagent.role].model,
            effort=channel.subagent.effort,
        ),
        sampling=role.sampling,
        exclude_skills=(*channel.hide_skills, *exclude_skills),
        hide_tools=channel.hide_tools,
        tools_on_demand=channel.tools_on_demand,
    )
    effective_model = model if model is not None else db.conversation_model(conversation_id)
    if effective_model is not None:
        profile = replace(profile, model=effective_model, sampling=None)
    effective_effort = effort
    if effective_effort is None and channel.efforts is not None:
        # Keeps the conversation's turn-1 effort on paths that skip turn_verdicts (plain /retry, continuation).
        effective_effort = db.conversation_effort(conversation_id)
    if effective_effort is not None:
        profile = replace(profile, effort=effective_effort)
    # An effort the model does not accept fails every request of the turn: it runs on the nearest one above.
    efforts = await model_efforts(cfg)
    main_effort = snap_effort(profile.effort, accepted_efforts(efforts, profile.model))
    sub_effort = snap_effort(profile.subagent.effort, accepted_efforts(efforts, profile.subagent.model))
    if main_effort != profile.effort or sub_effort != profile.subagent.effort:
        log.info(
            "Conversation %s: %s runs %s as %s, subagent %s runs %s as %s",
            conversation_id, profile.model, profile.effort, main_effort,
            profile.subagent.model, profile.subagent.effort, sub_effort,
        )
        profile = replace(profile, effort=main_effort, subagent=replace(profile.subagent, effort=sub_effort))

    recovery = isinstance(user_event, Recovery)
    if recovery:
        prompt, images = await user_event.prepare(conversation_id, prompt)
    if db.get_conversation(conversation_id) is None:
        name = user_event["text"] if title is None else title
        # A message of attachments alone has no words to be named by.
        if title is None and not name:
            name = ", ".join(f["name"] for f in user_event["files"]) if user_event["files"] else "Image"
        db.create_conversation(
            conversation_id,
            source=source,
            user_id=actor.user_id,
            title=name[:120],
            model=profile.model,
        )
        # A conversation given no title of its own (not a topic, job or hook) is named by the model while titles is on.
        if title is None and cfg.titles is not None:
            db.start_titling(conversation_id)
    else:
        db.touch_conversation(conversation_id, profile.model)
    if cfg.titles is not None and not recovery:
        naming.on_message(cfg, conversation_id)
    if channel.efforts is not None and db.conversation_effort(conversation_id) is None:
        db.set_conversation_effort(conversation_id, profile.effort)

    # A finished or failing turn keeps its entry while the CLI closes. Never steer across people: a steered
    # message shares the running CLI process, its tool set, its system prompt and its pris MCP server's
    # rights, so a message of another actor waits for the running turn to end. RUNS is read again after
    # each wait, and nothing below awaits before the new run is registered, so of two messages of one actor
    # waiting here the second steers the turn the first one started.
    # An admin may write in somebody else's conversation, whose owner reads the answer.
    own_chat = own_chat and db.get_conversation(conversation_id)["user_id"] == actor.user_id
    while (run := RUNS.get(conversation_id)) is not None and (
        (queued_id is not None and not send_now)
        or run.turn.finished
        or run.turn.failed is not None
        or run.stop_requested
        or run.turn.actor != actor
        or run.turn.own_chat != own_chat
    ):
        await asyncio.wait({run.task})

    # The queue's message is claimed here, with nothing awaited until the turn has it: one removed or taken back
    # during a wait is not sent, and one that does not get this far stays in the table.
    if queued_id is not None:
        if _queues_closed and not send_now:
            return None
        if not db.claim_queued(queued_id, held_too=send_now):
            return None
    # A message the person sends releases what a stop held: it goes after this turn.
    if queued_id is None or send_now:
        db.release_queue(conversation_id)

    conv_dir = ensure_conv_dirs(conversation_id)
    out_before = {p.name: p.stat().st_mtime_ns for p in (conv_dir / "out").iterdir() if p.is_file()}
    after = db.event_count(conversation_id)
    if not recovery:
        # Stored only when wrapped differently from text so /retry can replay attachments, replies, or sender headers.
        stored_user = user_event if prompt == user_event["text"] else user_event | {"prompt": prompt}
        if run is not None:
            if db.cancel_pending_questions_for_conversation(conversation_id):
                run.notify()
            # The user event is stored when the agent takes the message.
            if source == "web":
                run.web_steered.append(stored_user)
            await run.turn.steer(prompt, images, stored_user)
            return Started(conversation_id, after, True, out_before, run.turn.profile.model, run.turn.profile.effort)
        db.append_event(conversation_id, stored_user)

    conv = db.get_conversation(conversation_id)
    turn = Turn(
        cfg=cfg,
        conversation_id=conversation_id,
        session_id=conv["session_id"],
        resume_at=conv["resume_at"],
        actor=actor,
        channel=source,
        profile=profile,
        prompt=prompt,
        images=images,
        conversation=conv_dir,
        own_chat=own_chat,
    )
    run = RUNS[conversation_id] = Run(turn)
    db.set_turn_profile(conversation_id, profile.model, profile.effort)
    run.told_in_telegram = told_in_telegram or source == "telegram"
    db.clear_agents(conversation_id)
    db.mark_turn_running(conversation_id)
    run.task = asyncio.create_task(_drive(conversation_id, run))
    run.task.add_done_callback(_log_failure)
    return Started(conversation_id, after, False, out_before, profile.model, profile.effort)


def can_ask_aside(conversation_id: str) -> bool:
    """Whether a /btw has a history to be asked on top of: false before the first turn reached the CLI, and again
    once every turn was removed."""
    conv = db.get_conversation(conversation_id)
    return conv is not None and cli_session_exists(conv["session_id"])


async def side_question(
    cfg: Config,
    conversation_id: str,
    *,
    source: str,
    actor: Actor,
    question: str,
    earlier: list[tuple[str, str]],
    model: str | None,
    effort: str | None,
    own_chat: bool,
    heartbeat: float | None = None,
    images: Sequence[dict] = (),
    files: Sequence[tuple[str, bytes]] = (),
) -> AsyncIterator[dict]:
    """/btw: a read-only question on top of a conversation that can_ask_aside, answered beside its running turn
    if it has one. It neither steers that turn nor stores an event; only its usage is recorded. earlier holds the
    (question, answer) pairs of the same side chat, all that carries over between them. model and effort override
    as in start_or_steer. images ({media_type, data}) and files (name, content) are what the question came with.
    Yields agent.side_query's events but its "result" (and "ping" as follow does) and ends with
    {"type": "done", "text"} or {"type": "error", "message"}. Closing the iterator stops the query."""
    conv = db.get_conversation(conversation_id)
    run = RUNS.get(conversation_id)
    if run is not None:
        # What the running turn runs on is what the prompt cache holds.
        profile = run.turn.profile
    else:
        channel = cfg.channels[source]
        role = cfg.models[channel.main.role]
        if model is None:
            model = db.conversation_model(conversation_id)
        sampling = None
        if model is None:
            model, sampling = role.model, role.sampling
        if effort is None and channel.efforts is not None:
            effort = db.conversation_effort(conversation_id)
        if effort is None:
            effort = channel.main.effort
        profile = TurnProfile(
            model=model,
            effort=snap_effort(effort, accepted_efforts(await model_efforts(cfg), model)),
            subagent=SubagentProfile(cfg.models[channel.subagent.role].model, channel.subagent.effort),
            sampling=sampling,
        )
    prompt = load_prompt(
        "btw",
        show_image=load_prompt("btw-show-image") if source == "web" else "",
        earlier="\n\n".join(load_prompt("btw-earlier", question=q, answer=a) for q, a in earlier),
        question=question,
    )
    queue: asyncio.Queue = asyncio.Queue()
    stop = asyncio.Event()

    # A task of its own: a consumer that goes away is cancelled, and the query still has to be interrupted,
    # its usage recorded and its CLI closed.
    async def drive() -> None:
        try:
            async with contextlib.aclosing(side_query(
                cfg, conversation_id, conv["session_id"], conv["resume_at"], actor, source, profile, prompt,
                ensure_conv_dirs(conversation_id), own_chat and conv["user_id"] == actor.user_id, stop, images, files,
            )) as events:
                async for event in events:
                    if event["type"] != "result":
                        queue.put_nowait(event)
                        continue
                    usage = event["usage"]
                    if usage is not None:
                        db.insert_usage(
                            conversation_id, source, actor.user_id, profile.model,
                            # The API omits the cache counters when caching is unused.
                            *(usage[key] if key in usage else 0 for key in (
                                "input_tokens", "output_tokens",
                                "cache_read_input_tokens", "cache_creation_input_tokens",
                            )),
                            event["total_cost_usd"],
                        )
                    if not event["is_error"]:
                        # ResultMessage.result is optional in the SDK (str | None).
                        queue.put_nowait({"type": "done", "text": "" if event["result"] is None else event["result"]})
                    # ResultMessage.errors and .result are both optional in the SDK.
                    elif event["errors"]:
                        queue.put_nowait({"type": "error", "message": "; ".join(event["errors"])})
                    else:
                        message = event["result"] if event["result"] else event["subtype"]
                        queue.put_nowait({"type": "error", "message": message})
        except Exception as e:
            log.exception("/btw failed in conversation %s", conversation_id)
            queue.put_nowait({"type": "error", "message": f"{type(e).__name__}: {e}"})
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(drive())
    _SIDE[task] = stop
    task.add_done_callback(_SIDE.pop)
    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), heartbeat)
            except TimeoutError:
                yield {"type": "ping"}
                continue
            if event is None:
                return
            yield event
    finally:
        stop.set()


async def stop_side_questions() -> None:
    """Interrupts every /btw being answered and waits until their CLIs are closed (service shutdown)."""
    for stop in _SIDE.values():
        stop.set()
    if _SIDE:
        await asyncio.wait(_SIDE)


async def _queued_turn(conversation_id: str, run: Run | None) -> Run | None:
    """The turn of the queued message that goes after `run`; None when none starts now."""
    # Nothing waits and nothing was sent: the caller ends without waiting for the CLI to close.
    if db.next_queued(conversation_id) is None and (run is None or run.next is None):
        return None
    starting = None
    if run is not None:
        await asyncio.wait({run.task})
        starting = run.next
    # No turn to come after, or it ended with nothing due: a message queued since then has its own delivery.
    if starting is None:
        starting = _starting.get(conversation_id)
    # Shielded: a page that goes away must not cancel the delivery it was waiting for.
    return None if starting is None else await asyncio.shield(starting)


async def follow(
    conversation_id: str, after: int, heartbeat: float | None = None, queue: bool = False
) -> AsyncIterator[dict]:
    """Yields the stored events with seq > after (each with its 'seq') as they arrive and ends after the
    last one of the running turn. With a heartbeat, yields {"type": "ping"} after that many seconds without an event.
    With queue (the web chat), also yields {"type": "queue", "items": queue_view()} when what waits changes, and
    goes on into the turns of the queued messages."""
    seen = after
    shown: list[dict] = []
    pinned_run = RUNS.get(conversation_id)
    while True:
        # Sampled before the read: an event stored after the read sets this signal, so it is not missed.
        # Keep waiting while a failing turn is still disconnecting so _drive's pending/error events are seen.
        # Pinning to pinned_run ensures a stopped turn's follower exits instead of latching onto a replacement run.
        running = pinned_run is not None and RUNS.get(conversation_id) is pinned_run and not pinned_run.turn.finished
        changed = pinned_run.changed if running else None
        for seq, event in db.conversation_events_with_seq(conversation_id, seen):
            # A queued message's turn may already have stored events: they are read once it is the one followed.
            if pinned_run is not None and not running and pinned_run.end is not None and seq > pinned_run.end:
                break
            seen = seq
            yield event | {"seq": seq}
        if queue and (items := queue_view(conversation_id)) != shown:
            shown = items
            yield {"type": "queue", "items": items}
        if not running:
            if not queue:
                return
            next_run = await _queued_turn(conversation_id, pinned_run)
            if next_run is None:
                # A stop or a failed delivery may have held what waits while the turn was closing.
                if (items := queue_view(conversation_id)) != shown:
                    yield {"type": "queue", "items": items}
                return
            pinned_run = next_run
            continue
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
    notices: list[str] = []
    async for event in follow(started.conversation_id, started.after):
        if on_event is not None:
            on_event(event)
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
    return TurnOutput(text, files, error, interrupted, notices)
