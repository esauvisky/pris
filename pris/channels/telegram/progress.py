import asyncio
import html
import itertools
import logging
import time
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import DeleteMessage, EditMessageText, SendRichMessage, SendRichMessageDraft
from aiogram.types import InputRichMessage

from pris.channels.telegram.format import RICH_BYTES, answer_markdown, clip, one_line, scrub_secrets, send_api
from pris.core import brain
from pris.core.config import BRAIN_DIR, Config

log = logging.getLogger("pris.telegram.progress")

# Seconds between two writes of the live view, and the longest it goes unwritten while the turn runs:
# elapsed times move, and a draft is a 30-second preview that stays only while it is sent again.
DRAFT_INTERVAL = 1.0
DRAFT_TICK = 3.0
# Telegram limits a bot to about 20 messages a minute in a group, edits included.
MESSAGE_INTERVAL = 2.0
MESSAGE_TICK = 10.0

# Steps the live view shows; the whole trail comes with the answer.
LIVE_STEPS = 6
HEADLINE_CHARS = 80
THOUGHT_CHARS = 400
NARRATION_CHARS = 1200
# A row of the trail stays on one line of a phone.
TARGET_CHARS = 32
NOTE_CHARS = 60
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
    "Write": "file_path",
}

# Every row starts with the same bullet. A mark per state does not line up: each client draws such
# glyphs from a font of its own, and a tick and a cross that share a width on one differ on another.
_BULLET = "•"

_draft_ids = itertools.count(1)


@dataclass
class _Thought:
    text: str
    # Text the agent wrote between tool calls, as opposed to reasoning.
    spoken: bool

    def footer(self) -> str:
        text = "<br>".join(html.escape(line, quote=False) for line in self.text.splitlines())
        return f"<footer>{text}</footer>" if self.spoken else f"<footer><i>{text}</i></footer>"


@dataclass
class _Note:
    """A message the user steered into the running turn."""

    text: str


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
    return "Task"


def _target(name: str, tool_input: dict, secrets: tuple[str, ...]) -> str:
    """What a tool call acts on, as one short line."""
    # The model writes tool input: a malformed call can lack the field its tool is known by, and an
    # MCP tool has no such field. Both show the plain values of their input.
    field = _TARGET_FIELD.get(name)
    if field is not None and isinstance(tool_input.get(field), str):
        text = tool_input[field]
        if field == "file_path":
            # A file is known by its name.
            text = text.rsplit("/", 1)[-1]
    else:
        text = " ".join(str(value) for value in tool_input.values() if isinstance(value, (str, int, float)))
    return one_line(scrub_secrets(text, secrets), TARGET_CHARS)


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
    struck through when it failed, the running one with its elapsed time. In a private chat it is a native draft with
    a Stop button. Drafts exist only there, so any other chat gets a silent message that is edited.

    finish() sends the answer as a new message, with the whole trail folded under it."""

    def __init__(self, bot: Bot, chat_id: int, topic_id: int | None, cfg: Config) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._topic_id = topic_id
        self._secrets = cfg.secret_values()
        self._started = time.monotonic()
        # Telegram ids of users, and so of private chats, are positive; groups and channels are negative.
        self._draft = chat_id > 0
        self._draft_id = next(_draft_ids)
        self._interval = DRAFT_INTERVAL if self._draft else MESSAGE_INTERVAL
        self._tick = DRAFT_TICK if self._draft else MESSAGE_TICK
        self._entries: list[_Thought | _Note | _Step] = []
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
        self._dirty = asyncio.Event()
        self._ended = asyncio.Event()
        if self._draft:
            # A draft shows the thinking placeholder from the first moment of the turn.
            self._dirty.set()
        self._writer = asyncio.create_task(self._write_loop())

    def add(self, ev: dict) -> None:
        """Takes one event of the turn. No I/O happens here."""
        match ev["type"]:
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
                self._entries.append(_Note(one_line(ev["text"], NOTE_CHARS)))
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
                target=one_line(scrub_secrets(description, self._secrets), TARGET_CHARS),
                started=time.monotonic(),
            )
            self._entries.append(step)
        self._by_task[ev["task_id"]] = step
        step.task_id = ev["task_id"]
        step.state = "running"
        if ev["last_tool"] is not None:
            step.inner = _tool_label(ev["last_tool"])
        self._dirty.set()

    def _commit_narration(self) -> None:
        if self._held is None:
            return
        text = clip(scrub_secrets(self._held, self._secrets).strip(), NARRATION_CHARS)
        self._entries.append(_Thought(text, spoken=True))
        self._held = None
        self._dirty.set()

    def _rows(self, entries: list[_Note | _Step], now: float) -> str:
        """Steps and steered messages in the small type of a footer, a line each."""
        lines: list[str] = []
        for entry in entries:
            if isinstance(entry, _Note):
                lines.append(f"{_BULLET} <b>New message</b> {html.escape(entry.text, quote=False)}")
                continue
            line = f"{_BULLET} {entry.tool}"
            if entry.target:
                line += f" {entry.target}"
            if entry.state == "running":
                if entry.inner is not None:
                    line += f" · {entry.inner}"
                if now - entry.started >= ELAPSED_AFTER:
                    line += f" · {_format_duration(now - entry.started)}"
            elif entry.state == "stopped":
                line += " · stopped"
            line = html.escape(line, quote=False)
            # A failed step is struck through, bullet included.
            lines.append(f"<s>{line}</s>" if entry.state == "failed" else line)
        return f"<footer>{'<br>'.join(lines)}</footer>"

    def _live(self, now: float) -> str:
        """The live view as rich message HTML."""
        thoughts = [e for e in self._entries if isinstance(e, _Thought)]
        headline = html.escape(one_line(thoughts[-1].text, HEADLINE_CHARS) if thoughts else "Thinking…", quote=False)
        # The thinking block exists only in drafts.
        view = f"<tg-thinking>{headline}</tg-thinking>" if self._draft else f"<p><i>{headline}</i></p>"
        rows = [e for e in self._entries if not isinstance(e, _Thought)]
        if rows:
            parts = []
            steps = sum(isinstance(e, _Step) for e in rows)
            if steps:
                parts.append(_plural(steps, "step", "steps"))
            if len(rows) > LIVE_STEPS:
                parts.append(f"latest {LIVE_STEPS} shown")
            parts.append(_format_duration(now - self._started))
            view += f"{self._rows(rows[-LIVE_STEPS:], now)}<footer>{' · '.join(parts)}</footer>"
        return view

    def _trail(self, budget: int, now: float, *, interrupted: bool) -> str:
        """The whole turn, folded, as one line of rich message HTML: its thoughts and its steps in the
        order they happened, all in small type. When they do not all fit in `budget` bytes, the oldest
        are left out."""
        steps = [e for e in self._entries if isinstance(e, _Step)]
        failed = sum(s.state == "failed" for s in steps)
        duration = _format_duration(now - self._started)
        pending = len(brain.pending(BRAIN_DIR))
        parts = ["Stopped"] if interrupted else []
        if steps:
            parts.append(_plural(len(steps), "step", "steps"))
        if failed:
            parts.append(f"{failed} failed")
        summary = " · ".join([*parts, duration]) if parts else f"Thought for {duration}"
        if pending and self._inbox_url is not None:
            # The count links to the admin inbox, where those changes are committed or discarded.
            summary += f" · <a href=\"{html.escape(self._inbox_url, quote=True)}\">{pending} brain changes to confirm</a>"
        elif pending:
            summary += f" · {pending} brain changes to confirm"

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
        # A summary has no small type of its own; superscript is the small type an inline run can have.
        return f"<details><summary><sup>{summary}</sup></summary>{body}</details>"

    async def _write_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=self._tick)
            except asyncio.TimeoutError:
                pass
            if self._ended.is_set():
                return
            self._dirty.clear()
            # A message appears once there is something to show; a draft shows from the start.
            if not self._draft and not self._entries:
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
                can_stop=True,
                keep_on_stop=True,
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

    async def finish(self, answer: str, *, interrupted: bool) -> None:
        """Ends the live view and sends what the turn ends as: the answer, in as many messages as it
        needs, and under it the folded trail. Sends nothing when the turn has neither."""
        self._ended.set()
        self._dirty.set()
        try:
            await self._writer
        except TelegramAPIError:
            # The live view only mirrors the turn. When Telegram refuses a write to it (the user deleted
            # the message, for one), the answer is still delivered in full.
            log.exception("Live view of chat %s failed", self._chat_id)
        if self._held is not None and self._held.strip() != answer.strip():
            self._commit_narration()
        if interrupted:
            for entry in self._entries:
                if isinstance(entry, _Step) and entry.state == "running":
                    entry.state = "stopped"

        messages = answer_markdown(answer)
        if self._entries:
            now = time.monotonic()
            room = RICH_BYTES - len(messages[-1].encode("utf-8")) if messages else 0
            # Rich Markdown takes HTML: the trail is an HTML block of its own, after a blank line.
            if room >= TRAIL_MIN_BYTES:
                messages[-1] += "\n\n" + self._trail(room, now, interrupted=interrupted)
            else:
                messages.append(self._trail(RICH_BYTES, now, interrupted=interrupted))
        for markdown in messages:
            await send_api(self._bot, SendRichMessage(
                chat_id=self._chat_id,
                message_thread_id=self._topic_id,
                rich_message=InputRichMessage(markdown=markdown, skip_entity_detection=True),
            ))

        if self._message_id is not None:
            try:
                await send_api(self._bot, DeleteMessage(chat_id=self._chat_id, message_id=self._message_id))
            except TelegramAPIError:
                # The edited message is replaced by the one just sent. One the user already deleted must
                # not cost the files and notices that follow the answer.
                log.exception("Live message of chat %s was not deleted", self._chat_id)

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
