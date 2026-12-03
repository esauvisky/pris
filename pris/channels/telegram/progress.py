import asyncio
import html
import logging
import time

from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import LinkPreviewOptions

from pris.channels.telegram.format import (
    MAX_TG_LEN,
    clip,
    one_line,
    rendered_tg_len,
    scrub_secrets,
    send_api,
)
from pris.core.config import Config

log = logging.getLogger("pris.telegram.progress")

# Seconds between two writes of a progress message: Telegram rate-limits edits.
EDIT_INTERVAL = 2.0
# Character cap per thinking paragraph or narration block inside the progress quote.
THOUGHT_CHARS = 700
LINE_CHARS = 500
ACTIVE_DESC_CHARS = 120
# Room kept in a progress message for the summary line and omitted-paragraphs note.
HEADER_ROOM = 160

QUOTE_EXPANDED = "<blockquote>"
QUOTE_COLLAPSED = "<blockquote expandable>"
QUOTE_CLOSE = "</blockquote>"

_TRACKED_TOOLS = frozenset({"Agent", "Bash", "Monitor"})


def _who(ev: dict) -> str:
    # "agent" is None for the main agent, else the id of the Agent call that spawned the subagent.
    return "" if ev["agent"] is None else "[subagent] "


def _task_kind(value: str | None) -> str:
    # task_type is optional on SDK progress/notification task messages.
    if value is None:
        return "task"
    low = value.lower()
    if low == "agent" or "agent" in low or "teammate" in low:
        return "subagent"
    if low == "bash" or "bash" in low or "shell" in low:
        return "shell"
    if low == "monitor" or "monitor" in low:
        return "monitor"
    return "task"


def _tool_description(name: str, tool_input: dict) -> str:
    # Tool input fields are optional and vary by tool (description/command on Bash/Monitor, description/prompt on Agent).
    for key in ("description", "command", "prompt"):
        val = tool_input.get(key)
        if isinstance(val, str):
            first = next((line.strip() for line in val.splitlines() if line.strip()), "")
            if first:
                return first
    return name


def _plural(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


def _format_duration(seconds: float) -> str:
    secs = max(1, round(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    return f"{mins}m {rem}s" if rem else f"{mins}m"


class Progress:
    """The one message that shows thinking paragraphs in an expanded blockquote with a summary line
    at the top while the turn runs. On finish(), it collapses into an expandable blockquote and
    places the reply right below it in the same message when it fits."""

    def __init__(self, bot: Bot, chat_id: int, topic_id: int | None, cfg: Config) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._topic_id = topic_id
        self._secrets = cfg.secret_values()
        self._started = time.monotonic()
        self._paragraphs: list[str] = []
        self._thought_count = 0
        self._tool_count = 0
        self._tool_errors = 0
        self._subagent_count = 0
        self._counted_subagents: set[str] = set()
        self._active: dict[str, dict] = {}
        # The newest text of the main agent. It becomes a narration paragraph when anything follows it;
        # the text a turn ends with is the answer.
        self._held: str | None = None
        self._seen_user = False
        self._message_id: int | None = None
        self._shown = ""
        self._dirty = asyncio.Event()
        self._ended = asyncio.Event()
        self._writer = asyncio.create_task(self._write_loop())

    def _count_subagent(self, key: str, tool_use_id: str | None) -> None:
        already = key in self._counted_subagents or (
            tool_use_id is not None and tool_use_id in self._counted_subagents
        )
        self._counted_subagents.add(key)
        if tool_use_id is not None:
            self._counted_subagents.add(tool_use_id)
        if not already:
            self._subagent_count += 1

    def add(self, ev: dict) -> None:
        """Takes one event of the turn. No I/O happens here."""
        match ev["type"]:
            case "thinking":
                self._commit_narration()
                self._thought_count += 1
                thought = one_line(scrub_secrets(ev["text"], self._secrets), THOUGHT_CHARS)
                who = html.escape(_who(ev), quote=False)
                para = f"<i>{who}{html.escape(thought, quote=False)}</i>" if thought else f"<i>{who}thinking…</i>"
                self._paragraphs.append(para)
                self._dirty.set()
            case "tool_use":
                self._commit_narration()
                self._tool_count += 1
                name = ev["name"]
                if ev["agent"] is None and name in _TRACKED_TOOLS:
                    kind = _task_kind(name)
                    self._active[ev["id"]] = {
                        "tool_use_id": ev["id"],
                        "kind": kind,
                        "description": _tool_description(name, ev["input"]),
                        "last_tool": None,
                        "status": "running",
                    }
                    if kind == "subagent":
                        self._count_subagent(ev["id"], ev["id"])
                    self._dirty.set()
                elif ev["agent"] is not None:
                    for entry in self._active.values():
                        if entry["tool_use_id"] == ev["agent"]:
                            entry["last_tool"] = name
                            self._dirty.set()
                            break
                elif self._paragraphs or self._active or self._message_id is not None:
                    self._dirty.set()
            case "tool_result":
                changed = False
                if ev["is_error"]:
                    self._tool_errors += 1
                    changed = True
                if ev["tool_use_id"] in self._active:
                    del self._active[ev["tool_use_id"]]
                    changed = True
                if changed and (self._paragraphs or self._active or self._message_id is not None):
                    self._dirty.set()
            case "task":
                phase = ev["phase"]
                task_id = ev["task_id"]
                tool_use_id = ev["tool_use_id"]
                if phase == "done":
                    removed = self._active.pop(task_id, None) is not None
                    if tool_use_id is not None and self._active.pop(tool_use_id, None) is not None:
                        removed = True
                    if removed and (self._paragraphs or self._active or self._message_id is not None):
                        self._dirty.set()
                elif phase in ("started", "progress", "updated"):
                    self._commit_narration()
                    migrated = (
                        self._active.pop(tool_use_id, None)
                        if tool_use_id is not None and tool_use_id != task_id
                        else None
                    )
                    existing = self._active.get(task_id)
                    task_type = ev["task_type"]
                    description = ev["description"]
                    if existing is not None:
                        entry = existing
                    elif migrated is not None:
                        entry = migrated
                        self._active[task_id] = entry
                    else:
                        kind = _task_kind(task_type)
                        entry = {
                            "tool_use_id": tool_use_id,
                            "kind": kind,
                            # description is optional on SDK progress/update task messages.
                            "description": description if description else kind,
                            "last_tool": None,
                            "status": "running",
                        }
                        self._active[task_id] = entry
                    if tool_use_id is not None and entry["tool_use_id"] is None:
                        entry["tool_use_id"] = tool_use_id
                    if task_type is not None:
                        entry["kind"] = _task_kind(task_type)
                    if description:
                        entry["description"] = description
                    if ev["last_tool"] is not None:
                        entry["last_tool"] = ev["last_tool"]
                    if ev["status"] is not None:
                        entry["status"] = ev["status"]
                    if entry["kind"] == "subagent":
                        self._count_subagent(task_id, entry["tool_use_id"])
                    self._dirty.set()
            case "text" if ev["text"].strip() and ev["agent"] is None:
                self._commit_narration()
                self._held = ev["text"]
            case "text" if ev["text"].strip():
                self._commit_narration()
                line = one_line(scrub_secrets(ev["text"], self._secrets), LINE_CHARS)
                who = html.escape(_who(ev), quote=False)
                self._paragraphs.append(f"{who}{html.escape(line, quote=False)}")
                self._dirty.set()
            # The first user event is the message this turn answers; a later one was steered into it.
            case "user" if self._seen_user:
                self._commit_narration()
                line = one_line(ev["text"], LINE_CHARS)
                self._paragraphs.append(f"<b>» new message:</b> {html.escape(line, quote=False)}")
                self._dirty.set()
            case "user":
                self._seen_user = True

    def _commit_narration(self) -> None:
        if self._held is not None:
            text = scrub_secrets(self._held, self._secrets)
            lines = [clip(line.rstrip(), LINE_CHARS) for line in text.splitlines() if line.strip()]
            if lines:
                self._paragraphs.append(html.escape("\n".join(lines), quote=False))
            self._held = None
            self._dirty.set()

    def _active_lines(self) -> list[str]:
        lines: list[str] = []
        for entry in self._active.values():
            desc = one_line(scrub_secrets(entry["description"], self._secrets), ACTIVE_DESC_CHARS)
            line = f"▸ {entry['kind']}: {html.escape(desc, quote=False)}"
            if entry["last_tool"] is not None:
                line += f" (<code>{html.escape(entry['last_tool'], quote=False)}</code>)"
            lines.append(line)
        return lines

    def _summary(self, *, finished: bool, interrupted: bool = False) -> str:
        if finished and interrupted:
            lead = "⏹ <b>stopped</b>"
        elif finished:
            lead = "✦ <b>thought</b>"
        else:
            lead = "⏳ <b>thinking</b>"
        parts = [lead]
        if self._thought_count > 1:
            parts.append(_plural(self._thought_count, "step", "steps"))
        if self._subagent_count:
            parts.append(_plural(self._subagent_count, "subagent", "subagents"))
        if self._tool_count:
            tool_part = _plural(self._tool_count, "action", "actions")
            if self._tool_errors:
                tool_part += f" ({_plural(self._tool_errors, 'error', 'errors')})"
            parts.append(tool_part)
        parts.append(_format_duration(time.monotonic() - self._started))
        return " · ".join(parts)

    def _render_quote(self, *, collapsed: bool, budget: int, interrupted: bool = False) -> str:
        header = self._summary(finished=collapsed, interrupted=interrupted)
        active_block = "\n".join(self._active_lines()) if not collapsed and self._active else ""
        room = budget - HEADER_ROOM - (rendered_tg_len(active_block) + 2 if active_block else 0)
        kept: list[str] = []
        for para in reversed(self._paragraphs):
            cost = rendered_tg_len(para) + 2
            if kept and room - cost < 0:
                break
            if not kept and active_block and room - cost < 0:
                break
            room -= cost
            kept.append(para)
        dropped = len(self._paragraphs) - len(kept)
        parts = [header]
        if dropped:
            parts.append(f"<i>… {dropped} earlier omitted</i>")
        parts.extend(reversed(kept))
        if active_block:
            parts.append(active_block)
        opener = QUOTE_COLLAPSED if collapsed else QUOTE_EXPANDED
        return f"{opener}" + "\n\n".join(parts) + QUOTE_CLOSE

    async def _write_loop(self) -> None:
        while True:
            await self._dirty.wait()
            if self._ended.is_set():
                return
            self._dirty.clear()
            if not self._paragraphs and not self._active and self._message_id is None:
                continue
            await self._write(self._render_quote(collapsed=False, budget=MAX_TG_LEN))
            # Nothing more is written for EDIT_INTERVAL, unless the turn ends first.
            try:
                await asyncio.wait_for(self._ended.wait(), timeout=EDIT_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def _write(self, text: str) -> None:
        """Makes the Telegram message show `text`: creates it on the first write, edits it afterwards."""
        if text == self._shown:
            return
        if self._message_id is None:
            sent = await send_api(self._bot, SendMessage(
                chat_id=self._chat_id,
                message_thread_id=self._topic_id,
                text=text,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                disable_notification=True,
            ))
            self._message_id = sent.message_id
        else:
            await send_api(self._bot, EditMessageText(
                chat_id=self._chat_id,
                message_id=self._message_id,
                text=text,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ))
        self._shown = text

    async def finish(self, answer: str, answer_msgs: list[str], *, interrupted: bool = False) -> list[str]:
        """Stops live updates, collapses the blockquote, and appends the reply below it in the same
        message when it fits. Returns any remaining answer messages that still need to be sent."""
        self._ended.set()
        self._dirty.set()
        await self._writer
        self._active.clear()
        if self._held is not None and self._held.strip() != answer.strip():
            self._commit_narration()
        if not self._paragraphs and self._message_id is None:
            return answer_msgs
        if answer_msgs:
            first_len = rendered_tg_len(answer_msgs[0])
            quote_budget = MAX_TG_LEN - first_len - 2
            if quote_budget >= HEADER_ROOM + 200:
                quote = self._render_quote(collapsed=True, budget=quote_budget, interrupted=interrupted)
                combined = f"{quote}\n\n{answer_msgs[0]}"
                if rendered_tg_len(combined) <= MAX_TG_LEN:
                    await self._write(combined)
                    return answer_msgs[1:]
        await self._write(self._render_quote(collapsed=True, budget=MAX_TG_LEN, interrupted=interrupted))
        return answer_msgs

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
