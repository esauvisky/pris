"""Reflection evals: cases, seeding from a past night, the checks, the run queue, a run on a scratch brain and the
recording close_topic of its turn. No agent turns: the turn is faked."""
import ast
import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from pris.channels import reflection_eval
from pris.channels.cron import REFLECT_REVERT_PREFIX
from pris.core import agent, brain, db, reflection_evals, runtime, users
from pris.core.config import BRAIN_DIR, SKILL_EVAL_CHANNEL, SubagentProfile, TurnProfile, load_config
from pris.core.runtime import TurnOutput

A, B, C = (str(uuid.uuid4()) for _ in range(3))
TOPICS_MD = (
    f"## PID control ({A}) started 2026-12-01, last message 2026-12-02\nuser: tune it\nassistant: done\n\n"
    f"## Fazer até o dia 30 ({B}) started 2026-12-10, last message 2026-12-10\nuser: do it by the 30th\n"
    "harness: turn stopped before it finished\n\n"
    f"## Groceries ({C}) started 2026-12-20, last message 2026-12-20\nuser: buy milk\n"
)


def raw_case(**expect) -> dict:
    return {
        "day": "2026-12-21",
        "source": None,
        "topics": [{"conversation_id": A, "name": "PID control"}, {"conversation_id": B, "name": "Fazer até o dia 30"},
                   {"conversation_id": C, "name": "Groceries"}],
        "expect": {"close": [], "keep": [], "skills": [], "files": [], "expectations": []} | expect,
    }


@pytest.fixture
def case_name():
    name = f"night-{uuid.uuid4().hex[:8]}"
    path = reflection_evals.case_dir(name)
    path.mkdir(parents=True)
    (path / "case.json").write_text(json.dumps(raw_case(close=[A, B], keep=[C], skills=["printing"], files=["MEMORY.md"])))
    (path / "transcripts.md").write_text("## [telegram] Ana - chat\nuser: hi\n")
    (path / "topics.md").write_text(TOPICS_MD)
    shutil.copytree(BRAIN_DIR, path / "brain", ignore=shutil.ignore_patterns(".git"))
    return name


def test_cases_are_validated_strictly():
    assert reflection_evals.parse_case("x", raw_case(close=[A], keep=[B, C])).close == (A,)
    for bad in (
        raw_case(),  # checks nothing
        raw_case(close=[A], keep=[A]),
        raw_case(close=[str(uuid.uuid4())]),
        raw_case(close=[A]) | {"extra": 1},
        raw_case(close=[A]) | {"day": "21/12/2026"},
        raw_case(close=[A], files=[""]),
    ):
        with pytest.raises(ValueError):
            reflection_evals.parse_case("x", bad)
    for name in ("../up", "Upper", "", "a" * 65):
        with pytest.raises(ValueError):
            reflection_evals.case_dir(name)


def night_changes(reflect: str) -> str:
    """Makes the night's brain changes in the live brain and records them as its brain event; returns the MEMORY.md
    the night started from."""
    before_tree, memory = brain.snapshot(BRAIN_DIR), (BRAIN_DIR / "MEMORY.md").read_text()
    (BRAIN_DIR / "MEMORY.md").write_text(memory + "- learned that night\n")
    (BRAIN_DIR / "skills/knowledge/printing").mkdir(parents=True)
    (BRAIN_DIR / "skills/knowledge/printing/SKILL.md").write_text("---\nname: printing\ndescription: x\n---\n")
    change = brain.changes_between(BRAIN_DIR, before_tree, brain.snapshot(BRAIN_DIR))
    db.append_event(reflect, change.to_event())
    return memory


def test_a_case_is_seeded_with_what_that_night_did(admin):
    reflect = str(uuid.uuid4())
    db.create_conversation(reflect, "reflect", "reflect", "reflection 2026-12-21", "m")
    db.append_event(reflect, {"type": "tool_use", "agent": None, "name": "mcp__pris__close_topic", "input": {"conversation_id": A}})
    memory = night_changes(reflect)
    name = f"seed-{uuid.uuid4().hex[:8]}"
    case = reflection_evals.seed_case(name, reflect, "transcripts", TOPICS_MD)
    assert case.day == "2026-12-21" and case.source == reflect
    assert [t["name"] for t in case.topics] == ["PID control", "Fazer até o dia 30", "Groceries"]
    assert case.close == (A,) and case.keep == (B, C)
    assert case.skills == ("printing",) and case.files == ("MEMORY.md",)
    assert (case.dir / "topics.md").read_text() == TOPICS_MD
    # The case's brain is the one the night started from.
    assert (case.dir / "brain/MEMORY.md").read_text() == memory
    assert not (case.dir / "brain/skills/knowledge/printing").exists()
    assert "learned that night" in (BRAIN_DIR / "MEMORY.md").read_text()
    with pytest.raises(FileExistsError):
        reflection_evals.seed_case(name, reflect, "", TOPICS_MD)
    chat = str(uuid.uuid4())
    db.create_conversation(chat, "telegram", admin.id, "chat", "m")
    with pytest.raises(ValueError):
        reflection_evals.seed_case(f"seed-{uuid.uuid4().hex[:8]}", chat, "", "")


def test_a_night_whose_changes_were_edited_since_is_not_seeded():
    reflect = str(uuid.uuid4())
    db.create_conversation(reflect, "reflect", "reflect", "reflection 2026-12-21", "m")
    db.append_event(reflect, {"type": "tool_use", "agent": None, "name": "mcp__pris__close_topic", "input": {"conversation_id": A}})
    memory = night_changes(reflect)
    (BRAIN_DIR / "MEMORY.md").write_text(memory + "- rewritten later\n")
    name = f"seed-{uuid.uuid4().hex[:8]}"
    with pytest.raises(ValueError, match="no longer undo"):
        reflection_evals.seed_case(name, reflect, "", TOPICS_MD)
    assert not reflection_evals.case_dir(name).exists()
    assert [p for p in reflection_evals.CASES_DIR.iterdir() if p.name.startswith(".")] == []


def test_checks_name_every_miss(case_name):
    case = reflection_evals.load_case(case_name)
    ok = reflection_evals.check(case, [A, B], ["MEMORY.md", "skills/knowledge/printing/SKILL.md"], [])
    assert ok["passed"]
    bad = reflection_evals.check(case, [A, C, "other"], ["USER.md"], ["SOUL.md"])
    assert bad["close_missed"] == [B] and bad["closed_but_keep"] == [C] and bad["closed_unexpected"] == ["other"]
    assert bad["skills_missed"] == ["printing"] and bad["files_missed"] == ["MEMORY.md"]
    assert bad["outside_writes"] == ["SOUL.md"] and not bad["passed"]


def test_a_case_has_one_open_run_and_restarts_fail_running_ones(case_name):
    run = db.queue_reflection_eval(case_name, "probe")
    assert db.queue_reflection_eval(case_name, "probe")["id"] == run["id"]
    claimed = db.claim_next_reflection_eval()
    assert claimed["id"] == run["id"] and claimed["status"] == "running"
    db.set_reflection_eval_conversation(run["id"], "conv")
    assert db.reflection_eval_run_of_conversation("conv")["id"] == run["id"]
    db.record_reflection_eval_close(run["id"], A)
    db.record_reflection_eval_close(run["id"], A)
    assert db.reflection_eval_closes(run["id"]) == [A]
    assert db.fail_interrupted_reflection_evals() == 1
    assert db.get_reflection_eval_run(run["id"])["status"] == "failed"
    assert db.reflection_eval_run_of_conversation("conv") is None


def test_a_run_works_on_a_scratch_brain_and_stores_its_checks(case_name, monkeypatch):
    memory = (BRAIN_DIR / "MEMORY.md").read_text()
    (reflection_evals.case_dir(case_name) / "brain/MEMORY.md").write_text("- the night's brain\n")
    prompts = []

    async def fake_start(cfg, conversation_id, title, prompt, model, effort):
        prompts.append((prompt, model, effort))
        db.create_conversation(conversation_id, SKILL_EVAL_CHANNEL, SKILL_EVAL_CHANNEL, title, model)
        scratch = re.search(r"scratch copy at `([^`]+)`", prompt).group(1)
        assert scratch != str(BRAIN_DIR) and f"{scratch}/MEMORY.md" in prompt
        assert (Path(scratch) / "MEMORY.md").read_text() == "- the night's brain\n"
        (Path(scratch) / "MEMORY.md").write_text(memory + "\n- learned\n")
        run = db.reflection_eval_run_of_conversation(conversation_id)
        db.record_reflection_eval_close(run["id"], A)
        db.record_reflection_eval_close(run["id"], C)
        return TurnOutput(text="closed PID control and Groceries", files=[], error=None, interrupted=False,
                          notices=[f"{REFLECT_REVERT_PREFIX}SOUL.md"])

    monkeypatch.setattr(reflection_eval, "_start", fake_start)
    db.queue_reflection_eval(case_name, "probe")
    run = db.claim_next_reflection_eval()
    asyncio.run(reflection_eval.execute(run))
    done = db.get_reflection_eval_run(run["id"])
    assert done["status"] == "done", done["error"]
    r = done["result"]
    assert r["closed"] == [A, C] and r["changed"] == ["MEMORY.md"] and r["summary"].startswith("closed")
    assert r["checks"]["close_missed"] == [B] and r["checks"]["closed_but_keep"] == [C]
    assert r["checks"]["skills_missed"] == ["printing"] and r["checks"]["outside_writes"] == ["SOUL.md"]
    assert not r["passed"]
    assert (BRAIN_DIR / "MEMORY.md").read_text() == memory
    prompt, model, effort = prompts[0]
    assert "$PRIS_ROOT/data/skills/" not in prompt and "/reflection-eval/data/skills/" in prompt
    assert "topics.md" in prompt and "2026-12-21" in prompt


def test_a_run_of_a_broken_case_fails(case_name):
    (reflection_evals.case_dir(case_name) / "topics.md").unlink()
    db.queue_reflection_eval(case_name, "probe")
    run = db.claim_next_reflection_eval()
    asyncio.run(reflection_eval.execute(run))
    failed = db.get_reflection_eval_run(run["id"])
    assert failed["status"] == "failed" and "topics.md" in failed["error"]


def test_grade_answer_is_parsed_strictly():
    exp = ("names the deadline",)
    assert reflection_eval.parse_grade('```json\n{"expectations": [{"met": true, "evidence": "e"}]}\n```', exp)[0]["met"]
    for bad in ('{"expectations": []}', '{"expectations": [{"met": "yes", "evidence": "e"}]}', "no"):
        with pytest.raises(ValueError):
            reflection_eval.parse_grade(bad, exp)


def eval_server_env() -> dict:
    """The environment of the pris tool server of a skill-eval turn."""
    cfg = load_config()
    cid = str(uuid.uuid4())
    conv = runtime.ensure_conv_dirs(cid)
    ch = cfg.channels[SKILL_EVAL_CHANNEL]
    profile = TurnProfile(
        model=cfg.models[ch.main.role].model, effort=ch.main.effort,
        subagent=SubagentProfile(model=cfg.models[ch.subagent.role].model, effort=ch.subagent.effort), sampling=None,
    )

    async def no_switch(_model):
        return None

    opts = agent._options(cfg, cid, cid, None, users.system_actor(SKILL_EVAL_CHANNEL, is_admin=True),
                          SKILL_EVAL_CHANNEL, profile, conv, no_switch)
    args = opts.mcp_servers["pris"]["args"]
    return dict(arg.split("=", 1) for arg in args[1:args.index(sys.executable)])


def test_an_eval_turn_closes_topics_only_on_record(case_name):
    run = db.queue_reflection_eval(case_name, "probe")
    db.claim_next_reflection_eval()
    env = eval_server_env()
    db.set_reflection_eval_conversation(run["id"], env["PRIS_CONVERSATION_ID"])
    code = (
        "import asyncio; from pris.tools.server import build_server; s = build_server(); "
        "print(sorted(t.name for t in asyncio.run(s.list_tools()))); "
        f"print(asyncio.run(s.call_tool('close_topic', {{'conversation_id': '{B}'}})))"
    )
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-800:]
    names = ast.literal_eval(result.stdout.splitlines()[0])
    assert "close_topic" in names and "reflection_eval_run" not in names
    assert "Fazer até o dia 30" in result.stdout
    assert db.reflection_eval_closes(run["id"]) == [B]
    db.fail_interrupted_reflection_evals()


def test_admin_seeds_edits_and_queues_cases(admin_client, member_client, case_name):
    data = admin_client.get("/api/admin/reflection/evals").json()
    assert case_name in [c["name"] for c in data["cases"]]
    raw = raw_case(close=[A], keep=[B, C])
    assert admin_client.put(f"/api/admin/reflection/evals/{case_name}", json=raw).status_code == 200
    assert reflection_evals.load_case(case_name).close == (A,)
    assert admin_client.put(f"/api/admin/reflection/evals/{case_name}", json=raw_case()).status_code == 400
    assert admin_client.post(f"/api/admin/reflection/evals/{case_name}/run").status_code == 202
    assert admin_client.post("/api/admin/reflection/evals/nope/run").status_code == 404
    reflect = str(uuid.uuid4())
    db.create_conversation(reflect, "reflect", "reflect", "reflection 2026-12-20", "m")
    # A night far ahead: no conversation of another test is in its window.
    db._conn.execute("UPDATE conversations SET created_at = ? WHERE id = ?", (time.time() + 900 * 86400, reflect))
    name = f"seed-{uuid.uuid4().hex[:8]}"
    r = admin_client.post("/api/admin/reflection/evals/seed", json={"name": name, "conversation_id": reflect})
    assert r.status_code == 400  # a night that closed, kept and changed nothing checks nothing
    assert member_client.get("/api/admin/reflection/evals").status_code in (401, 403)
    db.fail_interrupted_reflection_evals()
    run = db.claim_next_reflection_eval()
    db.fail_reflection_eval(run["id"], "test")
