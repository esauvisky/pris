"""Reflection eval runs: a queued run gives nightly reflection's real prompt a case's day and open topics, on a
scratch copy of the case's brain (as it was before that night) with its own git baseline, so its edits are read back as a diff and the live brain is
never touched. The turn is contained like a skill eval turn (channel skill-eval) but runs on the reflect channel's
model and effort; its close_topic only records the call (pris.tools.server). Run by skill_eval's loop."""
import json
import logging
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from pris.channels.cron import REFLECT_REVERT_PREFIX
from pris.channels.skill_eval import transcript
from pris.core import brain, db, decision, reflection_evals, users
from pris.core.config import BRAIN_DIR, DATA_DIR, SKILL_EVAL_CHANNEL, Config, load_config, load_prompt
from pris.core.runtime import TurnOutput, collect_turn_output, ensure_conv_dirs, start_or_steer

log = logging.getLogger("pris.reflection_eval")

# The evals path the reflect prompt names, pointed at the scratch copy in a run.
_LIVE_EVALS_REF = "$PRIS_ROOT/data/skills/"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=pris", "-c", "user.email=pris@localhost", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


def make_scratch(root: Path, case: reflection_evals.ReflectionCase) -> None:
    """root/brain: the case's brain; root/data/skills: the live skill eval cases; committed as the baseline."""
    shutil.copytree(case.dir / "brain", root / "brain", symlinks=True)
    live_cases = DATA_DIR / "skills"
    # Skill eval cases exist only once a skill has some.
    if live_cases.is_dir():
        shutil.copytree(live_cases, root / "data" / "skills", symlinks=True)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "baseline")


def scratch_changes(root: Path) -> tuple[list[str], str]:
    """(changed paths, the diff) of the scratch copy against its baseline. Brain paths are relative to the brain,
    skill eval cases keep their data/skills/ prefix."""
    _git(root, "add", "-A")
    names = _git(root, "diff", "--cached", "--name-only", "HEAD").splitlines()
    diff = _git(root, "diff", "--cached", "HEAD")
    return [n.removeprefix("brain/") for n in names], diff


def reflection_prompt(case: reflection_evals.ReflectionCase, scratch: Path, work: Path) -> str:
    """The reflect prompt of the case's day on the scratch copy, with its topics block, after the test notice."""
    transcripts_path = work / "transcripts.md"
    shutil.copyfile(case.dir / "transcripts.md", transcripts_path)
    sbrain = scratch / "brain"
    shipped = sorted(brain.shipped_skill_names())
    body = load_prompt(
        "reflect",
        day=case.day,
        transcripts_path=str(transcripts_path),
        brain=str(sbrain),
        users=str(sbrain / "users"),
        skills=str(sbrain / "skills"),
        shipped_skills=", ".join(shipped) if shipped else "none",
    )
    if body.count(_LIVE_EVALS_REF) != 1:
        raise ValueError(f"the reflect prompt must name {_LIVE_EVALS_REF} once to point it at the scratch copy")
    body = body.replace(_LIVE_EVALS_REF, f"{scratch}/data/skills/")
    if case.topics:
        topics_path = work / "topics.md"
        shutil.copyfile(case.dir / "topics.md", topics_path)
        body += "\n\n" + load_prompt("reflect-topics", topics_path=str(topics_path), count=str(len(case.topics)), filter="")
    return load_prompt("reflection-eval", case=case.name, day=case.day, brain=str(sbrain), live_brain=str(BRAIN_DIR)) + "\n\n" + body


def parse_grade(text: str, expectations: tuple[str, ...]) -> list[dict]:
    """The grader's answer: {"expectations": [{"met": bool, "evidence": str}]}, one per expectation in order (a
    ```json fence around it is allowed). ValueError when it is not that."""
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0]
    raw = json.loads(body)
    if not isinstance(raw, dict) or not isinstance(raw.get("expectations"), list):
        raise ValueError("grader answer must be an object with an 'expectations' list")
    verdicts = raw["expectations"]
    if len(verdicts) != len(expectations):
        raise ValueError(f"grader judged {len(verdicts)} expectations, the case has {len(expectations)}")
    out: list[dict] = []
    for text_, v in zip(expectations, verdicts):
        if not isinstance(v, dict) or not isinstance(v.get("met"), bool) or not isinstance(v.get("evidence"), str):
            raise ValueError(f"grader verdict for {text_!r} needs a boolean met and a string evidence")
        out.append({"text": text_, "met": v["met"], "evidence": v["evidence"]})
    return out


async def _start(cfg: Config, conversation_id: str, title: str, prompt: str, model: str | None, effort: str | None) -> TurnOutput:
    """Runs one contained turn."""
    started = await start_or_steer(
        cfg,
        conversation_id,
        source=SKILL_EVAL_CHANNEL,
        actor=users.system_actor(SKILL_EVAL_CHANNEL, is_admin=True),
        prompt=prompt,
        images=[],
        user_event={"type": "user", "text": title, "images": [], "files": [], "at": time.time()},
        model=model,
        effort=effort,
        title=title,
    )
    return await collect_turn_output(started)


async def _grade(cfg: Config, case: reflection_evals.ReflectionCase, reflect_id: str, diff: str) -> tuple[str, list[dict]]:
    conversation_id = str(uuid.uuid4())
    work = ensure_conv_dirs(conversation_id) / "work"
    (work / "reflection.md").write_text(transcript(reflect_id), encoding="utf-8")
    (work / "brain.diff").write_text(diff, encoding="utf-8")
    prompt = load_prompt(
        "reflection-eval-grade",
        case=case.name,
        day=case.day,
        expectations="\n".join(f"{i + 1}. {e}" for i, e in enumerate(case.expectations)),
        transcript_path=str(work / "reflection.md"),
        diff_path=str(work / "brain.diff"),
    )
    title = f"reflection eval {case.name}: grade"
    out = await _start(cfg, conversation_id, title, prompt, None, None)
    if out.error is not None:
        raise ValueError(f"grader turn failed: {out.error}")
    return conversation_id, parse_grade(out.text, case.expectations)


async def run_case(cfg: Config, run: dict, case: reflection_evals.ReflectionCase) -> dict:
    conversation_id = str(uuid.uuid4())
    work = ensure_conv_dirs(conversation_id) / "work"
    scratch = work / "reflection-eval"
    scratch.mkdir()
    make_scratch(scratch, case)
    prompt = reflection_prompt(case, scratch, work)
    reflect = cfg.channels["reflect"].main
    model = cfg.models[reflect.role].model
    picked = await decision.turn_effort(cfg, "reflect", None, prompt, model=model, effort=None)
    # The reflect channel has no effort list: it runs its configured effort.
    effort = reflect.effort if picked is None else picked
    # Set before the turn starts: its tool server reads it to record close_topic instead of closing.
    db.set_reflection_eval_conversation(run["id"], conversation_id)
    out = await _start(cfg, conversation_id, f"reflection eval {case.name}", prompt, model, effort)
    error = out.error
    changed, diff = scratch_changes(scratch)
    outside = [
        part.strip()
        for notice in out.notices if notice.startswith(REFLECT_REVERT_PREFIX)
        for part in notice.removeprefix(REFLECT_REVERT_PREFIX).split(",") if part.strip()
    ]
    closed = db.reflection_eval_closes(run["id"])
    result = {
        "case": case.name,
        "conversation_id": conversation_id,
        "model": model,
        "effort": effort,
        "error": error,
        "summary": out.text,
        "closed": closed,
        "changed": changed,
        "checks": reflection_evals.check(case, closed, changed, outside),
        "expectations": [],
        "grader_conversation_id": None,
        "usage": db.conversation_usage(conversation_id),
    }
    if case.expectations:
        grader_id, verdicts = await _grade(cfg, case, conversation_id, diff)
        result["grader_conversation_id"] = grader_id
        result["expectations"] = verdicts
    result["passed"] = error is None and result["checks"]["passed"] and all(v["met"] for v in result["expectations"])
    return result


async def execute(run: dict) -> None:
    """Runs a claimed run to its end and stores the outcome."""
    try:
        case = reflection_evals.load_case(run["case_name"])
        log.info("Reflection eval %s (%s)", case.name, run["id"])
        result = await run_case(load_config(), run, case)
    except Exception as e:
        # The loop must outlive one bad run: the run is marked failed with its reason, and the error is logged.
        log.exception("Reflection eval run %s of %s failed", run["id"], run["case_name"])
        db.fail_reflection_eval(run["id"], f"{type(e).__name__}: {e}")
        return
    db.finish_reflection_eval(run["id"], result)
    log.info("Reflection eval run %s of %s done: %s", run["id"], run["case_name"], "passed" if result["passed"] else "failed")
