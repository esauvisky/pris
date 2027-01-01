import asyncio
import json
import logging
import time
import uuid

import httpx
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import FSInputFile

from pris.channels.telegram.format import clip, one_line, send_admin_notices, send_answer
from pris.core import brain, db, decision, skill_evals, skills, status, tool_pins, users
from pris.core.config import (
    BRAIN_DIR,
    SKILL_EVAL_CHANNEL,
    SKILLS_DIR,
    Config,
    load_config,
    load_prompt,
    scrub_secrets,
)
from pris.core.runtime import collect_turn_output, ensure_conv_dirs, is_running, start_or_steer

log = logging.getLogger("pris.cron")

# A cron turn whose final answer is exactly this token sends no text. prompts/cron.md tells the model about it.
SILENCE_TOKEN = "[SILENT]"
REFLECT_REVERT_PREFIX = "reverted disallowed brain changes: "
# What reflection sees of an open topic it may close.
TOPIC_MESSAGES = 20
TOPIC_MESSAGE_CHARS = 1000

_TOOL_SUMMARY_KEYS = (
    "command",
    "file_path",
    "path",
    "pattern",
    "query",
    "url",
    "skill",
    "target",
    "name",
    "description",
    "prompt",
)


@dataclass(frozen=True)
class ReflectionResult:
    day: str
    skipped: bool
    conversation_id: str | None
    reverted: tuple[str, ...]
    error: str | None
    # Skills reflection changed: those queued for an eval run, and those left out (no test cases, or over the cap).
    evals_queued: tuple[str, ...] = ()
    evals_skipped: tuple[str, ...] = ()


# One cron turn at a time: they share external resources, and after downtime every overdue job is due at once.
_turn_lock = asyncio.Lock()
_bot: Bot | None = None
_stop_event: asyncio.Event | None = None
_running: dict[str, asyncio.Task] = {}

_reflect_lock = asyncio.Lock()
_reflect_bot: Bot | None = None
_reflect_stop_event: asyncio.Event | None = None
_reflect_loop_running = False
_reflect_task: asyncio.Task[ReflectionResult] | None = None


async def _run_job(bot: Bot, job: dict, stop_event: asyncio.Event) -> None:
    cfg = load_config()
    try:
        chat_id, topic_id = users.resolve_telegram_target(cfg, job["deliver_chat_id"])
    except ValueError:
        # The target stopped being an account with a Telegram id after the job was created: the job does not run and the home channel is told.
        log.error(
            "Cron job %s (%s) skipped: delivery target %s not allowed",
            job["id"],
            job["name"],
            job["deliver_chat_id"],
        )
        db.mark_cron_ran(job, "error: delivery target not allowed")
        home_chat, home_topic = users.resolve_telegram_target(cfg, cfg.telegram.home_channel)
        await bot.send_message(
            chat_id=home_chat,
            message_thread_id=home_topic,
            text=f"cron {job['name']} ({job['id']}) skipped: delivery target {job['deliver_chat_id']} not allowed",
        )
        return
    owner_id = job["owner_user_id"]
    # A job with no owner (its owner was deleted, or a system turn created it) runs as the system user.
    if owner_id is None:
        actor = users.system_actor("cron", is_admin=True)
    else:
        actor = users.actor_for_user(users.get_user(owner_id))
    async with _turn_lock:
        if stop_event.is_set():
            # Not marked as run, so the job is still due after the restart.
            log.warning("Cron job %s not started: shutting down", job["id"])
            return
        log.info("Running cron job %s (%s)", job["id"], job["name"])
        db.mark_cron_ran(job, "running")
        conversation_id = str(uuid.uuid4())
        try:
            # The job's skills go into the prompt: a skill that is gone or switched off fails the run.
            loaded = [skills.read_job_skill(name) for name in job["skills"]]
            # Like a skill loaded with Skill, the frontmatter model: and effort: apply (the last one that sets
            # it wins); the job's own model wins over a skill's. None: the cron profile's.
            model = job["model"]
            effort = None
            for skill in loaded:
                if skill.model is not None and job["model"] is None:
                    model = skill.model
                if skill.effort is not None:
                    effort = skill.effort
            # The job's or a skill's model and effort win, as a chat's /model and /effort do.
            effort = await decision.turn_effort(cfg, "cron", None, job["prompt"], model=model, effort=effort)
            started = await start_or_steer(
                cfg,
                conversation_id,
                source="cron",
                # The owner; the system user for a job with no owner.
                actor=actor,
                prompt=load_prompt(
                    "cron",
                    name=job["name"],
                    prompt=job["prompt"],
                    silence_token=SILENCE_TOKEN,
                    skills="".join(
                        load_prompt("cron-skill", name=s.name, path=str(s.dir), body=s.body) + "\n\n" for s in loaded
                    ),
                ),
                images=[],
                user_event={
                    "type": "user",
                    "text": f"[cron: {job['name']}]"
                    + ("" if not loaded else f" skills: {', '.join(job['skills'])}")
                    + f"\n{job['prompt']}",
                    "images": [],
                    "files": [],
                    "at": time.time(),
                },
                model=model,
                effort=effort,
                title=job["name"],
            )
            # Counted like a Skill call, so the admin panel's skill use counts include cron jobs.
            for skill in loaded:
                db.audit(conversation_id, actor.user_id, None, "Skill", {"skill": skill.name}, None, None, None)
            out = await collect_turn_output(started)
        except Exception as e:
            if not stop_event.is_set():
                # Record the failure so a broken job does not stay due and re-fire every 15 s.
                db.mark_cron_ran(job, f"error: {type(e).__name__}: {e}"[:200])
            raise
    # The notices go out after the job's state is recorded: a failed send must not leave the job due to re-fire every 15 s.
    try:
        if stop_event.is_set() and (out.interrupted or out.error is not None):
            # Shutdown interrupts running turns, softly (an interrupted result) or by cancelling the task (an error).
            # The job keeps its "running" mark, under which it is still due after the restart.
            log.warning("Cron job %s interrupted by shutdown: %s", job["id"], out.error)
            return
        if out.error is not None:
            log.error("Cron job %s failed: %s", job["id"], out.error)
            db.mark_cron_ran(job, f"error: {out.error[:200]}")
            await bot.send_message(
                chat_id=chat_id,
                message_thread_id=topic_id,
                text=f"cron {job['name']} failed: {out.error}"[:4000],
            )
            db.mark_read(conversation_id)
            return
        try:
            # A note written before the token does not break the silence.
            if out.text.strip() and not out.text.rstrip().endswith(SILENCE_TOKEN):
                await send_answer(bot, chat_id, topic_id, out.text)
            for fp in out.files:
                await bot.send_document(chat_id=chat_id, message_thread_id=topic_id, document=FSInputFile(str(fp)))
        except Exception as e:
            # Record the failure before re-raising: otherwise the job stays due and loops every 15 s.
            db.mark_cron_ran(job, f"error: delivery: {type(e).__name__}: {e}"[:200])
            await send_admin_notices(
                bot,
                [f"cron {job['name']} ({job['id']}) delivery to {job['deliver_chat_id']} failed: {type(e).__name__}: {e}"],
            )
            raise
        # Read on Telegram, where it was just sent; a silent run has nothing to read.
        db.mark_read(conversation_id)
        # A turn somebody stopped from the web chat is not a completed run: a one-shot stays listed instead of being deleted.
        db.mark_cron_ran(job, "interrupted" if out.interrupted else "ok")
    finally:
        if out.notices:
            await send_admin_notices(bot, out.notices)


def _on_job_done(job_id: str, task: asyncio.Task) -> None:
    _running.pop(job_id)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Cron job %s raised", job_id, exc_info=exc)


def _start_job(bot: Bot, job: dict, stop_event: asyncio.Event) -> None:
    job_id = job["id"]
    task = asyncio.create_task(_run_job(bot, job, stop_event))
    _running[job_id] = task
    task.add_done_callback(lambda t, jid=job_id: _on_job_done(jid, t))


def is_scheduler_running() -> bool:
    return _bot is not None and _stop_event is not None and not _stop_event.is_set()


def running_job_ids() -> set[str]:
    return set(_running)


def run_job_now(job_id: str) -> None:
    """Starts job_id immediately in the background.
    Raises KeyError if job_id does not exist in cron_jobs.
    Raises RuntimeError if the cron scheduler is not running.
    Raises FileExistsError if job_id is already running."""
    job = db.get_cron_job(job_id)
    if job is None:
        raise KeyError(f"cron job not found: {job_id}")
    if not is_scheduler_running():
        raise RuntimeError("cron scheduler is not running")
    if job_id in _running:
        raise FileExistsError(f"cron job already running: {job_id}")
    _start_job(_bot, job, _stop_event)


async def scheduler_loop(bot: Bot, stop_event: asyncio.Event) -> None:
    global _bot, _stop_event
    _bot = bot
    _stop_event = stop_event
    status.set_channel_state("cron", "up")
    log.info("Cron scheduler started")
    stopping = asyncio.create_task(stop_event.wait())
    try:
        try:
            while not stop_event.is_set():
                for job in db.due_cron_jobs():
                    if job["id"] in _running:
                        continue
                    _start_job(bot, job, stop_event)
                await asyncio.wait({stopping}, timeout=15.0)
        finally:
            stopping.cancel()
        # Jobs whose turn the shutdown interrupted still record their status and deliver before the bot session closes.
        if _running:
            await asyncio.wait(list(_running.values()))
    finally:
        _bot = None
        _stop_event = None
        status.set_channel_state("cron", "down")


def format_day_transcripts(cfg: Config, start_ts: float, end_ts: float) -> tuple[str, int]:
    """Formats turns whose user event timestamp satisfies start_ts <= at < end_ts across all
    conversations from db.conversations_in_window(start_ts, end_ts, exclude_sources=('reflect', 'skill-eval')).
    Leaves out conversations of somebody who no longer resolves to an actor.
    Scrubs cfg.secret_values() from the output. Returns (markdown_text, conversation_count)."""
    # Reflection's own runs and skill eval test turns are not the household's conversations.
    convs = db.conversations_in_window(start_ts, end_ts, exclude_sources=("reflect", SKILL_EVAL_CHANNEL))
    sections: list[str] = []
    for conv in convs:
        try:
            actor = users.actor_for_id(conv["user_id"])
        except KeyError:
            # A deleted account: nobody to learn about.
            continue
        events = db.conversation_events(conv["id"])
        turns: list[list[dict]] = []
        current: list[dict] | None = None
        for ev in events:
            if ev["type"] == "user":
                current = [ev]
                turns.append(current)
            elif current is not None:
                current.append(ev)
        window_turns = [t for t in turns if start_ts <= t[0]["at"] < end_ts]
        if not window_turns:
            continue
        first_ts = datetime.fromtimestamp(window_turns[0][0]["at"], tz=cfg.timezone).strftime("%Y-%m-%d %H:%M %Z")
        # None: a system actor has no profile file.
        profile = "none" if actor.profile_path is None else actor.profile_path
        lines = [f"## [{conv['source']}] {actor.name} - {conv['title']} ({conv['id']}, {first_ts}) [profile: {profile}]"]
        for turn in window_turns:
            user_ev = turn[0]
            user_ts = datetime.fromtimestamp(user_ev["at"], tz=cfg.timezone).strftime("%Y-%m-%d %H:%M")
            attachments = [f["name"] for f in user_ev["files"]] + [f"image:{img}" for img in user_ev["images"]]
            att_note = f" [attachments: {', '.join(attachments)}]" if attachments else ""
            lines.append(f"### User ({user_ts}){att_note}")
            if user_ev["text"].strip():
                lines.append(user_ev["text"].strip())
            for ev in turn[1:]:
                etype = ev["type"]
                if etype == "text":
                    if ev["agent"] is None and ev["text"].strip():
                        lines.append(f"**Assistant:**\n{ev['text'].strip()}")
                elif etype == "tool_use":
                    prefix = "" if ev["agent"] is None else "[subagent] "
                    name = ev["name"]
                    inp = ev["input"]
                    if isinstance(inp, dict) and inp:
                        parts: list[str] = []
                        for key in _TOOL_SUMMARY_KEYS:
                            if key in inp and inp[key] not in (None, ""):
                                val = inp[key]
                                rendered = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                                parts.append(f"{key}={one_line(rendered, 140)}")
                                if len(parts) >= 2:
                                    break
                        if not parts:
                            parts.append(one_line(json.dumps(inp, ensure_ascii=False), 180))
                        summary = f"{prefix}{name}({', '.join(parts)})"
                    else:
                        summary = f"{prefix}{name}()"
                    lines.append(f"- Tool: `{summary}`")
                elif etype == "tool_result":
                    if ev["is_error"]:
                        body = clip(ev["content"].strip(), 500)
                        lines.append(f"- Tool error: {body if body else '(empty)'}")
                elif etype == "question":
                    q_text = ev["question"].strip()
                    if ev["options"] is not None and ev["options"]:
                        # Question events stored before options had descriptions list plain labels.
                        opts = ", ".join(o if isinstance(o, str) else o["label"] for o in ev["options"])
                        lines.append(f"- Question asked: {q_text} (options: {opts})")
                    else:
                        lines.append(f"- Question asked: {q_text}")
                elif etype == "question_answered":
                    q_status = ev["status"]
                    if q_status == "answered":
                        ans = "" if ev["answer"] is None else ev["answer"].strip()
                        lines.append(f"- User answer: {ans}")
                    elif q_status == "cancelled":
                        lines.append("- Question cancelled")
                    elif q_status == "timeout":
                        lines.append("- Question timed out")
                    else:
                        raise ValueError(f"unexpected question_answered status: {q_status!r}")
                elif etype == "approval":
                    lines.append(f"- Purchase approval asked: {ev['summary']} (R$ {ev['amount']:.2f})")
                elif etype == "approval_decided":
                    # decided_by is None on a timeout.
                    by = "" if ev["decided_by"] is None else f" by {ev['decided_by']}"
                    lines.append(f"- Purchase approval {ev['status']}{by}")
                elif etype == "brain":
                    lines.append(f"- Brain changed: {', '.join(ev['files'])}")
                elif etype == "error":
                    lines.append(f"- Error: {ev['message']}")
                elif etype == "notice":
                    lines.append(f"- Notice: {ev['text']}")
                elif etype == "result" and ev["interrupted"]:
                    # A stopped request is not a request still open.
                    lines.append("- Turn stopped before it finished")
                elif etype == "result" and ev["is_error"]:
                    if ev["errors"]:
                        msg = "; ".join(ev["errors"])
                    elif ev["result"]:
                        msg = ev["result"]
                    else:
                        msg = ev["subtype"]
                    lines.append(f"- Turn failed: {msg}")
        sections.append("\n\n".join(lines))
    if not sections:
        return "", 0
    return scrub_secrets("\n\n---\n\n".join(sections), cfg.secret_values()), len(sections)


def topic_section(cfg: Config, name: str, conversation_id: str, created_at: float, last_activity_at: float, score: str) -> str:
    """One topic of topics.md: its header and newest messages. score is ", CLOSE <p>" or ""."""
    tz = cfg.timezone
    started = datetime.fromtimestamp(created_at, tz).strftime("%Y-%m-%d")
    last = datetime.fromtimestamp(last_activity_at, tz).strftime("%Y-%m-%d")
    lines = [f"## {name} ({conversation_id}) started {started}, last message {last}{score}"]
    lines.extend(
        f"{role}: {one_line(text, TOPIC_MESSAGE_CHARS)}"
        for role, text in db.recent_topic_messages(conversation_id, TOPIC_MESSAGES)
    )
    return "\n".join(lines)


def reflection_views(cfg: Config, reflect_conversation_id: str, offered: list[tuple[str, str]]) -> tuple[str, str]:
    """(transcripts.md, topics.md) as a reflection run would read them now, in the current format: the transcripts
    of the 24 hours before the run started and the topics it was offered (name, conversation_id). For seeding a
    reflection eval from a past night."""
    started_at = db.get_conversation(reflect_conversation_id)["created_at"]
    transcripts, _ = format_day_transcripts(cfg, started_at - 86400.0, started_at)
    sections = []
    for name, cid in offered:
        conv = db.get_conversation(cid)
        sections.append(topic_section(cfg, name, cid, conv["created_at"], conv["last_activity_at"], ""))
    return transcripts, scrub_secrets("\n\n".join(sections), cfg.secret_values())


async def topics_to_review(cfg: Config, work_dir: Path) -> str:
    """The reflect-topics block that offers the live bot-DM topics for closing, their newest messages written
    to `work_dir`/topics.md; "" when there is none to offer. With the decision model's close use on, only the
    topics it scores at its threshold or above are offered."""
    # Topics exist only in Telegram threaded mode, which is optional by design.
    if cfg.telegram is None or not cfg.telegram.topics:
        return ""
    now = time.time()
    topics = [t for t in db.live_dm_topics() if not is_running(t["conversation_id"])]
    # The option is optional by design: without it every topic is offered.
    threshold = cfg.channels["reflect"].close_topic_probability
    scores: dict[str, float] = {}
    if threshold is not None:
        try:
            for topic in topics:
                scores[topic["conversation_id"]] = await decision.topic_close_probability(cfg, topic, now)
        except decision.Unavailable as e:
            log.warning("%s; offering all %d live topics to reflection", e, len(topics))
            threshold = None
            scores.clear()
        else:
            topics = [t for t in topics if scores[t["conversation_id"]] >= threshold]
    if not topics:
        return ""
    sections = [
        topic_section(cfg, topic["name"], topic["conversation_id"], topic["created_at"], topic["last_activity_at"],
                      "" if threshold is None else f", CLOSE {scores[topic['conversation_id']]:.2f}")
        for topic in topics
    ]
    path = work_dir / "topics.md"
    path.write_text(scrub_secrets("\n\n".join(sections), cfg.secret_values()), encoding="utf-8")
    log.info("Reflection offers %d open topics for closing", len(topics))
    return "\n\n" + load_prompt(
        "reflect-topics",
        topics_path=str(path),
        count=str(len(topics)),
        filter="" if threshold is None else load_prompt("reflect-topics-filter", threshold=f"{threshold:.2f}"),
    )


async def run_reflection(bot: Bot | None = None, *, day: date | None = None) -> ReflectionResult:
    """Runs nightly reflection once (serialized by an internal asyncio.Lock)."""
    async with _reflect_lock:
        cfg = load_config()
        tz = cfg.timezone
        if day is not None:
            start_dt = datetime(day.year, day.month, day.day, tzinfo=tz)
            next_day = day + timedelta(days=1)
            end_dt = datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz)
            start_ts = start_dt.timestamp()
            end_ts = end_dt.timestamp()
            label = day.isoformat()
        else:
            now_dt = datetime.now(tz)
            end_ts = now_dt.timestamp()
            start_ts = end_ts - 86400.0
            label = now_dt.date().isoformat()

        transcripts, count = format_day_transcripts(cfg, start_ts, end_ts)
        if count == 0:
            log.info("Nightly reflection %s skipped: no conversations in window", label)
            return ReflectionResult(
                day=label,
                skipped=True,
                conversation_id=None,
                reverted=(),
                error=None,
            )

        conversation_id = str(uuid.uuid4())
        conv_dir = ensure_conv_dirs(conversation_id)
        transcripts_path = conv_dir / "work" / "transcripts.md"
        transcripts_path.write_text(transcripts, encoding="utf-8")

        shipped = sorted(brain.shipped_skill_names())
        prompt = load_prompt(
            "reflect",
            day=label,
            transcripts_path=str(transcripts_path),
            brain=str(BRAIN_DIR),
            users=str(BRAIN_DIR / "users"),
            skills=str(SKILLS_DIR),
            shipped_skills=", ".join(shipped) if shipped else "none",
        ) + await topics_to_review(cfg, conv_dir / "work")
        log.info("Running nightly reflection %s (%d conversations, %s)", label, count, conversation_id)
        effort = await decision.turn_effort(cfg, "reflect", None, prompt, model=None, effort=None)
        started = await start_or_steer(
            cfg,
            conversation_id,
            source="reflect",
            actor=users.system_actor("reflect", is_admin=True),
            prompt=prompt,
            images=[],
            user_event={
                "type": "user",
                "text": f"[reflect: {label}] ({count} conversations)",
                "images": [],
                "files": [],
                "at": time.time(),
            },
            model=None,
            effort=effort,
            title=f"reflection {label}",
        )
        out = await collect_turn_output(started)

        reverted_items: list[str] = []
        for notice in out.notices:
            if notice.startswith(REFLECT_REVERT_PREFIX):
                tail = notice.removeprefix(REFLECT_REVERT_PREFIX)
                reverted_items.extend(part.strip() for part in tail.split(",") if part.strip())
        reverted = tuple(reverted_items)

        reports: list[str] = []
        try:
            reports.extend(f"tools in the prompt, {change}" for change in await tool_pins.choose(cfg))
        except (httpx.HTTPError, ValueError) as e:
            # The pins stay as they were; reflection itself is done.
            log.exception("Choosing the pinned tools failed")
            reports.append(f"choosing the tools in the prompt failed: {type(e).__name__}: {e}")

        # Telegram is optional by design: reflection reports go to the admins' DMs when Telegram is configured.
        if bot is not None and cfg.telegram is not None and (out.error is not None or reverted or reports):
            if out.error is not None:
                reports.append(f"reflection {label} failed: {out.error}")
            if reverted:
                reports.append(f"reflection {label}: reverted disallowed brain changes: {', '.join(reverted)}")
            await send_admin_notices(bot, reports)

        queued, skipped = queue_reflection_evals(cfg, conversation_id)
        return ReflectionResult(
            day=label,
            skipped=False,
            conversation_id=conversation_id,
            reverted=reverted,
            error=out.error,
            evals_queued=queued,
            evals_skipped=skipped,
        )


def queue_reflection_evals(cfg: Config, conversation_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Queues an eval run for each skill the reflection turn changed that has test cases, up to
    reflection.skill_evals. Returns (queued, skipped); a skipped skill is logged with why."""
    changed = skill_evals.changed_skills(db.conversation_events(conversation_id))
    # A run started by hand works without a reflection section: then no eval runs follow it.
    cap = 0 if cfg.reflection is None else cfg.reflection.skill_evals
    queued: list[str] = []
    skipped: list[str] = []
    for name in changed:
        if len(queued) >= cap:
            log.info("Reflection %s: no eval run for %s, over the cap of %d", conversation_id, name, cap)
            skipped.append(name)
            continue
        try:
            skill_evals.require_runnable(name)
        except (ValueError, FileNotFoundError) as e:
            log.info("Reflection %s: no eval run for %s: %s", conversation_id, name, e)
            skipped.append(name)
            continue
        db.queue_skill_eval(name, "reflect", "reflect")
        queued.append(name)
    return tuple(queued), tuple(skipped)


def is_reflection_running() -> bool:
    """True while a reflection run task is active."""
    return (_reflect_task is not None and not _reflect_task.done()) or _reflect_lock.locked()


def _on_reflection_done(task: asyncio.Task[ReflectionResult]) -> None:
    global _reflect_task
    if _reflect_task is task:
        _reflect_task = None
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Nightly reflection raised", exc_info=exc)


def _launch_reflection(bot: Bot | None) -> None:
    global _reflect_task
    task = asyncio.create_task(run_reflection(bot), name="reflection-run")
    _reflect_task = task
    task.add_done_callback(_on_reflection_done)


def start_reflection_now() -> None:
    """Starts run_reflection in the background (called by POST /api/admin/reflection/run).
    Raises RuntimeError if reflection_loop is not running.
    Raises FileExistsError if a reflection run is already in progress."""
    if not _reflect_loop_running or _reflect_stop_event is None or _reflect_stop_event.is_set():
        raise RuntimeError("reflection loop is not running")
    if is_reflection_running():
        raise FileExistsError("reflection is already running")
    _launch_reflection(_reflect_bot)


def _next_reflection_at(at: str, tz: ZoneInfo, now: float) -> float:
    hour_s, minute_s = at.split(":")
    hour, minute = int(hour_s), int(minute_s)
    now_dt = datetime.fromtimestamp(now, tz=tz)
    candidate = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate.timestamp() <= now:
        next_day = now_dt.date() + timedelta(days=1)
        candidate = datetime(next_day.year, next_day.month, next_day.day, hour, minute, tzinfo=tz)
    return candidate.timestamp()


async def reflection_loop(bot: Bot | None, stop_event: asyncio.Event) -> None:
    """Always-running supervisor loop (independent of cron.enabled)."""
    global _reflect_bot, _reflect_stop_event, _reflect_loop_running
    _reflect_bot = bot
    _reflect_stop_event = stop_event
    _reflect_loop_running = True
    log.info("Reflection loop started")
    stopping = asyncio.create_task(stop_event.wait())
    last_schedule: tuple[str, str] | None = None
    next_run_at: float | None = None
    try:
        try:
            while not stop_event.is_set():
                cfg = load_config()
                if cfg.reflection is None or not cfg.reflection.enabled:
                    last_schedule = None
                    next_run_at = None
                else:
                    schedule = (cfg.reflection.at, cfg.timezone.key)
                    now = time.time()
                    if schedule != last_schedule:
                        status.set_channel_state("reflect", "up", f"at {cfg.reflection.at}")
                        last_schedule = schedule
                        next_run_at = _next_reflection_at(cfg.reflection.at, cfg.timezone, now)
                    if next_run_at is not None and now >= next_run_at:
                        next_run_at = _next_reflection_at(cfg.reflection.at, cfg.timezone, now)
                        if not is_reflection_running():
                            _launch_reflection(bot)
                await asyncio.wait({stopping}, timeout=15.0)
        finally:
            stopping.cancel()
        if _reflect_task is not None and not _reflect_task.done():
            await asyncio.wait({_reflect_task})
    finally:
        _reflect_loop_running = False
        _reflect_bot = None
        _reflect_stop_event = None
        status.set_channel_state("reflect", "down")
