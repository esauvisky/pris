import asyncio
import html
import itertools
import logging
import math
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import DeleteMessage, EditMessageText, SendRichMessage, SendRichMessageDraft
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputRichMessage, ReplyParameters

from pris.channels.telegram.format import (
    RICH_BYTES,
    answer_markdown,
    clip,
    copy_blocks,
    error_markdown,
    one_line,
    scrub_secrets,
    send_api,
    send_copy_messages,
)
from pris.core import brain
from pris.core.config import BRAIN_DIR, Config

log = logging.getLogger("pris.telegram.progress")

# Seconds between two writes of the live view, and the longest it goes unwritten while the turn runs:
# elapsed times move, and a draft is a 30-second preview that stays only while it is sent again.
DRAFT_INTERVAL = 1.0
DRAFT_TICK = 1.0
# Between two sends of a draft that does not change.
STILL_DRAFT_TICK = 10.0
# Telegram limits a bot to about 20 messages a minute in a group, edits included.
MESSAGE_INTERVAL = 2.0
MESSAGE_TICK = 4.0

# Rows the live view shows; the whole trail comes with the answer.
LIVE_STEPS = 20
# Agents of a running workflow the live view lists under its counts.
WORKFLOW_ROWS = 8
HEADLINE_CHARS = 300
THOUGHT_CHARS = 1500
NARRATION_CHARS = 1200
# A row of the trail stays on one line of a phone.
TARGET_CHARS = 32
# What a step keeps of its target before the shared prefix is cut and the row is clipped.
RAW_TARGET_CHARS = 500
NOTE_CHARS = 60
# A leading run of words that this share of one tool's calls start with is left out of their rows.
PREFIX_SHARE = 0.6
PREFIX_MIN_CHARS = 8
# A running step shows its elapsed time once it has run this many seconds.
ELAPSED_AFTER = 3.0

# Entries of the folded trail: each is at most one block, and a rich message holds 500 with the answer's.
TRAIL_BLOCKS = 150
# With less room than this left under the answer, the trail goes into a message of its own.
TRAIL_MIN_BYTES = 6000

# The input field that says what a built-in tool acts on.
_TARGET_FIELD = {
    "Agent": "description",
    "Bash": "command",
    "Edit": "file_path",
    "Glob": "pattern",
    "Grep": "pattern",
    "Monitor": "description",
    "Read": "file_path",
    "Skill": "skill",
    "WebFetch": "url",
    "WebSearch": "query",
    # Set when a saved workflow is called.
    "Workflow": "name",
    "Write": "file_path",
}

# Every row starts with the same bullet. A mark per state does not line up: each client draws such
# glyphs from a font of its own, and a tick and a cross that share a width on one differ on another.
_BULLET = "•"

_draft_ids = itertools.count(1)


@asynccontextmanager
async def thinking_draft(bot: Bot, chat_id: int, topic_id: int) -> AsyncIterator[None]:
    """Shows "Thinking…" in a topic of a private chat while the files of a message arrive, before its turn
    exists. The live view of the turn replaces it."""
    draft = SendRichMessageDraft(
        chat_id=chat_id,
        message_thread_id=topic_id,
        draft_id=next(_draft_ids),
        rich_message=InputRichMessage(html="<tg-thinking>Thinking…</tg-thinking>", skip_entity_detection=True),
    )
    done = asyncio.Event()

    async def _keep() -> None:
        while not done.is_set():
            try:
                await send_api(bot, draft)
            except TelegramAPIError:
                # The draft is cosmetic; a failed one must not cost the user the turn.
                log.exception("thinking draft failed")
            try:
                await asyncio.wait_for(done.wait(), timeout=STILL_DRAFT_TICK)
            except asyncio.TimeoutError:
                pass

    task = asyncio.create_task(_keep())
    try:
        yield
    finally:
        done.set()
        await task


@dataclass
class _Thought:
    text: str
    # Text the agent wrote between tool calls, as opposed to reasoning.
    spoken: bool
    # Spoken text as the agent wrote it; "" for reasoning.
    source: str = ""

    def footer(self) -> str:
        text = "<br>".join(html.escape(line, quote=False) for line in self.text.splitlines())
        return f"<footer>{text}</footer>" if self.spoken else f"<footer><i>{text}</i></footer>"


@dataclass
class _Note:
    """A message the user steered into the running turn, or a line about the session that nobody wrote."""

    text: str
    steered: bool


@dataclass
class _Agent:
    """An agent a workflow runs."""

    label: str
    # queued, running, done or failed
    state: str = "queued"
    # When it was last seen to start running.
    started: float = 0.0
    # The newest tool it used.
    tool: str | None = None


@dataclass
class _Step:
    """A tool call of the main agent, or a task that has no such call behind it."""

    tool: str
    target: str
    started: float
    # running, done, failed or stopped
    state: str = "running"
    # Set while a background task keeps the step running past the tool result that launched it.
    task_id: str | None = None
    # The newest tool a subagent step used.
    inner: str | None = None
    # The agents of a workflow step, by their number in it.
    agents: dict[int, _Agent] = field(default_factory=dict)


@dataclass
class _Outgoing:
    """An answer on its way out. What has been sent of it is taken out."""

    # The answer as rich Markdown, the last message with the folded trail.
    messages: list[str]
    # Buttons of the last message.
    markup: InlineKeyboardMarkup | None
    # Code blocks too long for a copy button, each sent as a plain message after the answer.
    long: list[str]
    # The message the first one replies to.
    reply_to: int | None
    # Called with the id of each message sent.
    sent: Callable[[int], None]


def _tool_label(name: str) -> str:
    # mcp__<server>__<tool> reads as <tool>.
    return name.rsplit("__", 1)[-1] if name.startswith("mcp__") else name


def _task_tool(task_type: str | None) -> str:
    """The tool name a task without a tool call of the main agent is listed under."""
    # task_type is optional on SDK progress/notification task messages.
    if task_type is None:
        return "Task"
    low = task_type.lower()
    if "agent" in low or "teammate" in low:
        return "Agent"
    if "bash" in low or "shell" in low:
        return "Bash"
    if "monitor" in low:
        return "Monitor"
    if "workflow" in low:
        return "Workflow"
    return "Task"


def _target(name: str, tool_input: dict, secrets: tuple[str, ...]) -> str:
    """What a tool call acts on, as one line. Rows clip it after the shared prefix is cut."""
    # The model writes tool input: a malformed call can lack the field its tool is known by, and an
    # MCP tool has no such field. Both show the plain values of their input.
    field = _TARGET_FIELD.get(name)
    if name == "Bash" and isinstance(tool_input.get("description"), str) and tool_input["description"].strip():
        text = tool_input["description"].strip()
    elif field is not None and isinstance(tool_input.get(field), str):
        text = tool_input[field]
        if field == "file_path":
            # A file is known by its name.
            text = text.rsplit("/", 1)[-1]
    elif name == "Workflow":
        # A script is known by the name in its meta block, which its task reports once it runs.
        text = ""
    else:
        text = " ".join(str(value) for value in tool_input.values() if isinstance(value, (str, int, float)))
    return one_line(scrub_secrets(text, secrets), RAW_TARGET_CHARS)


def _shared_prefix(targets: list[str]) -> str:
    """The longest run of leading words that at least PREFIX_SHARE of `targets` (and two of them) start with
    and that leaves something after it, such as an environment setting every shell command repeats.
    "" when there is none of PREFIX_MIN_CHARS or more."""
    need = max(2, math.ceil(PREFIX_SHARE * len(targets)))
    words = [t.split(" ") for t in targets]
    prefix: list[str] = []
    while True:
        n = len(prefix)
        # Of the targets that start with the prefix and go on after the next word, which next word is commonest.
        counts = Counter(w[n] for w in words if len(w) > n + 1 and w[:n] == prefix)
        if not counts:
            break
        word, count = counts.most_common(1)[0]
        if count < need:
            break
        prefix.append(word)
    text = " ".join(prefix)
    return text + " " if len(text) >= PREFIX_MIN_CHARS else ""


def _plural(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


def _format_duration(seconds: float) -> str:
    secs = max(1, round(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    return f"{mins}m {rem}s" if rem else f"{mins}m"


class Progress:
    """The live view of a turn, and the message the turn ends as.

    While the turn runs, the view shows the agent's newest thought above a row for each of its tool calls:
    struck through when it failed, the running one with its elapsed time. In a private chat it is a native draft.
    Drafts exist only there, so any other chat gets a silent message that is edited.

    finish() sends the answer as a new message, with the whole trail folded under it. An answer the turn
    gives while a background task (a workflow) keeps it open is sent the same way when it comes
    (answer()); the view then starts over under it and shows what is still running."""

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        topic_id: int | None,
        cfg: Config,
        *,
        model: str,
        effort: str,
        session_number: int | None,
        new_session: bool = False,
    ) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._topic_id = topic_id
        self._secrets = cfg.secret_values()
        # The model and effort the turn runs on, named in the folded trail's summary.
        self._model = model
        self._effort = effort
        self._session_number = session_number
        self._new_session = new_session
        self._started = time.monotonic()
        # Telegram ids of users, and so of private chats, are positive; groups and channels are negative.
        self._draft = chat_id > 0
        self._draft_id = next(_draft_ids)
        self._interval = DRAFT_INTERVAL if self._draft else MESSAGE_INTERVAL
        self._tick = DRAFT_TICK if self._draft else MESSAGE_TICK
        self._entries: list[_Thought | _Note | _Step] = []
        # What the live view says while the CLI waits to send a failed request again.
        self._retry: str | None = None
        # Public URL of the admin inbox, for the pending brain changes the turn leaves behind.
        self._inbox_url = None if cfg.web is None or cfg.web.url is None else cfg.web.url.rstrip("/") + "/admin#inbox"
        self._by_tool: dict[str, _Step] = {}
        self._by_task: dict[str, _Step] = {}
        # The newest text of the main agent. It becomes narration when anything follows it; the text a
        # turn ends with is the answer.
        self._held: str | None = None
        self._seen_user = False
        self._message_id: int | None = None
        self._shown = ""
        # Answers composed and not sent yet, oldest first.
        self._due: list[_Outgoing] = []
        self._dirty = asyncio.Event()
        self._ended = asyncio.Event()
        if self._draft or self._new_session:
            # A draft (and a split-off turn in a group) shows from the first moment of the turn.
            self._dirty.set()
        self._writer = asyncio.create_task(self._write_loop())

    def add(self, ev: dict) -> None:
        """Takes one event of the turn. No I/O happens here."""
        self._retry = ev["text"] if ev["type"] == "retry" else None
        match ev["type"]:
            case "retry":
                self._dirty.set()
            case "note":
                self._entries.append(_Note(one_line(ev["text"], HEADLINE_CHARS), steered=False))
                self._dirty.set()
            case "thinking" if ev["agent"] is None:
                self._commit_narration()
                thought = one_line(scrub_secrets(ev["text"], self._secrets), THOUGHT_CHARS)
                # A redacted thinking block has no text; the placeholder of the live view stands for it.
                if thought:
                    self._entries.append(_Thought(thought, spoken=False))
                self._dirty.set()
            case "tool_use" if ev["agent"] is None:
                self._commit_narration()
                step = _Step(
                    tool=_tool_label(ev["name"]),
                    target=_target(ev["name"], ev["input"], self._secrets),
                    started=time.monotonic(),
                )
                self._by_tool[ev["id"]] = step
                self._entries.append(step)
                self._dirty.set()
            case "tool_use":
                # A tool call inside a subagent shows on the Agent step that started the subagent. A
                # subagent of a subagent has no step of its own to show on.
                step = self._by_tool.get(ev["agent"])
                if step is not None:
                    step.inner = _tool_label(ev["name"])
                    self._dirty.set()
            case "tool_result":
                # Only tool calls of the main agent have a step, and of those only the ones made after
                # this handler joined the turn (a turn the web chat started is followed from where the
                # Telegram message was steered into it).
                step = self._by_tool.get(ev["tool_use_id"])
                if step is None:
                    return
                if ev["is_error"]:
                    step.state = "failed"
                elif step.task_id is None:
                    step.state = "done"
                self._dirty.set()
            case "task":
                self._add_task(ev)
            case "text" if ev["text"].strip() and ev["agent"] is None:
                self._commit_narration()
                self._held = ev["text"]
            # The first user event is the message this turn answers; a later one was steered into it.
            case "user" if self._seen_user:
                self._commit_narration()
                self._entries.append(_Note(one_line(ev["text"], NOTE_CHARS), steered=True))
                self._dirty.set()
            case "user":
                self._seen_user = True

    def _add_task(self, ev: dict) -> None:
        step = self._by_task.get(ev["task_id"])
        if step is None and ev["tool_use_id"] is not None:
            step = self._by_tool.get(ev["tool_use_id"])
        if ev["phase"] == "done":
            # The task of a tool call made before this handler joined the turn has no step.
            if step is None:
                return
            if ev["status"] == "completed":
                step.state = "done"
            elif ev["status"] == "failed":
                step.state = "failed"
            else:
                step.state = "stopped"
            self._dirty.set()
            return
        self._commit_narration()
        if step is None:
            # description is optional on SDK progress/update task messages.
            description = "" if ev["description"] is None else ev["description"]
            step = _Step(
                tool=_task_tool(ev["task_type"]),
                target=one_line(scrub_secrets(description, self._secrets), RAW_TARGET_CHARS),
                started=time.monotonic(),
            )
            self._entries.append(step)
        self._by_task[ev["task_id"]] = step
        step.task_id = ev["task_id"]
        step.state = "running"
        if ev["last_tool"] is not None:
            step.inner = _tool_label(ev["last_tool"])
        if ev["workflow_name"] is not None:
            step.target = one_line(scrub_secrets(ev["workflow_name"], self._secrets), RAW_TARGET_CHARS)
        if ev["workflow"] is not None:
            now = time.monotonic()
            # Only the agents whose state or tool changed.
            for row in ev["workflow"]:
                agent = step.agents.get(row["index"])
                if agent is None:
                    label = one_line(scrub_secrets(row["label"], self._secrets), RAW_TARGET_CHARS)
                    agent = step.agents[row["index"]] = _Agent(label)
                # A failed agent that the workflow tries again starts over.
                if row["state"] == "running" and agent.state != "running":
                    agent.started = now
                agent.state = row["state"]
                if row["tool"] is not None:
                    agent.tool = _tool_label(row["tool"])
        self._dirty.set()

    def _commit_narration(self) -> None:
        if self._held is None:
            return
        text = clip(scrub_secrets(self._held, self._secrets).strip(), NARRATION_CHARS)
        self._entries.append(_Thought(text, spoken=True, source=self._held.strip()))
        self._held = None
        self._dirty.set()

    def _prefixes(self) -> dict[str, str]:
        """Per tool, the leading words most of its calls in this turn share; rows leave them out."""
        targets: dict[str, list[str]] = {}
        for entry in self._entries:
            if isinstance(entry, _Step) and entry.target:
                targets.setdefault(entry.tool, []).append(entry.target)
        return {tool: _shared_prefix(texts) for tool, texts in targets.items()}

    def _rows(self, entries: list[_Note | _Step], now: float) -> str:
        """Steps and steered messages in the small type of a footer, a line each. A run of calls to one
        tool is one line with its count, showing the newest call."""
        prefixes = self._prefixes()
        lines: list[str] = []
        for _, run in itertools.groupby(entries, key=lambda e: e.tool if isinstance(e, _Step) else id(e)):
            group = list(run)
            entry = group[-1]
            if isinstance(entry, _Note):
                who = "<b>New message</b> " if entry.steered else ""
                lines.append(f"{_BULLET} {who}{html.escape(entry.text, quote=False)}")
                continue
            line = f"{_BULLET} {entry.tool}"
            if len(group) > 1:
                line += f" ({len(group)}x)"
            # Prefer the newest still-running call so an earlier parallel call keeps its inner tool and timer
            # visible when a later call finishes first.
            running = next((step for step in reversed(group) if step.state == "running"), None)
            shown = entry if running is None else running
            target = shown.target.removeprefix(prefixes[shown.tool]) if shown.target else ""
            if target:
                line += f" {one_line(target, TARGET_CHARS)}"
            if shown.agents:
                line += f" · {_plural(len(shown.agents), 'agent', 'agents')}"
            failed = sum(step.state == "failed" for step in group)
            if running is not None:
                if running.inner is not None:
                    line += f" · {running.inner}"
                if now - running.started >= ELAPSED_AFTER:
                    line += f" · {_format_duration(now - running.started)}"
            elif any(step.state == "stopped" for step in group):
                line += " · stopped"
            if failed and len(group) > 1:
                line += f" · {failed} failed"
            line = html.escape(line, quote=False)
            # A failed step is struck through, bullet included; so is a run of them that all failed.
            lines.append(f"<s>{line}</s>" if failed == len(group) else line)
        return f"<footer>{'<br>'.join(lines)}</footer>"

    def _workflow(self, step: _Step, now: float, *, named: bool) -> str:
        """A running workflow in the small type of a footer: its agents counted by state, over a row for
        each one that is running or failed. `named` puts the workflow's name before the counts, for a view
        whose headline is not that name."""
        agents = list(step.agents.values())
        count = Counter(agent.state for agent in agents)
        parts = [f"Workflow {step.target}"] if named else []
        parts.append(_plural(len(agents), "agent", "agents"))
        parts += [f"{count[state]} {state}" for state in ("running", "queued", "done", "failed") if count[state]]
        lines = [html.escape(" · ".join(parts), quote=False)]
        listed = [a for a in agents if a.state == "running"] + [a for a in agents if a.state == "failed"]
        for agent in listed[:WORKFLOW_ROWS]:
            line = f"{_BULLET} {one_line(agent.label, TARGET_CHARS)}"
            if agent.state == "running":
                if agent.tool is not None:
                    line += f" · {agent.tool}"
                if now - agent.started >= ELAPSED_AFTER:
                    line += f" · {_format_duration(now - agent.started)}"
            line = html.escape(line, quote=False)
            lines.append(f"<s>{line}</s>" if agent.state == "failed" else line)
        if len(listed) > WORKFLOW_ROWS:
            lines.append(f"+{len(listed) - WORKFLOW_ROWS} more")
        return f"<footer>{'<br>'.join(lines)}</footer>"

    def _session_label(self) -> str | None:
        if self._session_number is None:
            return None
        return f"Session {self._session_number} (New)" if self._new_session else f"Session {self._session_number}"

    def _live(self, now: float) -> str:
        """The live view as rich message HTML."""
        thoughts = [e for e in self._entries if isinstance(e, _Thought)]
        # A running workflow shows as a block of its agents instead of a row, once it has reported any.
        workflows = [e for e in self._entries if isinstance(e, _Step) and e.agents and e.state == "running"]
        if self._retry is not None:
            headline = self._retry
        elif thoughts:
            headline = one_line(thoughts[-1].text, HEADLINE_CHARS)
        elif workflows:
            # Nothing was thought since the turn's last answer: it only waits for them.
            headline = "Workflow " + ", ".join(step.target for step in workflows)
        else:
            headline = "Thinking…"
        headline = html.escape(headline, quote=False)
        # The thinking block exists only in drafts.
        view = f"<tg-thinking>{headline}</tg-thinking>" if self._draft else f"<p><i>{headline}</i></p>"
        blocks = {id(step) for step in workflows}
        rows = [e for e in self._entries if not isinstance(e, _Thought) and id(e) not in blocks]
        label = self._session_label()
        parts = [label] if label is not None else []
        parts.append(f"{self._model} {self._effort}")
        if rows:
            steps = sum(isinstance(e, _Step) for e in rows)
            if steps:
                parts.append(_plural(steps, "step", "steps"))
            # Rows are runs of one tool: the newest LIVE_STEPS runs are shown.
            runs = [list(g) for _, g in itertools.groupby(rows, key=lambda e: e.tool if isinstance(e, _Step) else id(e))]
            if len(runs) > LIVE_STEPS:
                parts.append(f"latest {LIVE_STEPS} rows shown")
            shown = [entry for run in runs[-LIVE_STEPS:] for entry in run]
            view += self._rows(shown, now)
        named = bool(thoughts) or len(workflows) > 1
        view += "".join(self._workflow(step, now, named=named) for step in workflows)
        parts.append(_format_duration(now - self._started))
        view += f"<footer>{' · '.join(parts)}</footer>"
        return view

    def _trail(self, budget: int, now: float, *, interrupted: bool) -> str:
        """The whole turn, folded, as one line of rich message HTML: its thoughts and its steps in the
        order they happened, all in small type. When they do not all fit in `budget` bytes, the oldest
        are left out."""
        steps = [e for e in self._entries if isinstance(e, _Step)]
        failed = sum(s.state == "failed" for s in steps)
        duration = _format_duration(now - self._started)
        pending = len(brain.pending(BRAIN_DIR))
        label = self._session_label()
        header = f"{self._model} {self._effort}" if label is None else f"{label} · {self._model} {self._effort}"
        line1 = html.escape(header, quote=False)
        metrics: list[str] = []
        if interrupted:
            metrics.append("Stopped")
        if steps:
            metrics.append(_plural(len(steps), "step", "steps"))
        if failed:
            metrics.append(f"{failed} failed")
        metrics.append(duration)
        if pending:
            metrics.append(f"{pending} brain changes to confirm")
        summary = f"{line1}<br>{' · '.join(metrics)}"
        # A link in the summary cannot be tapped: a tap folds the trail open. It ends the trail instead.
        link = (
            f"<footer><a href=\"{html.escape(self._inbox_url, quote=True)}\">Confirm {pending} brain changes</a></footer>"
            if pending and self._inbox_url is not None
            else ""
        )
        budget -= len(link.encode("utf-8"))

        kept: list[_Thought | _Note | _Step] = []
        for entry in reversed(self._entries):
            block = entry.footer() if isinstance(entry, _Thought) else self._rows([entry], now)
            budget -= len(block.encode("utf-8"))
            if budget < 0 or len(kept) == TRAIL_BLOCKS:
                break
            kept.append(entry)
        kept.reverse()
        omitted = len(self._entries) - len(kept)
        body = f"<footer><i>{omitted} earlier omitted</i></footer>" if omitted else ""
        for is_thought, group in itertools.groupby(kept, key=lambda e: isinstance(e, _Thought)):
            body += "".join(e.footer() for e in group) if is_thought else self._rows(list(group), now)
        if not body and not link:
            body = "<footer><i>No steps.</i></footer>"
        # A summary has no small type of its own; superscript is the small type an inline run can have.
        return f"<details><summary><sup>{summary}</sup></summary>{body}{link}</details>"

    async def _write_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=self._tick)
            except asyncio.TimeoutError:
                pass
            if self._ended.is_set():
                return
            self._dirty.clear()
            if self._due:
                await self._send_due()
            # A message appears once there is something to show; a draft (or a split-off turn) shows from the start.
            if not self._draft and not self._entries and not self._new_session:
                continue
            await self._write(self._live(time.monotonic()))
            # Nothing more is written for the interval, unless the turn ends first.
            try:
                await asyncio.wait_for(self._ended.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                pass

    async def _write(self, view: str) -> None:
        """Makes the live view show `view`."""
        # A step's target is not a link: with entity detection off, an address or a number in it stays plain.
        message = InputRichMessage(html=view, skip_entity_detection=True)
        if self._draft:
            await send_api(self._bot, SendRichMessageDraft(
                chat_id=self._chat_id,
                message_thread_id=self._topic_id,
                draft_id=self._draft_id,
                rich_message=message,
            ))
            return
        # Telegram refuses an edit that changes nothing.
        if view == self._shown:
            return
        if self._message_id is None:
            sent = await send_api(self._bot, SendRichMessage(
                chat_id=self._chat_id,
                message_thread_id=self._topic_id,
                rich_message=message,
                disable_notification=True,
            ))
            self._message_id = sent.message_id
        else:
            await send_api(self._bot, EditMessageText(
                chat_id=self._chat_id,
                message_id=self._message_id,
                rich_message=message,
            ))
        self._shown = view

    def answer(self, answer: str, *, reply_to: int | None, sent: Callable[[int], None]) -> None:
        """Takes an answer the turn gives while a background task keeps it open. The writer sends it as a
        message of its own, with the trail up to it folded under it, and the view starts over with the
        steps still running. `reply_to` is the message it replies to, None to send it plain; `sent` is
        called with the id of each message sent."""
        now = time.monotonic()
        self._due.append(self._compose(
            answer, now, interrupted=False, error=None, error_buttons=(), reply_to=reply_to, sent=sent,
        ))
        self._entries = [e for e in self._entries if isinstance(e, _Step) and e.state == "running"]
        self._started = now
        self._dirty.set()

    def _compose(
        self,
        answer: str,
        now: float,
        *,
        interrupted: bool,
        error: str | None,
        error_buttons: tuple[InlineKeyboardButton, ...],
        reply_to: int | None,
        sent: Callable[[int], None],
    ) -> _Outgoing:
        """What the view's entries end as: the answer, in as many messages as it needs, the error of a
        failed turn under it, and under them the folded trail. The last message carries the answer's copy
        buttons and, in a row of their own, `error_buttons`. No messages when there is none of them."""
        if self._held is not None and self._held.strip() not in answer:
            self._commit_narration()
        # An answer of several text blocks: the ones before the last are in the view as narration.
        last_step = max((i for i, e in enumerate(self._entries) if not isinstance(e, _Thought)), default=-1)
        self._entries[last_step + 1:] = [
            e for e in self._entries[last_step + 1:] if not e.spoken or e.source not in answer
        ]
        self._held = None
        messages = answer_markdown(answer)
        markup, long = copy_blocks(answer)
        if error is not None:
            messages.append(error_markdown(error))
        if error_buttons:
            rows = [] if markup is None else list(markup.inline_keyboard)
            markup = InlineKeyboardMarkup(inline_keyboard=rows + [list(error_buttons)])
        if messages or self._entries:
            room = RICH_BYTES - len(messages[-1].encode("utf-8")) if messages else 0
            # Rich Markdown takes HTML: the trail is an HTML block of its own, after a blank line.
            if room >= TRAIL_MIN_BYTES:
                messages[-1] += "\n\n" + self._trail(room, now, interrupted=interrupted)
            else:
                messages.append(self._trail(RICH_BYTES, now, interrupted=interrupted))
        return _Outgoing(messages, markup, long, reply_to, sent)

    async def _send_due(self) -> None:
        """Sends the answers that wait, oldest first, and ends the view that showed above them: the next
        one is a new draft or a new message, under the answer. A call after one that failed goes on where
        that one stopped."""
        while self._due:
            out = self._due[0]
            while out.messages:
                # The person may delete their message while the turn runs; the answer is then sent plain.
                reply = (
                    None if out.reply_to is None
                    else ReplyParameters(message_id=out.reply_to, allow_sending_without_reply=True)
                )
                sent = await send_api(self._bot, SendRichMessage(
                    chat_id=self._chat_id,
                    message_thread_id=self._topic_id,
                    rich_message=InputRichMessage(markdown=out.messages[0], skip_entity_detection=True),
                    reply_parameters=reply,
                    reply_markup=out.markup if len(out.messages) == 1 else None,
                ))
                del out.messages[0]
                out.reply_to = None
                out.sent(sent.message_id)
            for message_id in await send_copy_messages(self._bot, self._chat_id, self._topic_id, out.long):
                out.sent(message_id)
            del self._due[0]
        self._draft_id = next(_draft_ids)
        if self._message_id is not None:
            try:
                await send_api(self._bot, DeleteMessage(chat_id=self._chat_id, message_id=self._message_id))
            except TelegramBadRequest as e:
                # The edited message is replaced by the one just sent; the user may have deleted it already.
                if "message to delete not found" not in e.message:
                    raise
            self._message_id = None
            self._shown = ""

    async def finish(
        self,
        answer: str,
        *,
        interrupted: bool,
        reply_to: int | None = None,
        error: str | None = None,
        error_buttons: tuple[InlineKeyboardButton, ...] = (),
    ) -> list[int]:
        """Ends the live view and sends what the turn ends as: the answer, in as many messages as it
        needs, the error of a failed turn under it, and under them the folded trail. The last message
        carries the answer's copy buttons and, in a row of their own, `error_buttons`.
        Sends nothing when the turn has none of them. Returns the ids of the messages sent. `reply_to` is
        the message the first of them replies to; None sends it plain."""
        self._ended.set()
        self._dirty.set()
        try:
            await self._writer
        except TelegramAPIError:
            # The live view only mirrors the turn. When Telegram refuses a write to it (the user deleted
            # the message, for one), the answer is still delivered in full. An answer of answer() that the
            # writer could not send is still due, and is sent below.
            log.exception("Live view of chat %s failed", self._chat_id)
        if interrupted:
            for entry in self._entries:
                if isinstance(entry, _Step) and entry.state == "running":
                    entry.state = "stopped"
        sent_ids: list[int] = []
        self._due.append(self._compose(
            answer,
            time.monotonic(),
            interrupted=interrupted,
            error=error,
            error_buttons=error_buttons,
            reply_to=reply_to,
            sent=sent_ids.append,
        ))
        await self._send_due()
        return sent_ids

    def stop(self) -> None:
        """Ends the writer task when the handler leaves without finish(). After finish() it does nothing."""
        if self._writer.done():
            # Retrieve an exception from a mid-turn writer failure if finish() was never reached
            # (e.g. collect_turn_output raised) so Python does not warn on GC.
            if not self._writer.cancelled():
                exc = self._writer.exception()
                if exc is not None:
                    log.error("Progress writer failed before stop", exc_info=exc)
        else:
            self._writer.cancel()
