"""Skill eval runs (channel skill-eval): each queued run takes a skill's test cases and, for each case, runs a
contained turn with the skill, one without it, and a grader turn that judges both transcripts against the case's
expectations. Every turn is a conversation of its own (source skill-eval, admin #history). One run at a time."""
import asyncio
import json
import logging
import time
import uuid

from pris.channels.telegram.format import clip
from pris.core import db, decision, skill_evals, status, users
from pris.core.config import SKILL_EVAL_CHANNEL, Config, load_config, load_prompt, scrub_secrets
from pris.core.runtime import collect_turn_output, ensure_conv_dirs, start_or_steer

log = logging.getLogger("pris.skill_eval")

# How often the loop looks for a queued run when idle, in seconds.
POLL_SECONDS = 5.0
TOOL_INPUT_CHARS = 400
TOOL_ERROR_CHARS = 500


def transcript(conversation_id: str) -> str:
    """One eval turn as the grader reads it: the task, every tool call with its input, failed tool results and the
    answers. Secrets are scrubbed."""
    lines: list[str] = []
    for ev in db.conversation_events(conversation_id):
        etype = ev["type"]
        if etype == "user":
            # "prompt" is stored only when the text the model got differs from the event's text.
            lines.append(f"### Task\n{ev['prompt'] if 'prompt' in ev else ev['text']}")
        elif etype == "text" and ev["text"].strip():
            who = "Assistant" if ev["agent"] is None else "Subagent"
            lines.append(f"**{who}:**\n{ev['text'].strip()}")
        elif etype == "tool_use":
            who = "" if ev["agent"] is None else "[subagent] "
            lines.append(f"- Tool: {who}`{ev['name']}` {clip(json.dumps(ev['input'], ensure_ascii=False), TOOL_INPUT_CHARS)}")
        elif etype == "tool_result" and ev["is_error"]:
            lines.append(f"- Tool error: {clip(ev['content'].strip(), TOOL_ERROR_CHARS)}")
        elif etype == "notice":
            lines.append(f"- Notice: {ev['text']}")
        elif etype == "error":
            lines.append(f"- Error: {ev['message']}")
    return scrub_secrets("\n\n".join(lines), load_config().secret_values())


def skill_loaded(conversation_id: str, skill: str) -> bool:
    """True when the turn loaded `skill` through the Skill tool."""
    return any(
        ev["type"] == "tool_use" and ev["name"] == "Skill" and ev["input"]["skill"] == skill
        for ev in db.conversation_events(conversation_id)
    )


async def _turn(
    cfg: Config, *, title: str, prompt: str, effort: str | None, exclude_skills: tuple[str, ...]
) -> tuple[str, str | None]:
    """Runs one contained turn in a new conversation. Returns (conversation_id, error or None)."""
    conversation_id = str(uuid.uuid4())
    started = await start_or_steer(
        cfg,
        conversation_id,
        source=SKILL_EVAL_CHANNEL,
        actor=users.system_actor(SKILL_EVAL_CHANNEL, is_admin=True),
        prompt=prompt,
        images=[],
        user_event={"type": "user", "text": title, "images": [], "files": [], "at": time.time()},
        model=None,
        effort=effort,
        title=title,
        exclude_skills=exclude_skills,
    )
    out = await collect_turn_output(started)
    return conversation_id, out.error if out.error is not None else (None if out.text.strip() else "the turn gave no answer")


def parse_grade(text: str, expectations: tuple[str, ...]) -> list[dict]:
    """The grader's answer: a JSON object (a ```json fence around it is allowed) with one verdict per expectation, in
    order. ValueError when it is not that."""
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0]
    raw = json.loads(body)
    if not isinstance(raw, dict) or "expectations" not in raw or not isinstance(raw["expectations"], list):
        raise ValueError("grader answer must be an object with an 'expectations' list")
    verdicts = raw["expectations"]
    if len(verdicts) != len(expectations):
        raise ValueError(f"grader judged {len(verdicts)} expectations, the case has {len(expectations)}")
    out: list[dict] = []
    for text_, verdict in zip(expectations, verdicts):
        if (
            not isinstance(verdict, dict)
            or not {"with_skill", "without_skill", "evidence"} <= set(verdict)
            or not isinstance(verdict["with_skill"], bool)
            or not isinstance(verdict["without_skill"], bool)
            or not isinstance(verdict["evidence"], str)
        ):
            raise ValueError(f"grader verdict for {text_!r} needs booleans with_skill, without_skill and a string evidence")
        out.append({"text": text_, "with_skill": verdict["with_skill"], "without_skill": verdict["without_skill"],
                    "evidence": verdict["evidence"]})
    return out


async def _grade(cfg: Config, skill: str, case: skill_evals.EvalCase, with_id: str, without_id: str) -> tuple[str, list[dict]]:
    """Runs the grader turn. Returns (its conversation_id, verdicts). ValueError when its answer cannot be read."""
    conversation_id = str(uuid.uuid4())
    work = ensure_conv_dirs(conversation_id) / "work"
    with_path, without_path = work / "with-skill.md", work / "without-skill.md"
    with_path.write_text(transcript(with_id), encoding="utf-8")
    without_path.write_text(transcript(without_id), encoding="utf-8")
    prompt = load_prompt(
        "skill-eval-grade",
        skill=skill,
        case=case.name,
        prompt=case.prompt,
        expectations="\n".join(f"{i + 1}. {e}" for i, e in enumerate(case.expectations)),
        with_path=str(with_path),
        without_path=str(without_path),
    )
    title = f"skill eval {skill}/{case.name}: grade"
    effort = await decision.turn_effort(cfg, SKILL_EVAL_CHANNEL, None, prompt, model=None, effort=None)
    started = await start_or_steer(
        cfg,
        conversation_id,
        source=SKILL_EVAL_CHANNEL,
        actor=users.system_actor(SKILL_EVAL_CHANNEL, is_admin=True),
        prompt=prompt,
        images=[],
        user_event={"type": "user", "text": title, "images": [], "files": [], "at": time.time()},
        model=None,
        effort=effort,
        title=title,
    )
    out = await collect_turn_output(started)
    if out.error is not None:
        raise ValueError(f"grader turn failed: {out.error}")
    return conversation_id, parse_grade(out.text, case.expectations)


def _part(conversation_id: str, error: str | None) -> dict:
    return {"conversation_id": conversation_id, "error": error, "usage": db.conversation_usage(conversation_id)}


async def run_case(cfg: Config, skill: str, case: skill_evals.EvalCase) -> dict:
    """Runs one case: with the skill, without it, then the grader. The two runs get the same task text."""
    prompt = load_prompt("skill-eval-case", skill=skill, case=case.name, prompt=case.prompt)
    # One effort for both runs, so they differ only by the skill.
    effort = await decision.turn_effort(cfg, SKILL_EVAL_CHANNEL, None, prompt, model=None, effort=None)
    with_id, with_error = await _turn(
        cfg, title=f"skill eval {skill}/{case.name}: with skill", prompt=prompt, effort=effort, exclude_skills=()
    )
    without_id, without_error = await _turn(
        cfg, title=f"skill eval {skill}/{case.name}: without skill", prompt=prompt, effort=effort, exclude_skills=(skill,)
    )
    grader_id, verdicts = await _grade(cfg, skill, case, with_id, without_id)
    return {
        "name": case.name,
        "prompt": case.prompt,
        "with_skill": _part(with_id, with_error) | {"skill_loaded": skill_loaded(with_id, skill)},
        "without_skill": _part(without_id, without_error),
        "grader": _part(grader_id, None),
        "expectations": verdicts,
    }


async def execute(run: dict) -> None:
    """Runs a claimed run to its end and stores the outcome: done with every case, or failed with the cases that
    finished before the failure."""
    skill = run["skill"]
    cfg = load_config()
    cases_done: list[dict] = []
    try:
        cases = skill_evals.require_runnable(skill)
        for case in cases:
            log.info("Skill eval %s (%s): case %s", skill, run["id"], case.name)
            cases_done.append(await run_case(cfg, skill, case))
    except Exception as e:
        # The loop must outlive one bad run: the run is marked failed with its reason, and the error is logged.
        log.exception("Skill eval run %s of %s failed", run["id"], skill)
        partial = {"cases": cases_done, "summary": skill_evals.summarize(cases_done)} if cases_done else None
        db.fail_skill_eval(run["id"], f"{type(e).__name__}: {e}", partial)
        return
    db.finish_skill_eval(run["id"], {"cases": cases_done, "summary": skill_evals.summarize(cases_done)})
    log.info("Skill eval run %s of %s done", run["id"], skill)


async def eval_loop(stop_event: asyncio.Event) -> None:
    """Always-running loop: takes queued runs one at a time, skill evals before reflection evals. Runs left running
    by a restart are marked failed."""
    # Imported here: reflection_eval imports this module's transcript.
    from pris.channels import reflection_eval
    interrupted = db.fail_interrupted_skill_evals()
    if interrupted:
        log.warning("Marked %d skill eval run(s) cut off by a restart as failed", interrupted)
    interrupted = db.fail_interrupted_reflection_evals()
    if interrupted:
        log.warning("Marked %d reflection eval run(s) cut off by a restart as failed", interrupted)
    status.set_channel_state(SKILL_EVAL_CHANNEL, "up")
    log.info("Skill eval loop started")
    try:
        while not stop_event.is_set():
            run = db.claim_next_skill_eval()
            if run is not None:
                await execute(run)
                continue
            run = db.claim_next_reflection_eval()
            if run is not None:
                await reflection_eval.execute(run)
                continue
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                pass
    finally:
        status.set_channel_state(SKILL_EVAL_CHANNEL, "down")
        log.info("Skill eval loop stopped")
