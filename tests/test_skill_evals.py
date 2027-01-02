import ast
import asyncio
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from conftest import append, write
from pris.channels import cron as cron_channel
from pris.channels import skill_eval
from pris.core import agent, brain, config, db, runtime, skill_evals, skills, users
from pris.core.config import (
    BRAIN_ARCHIVE_DIR,
    BRAIN_DIR,
    DATA_DIR,
    ENV_PATH,
    SKILL_EVAL_CHANNEL,
    SubagentProfile,
    TurnProfile,
    load_config,
    update_config_sections,
)

CASES = {"evals": [
    {"name": "plain", "prompt": "make the weekly report", "expectations": ["Loads the skill", "Names the report file"]},
    {"name": "edge", "prompt": "report for last month instead", "expectations": ["Uses last month's dates"]},
]}


@pytest.fixture
def skill():
    """An active brain skill named eval-demo-<id>, with no test cases yet. Its data folder is removed afterwards."""
    name = f"eval-demo-{uuid.uuid4().hex[:6]}"
    write(f"skills/actions/{name}/SKILL.md", f"---\nname: {name}\ndescription: Make the weekly report.\n---\n\nSteps.\n")
    skills.sync_workspace_skills()
    yield name
    shutil.rmtree(DATA_DIR / "skills" / name, ignore_errors=True)
    shutil.rmtree(BRAIN_DIR / "skills" / "actions" / name, ignore_errors=True)
    skills.sync_workspace_skills()


def write_cases(name: str, data) -> None:
    path = skill_evals.evals_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def pristine_config():
    before = config.CONFIG_PATH.read_text(encoding="utf-8")
    yield
    config.CONFIG_PATH.write_text(before, encoding="utf-8")


# --- test cases file ---

def test_cases_load_and_check(skill):
    with pytest.raises(FileNotFoundError):
        skill_evals.require_runnable(skill)
    write_cases(skill, CASES)
    cases = skill_evals.require_runnable(skill)
    assert [c.name for c in cases] == ["plain", "edge"] and cases[0].expectations == ("Loads the skill", "Names the report file")
    for bad in (
        {"evals": []},
        {"evals": [{"name": "Bad Name", "prompt": "x", "expectations": ["y"]}]},
        {"evals": [{"name": "a", "prompt": "x", "expectations": []}]},
        {"evals": [{"name": "a", "prompt": "x", "expectations": ["y"], "extra": 1}]},
        {"evals": [{"name": "a", "prompt": "x", "expectations": ["y"]}, {"name": "a", "prompt": "z", "expectations": ["y"]}]},
        {"cases": []},
    ):
        write_cases(skill, bad)
        with pytest.raises(ValueError):
            skill_evals.load_cases(skill)


def test_only_active_skills_with_valid_names_are_runnable(skill):
    with pytest.raises(ValueError):
        skill_evals.require_runnable("no-such-skill")
    with pytest.raises(ValueError):
        skill_evals.evals_path("../brain")
    write_cases(skill, CASES)
    brain.set_skill_enabled(skill, False)
    with pytest.raises(ValueError):
        skill_evals.require_runnable(skill)


def test_changed_skills_come_from_brain_events():
    events = [
        {"type": "text", "text": "x"},
        {"type": "brain", "files": ["MEMORY.md", "skills/actions/alpha/SKILL.md", "skills/actions/alpha/scripts/a.sh"]},
        {"type": "brain", "files": ["skills/knowledge/beta/SKILL.md", "users/u.md", "skills/other.md"]},
    ]
    assert skill_evals.changed_skills(events) == ["alpha", "beta"]


def test_summary_counts_expectations_and_cost():
    usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 1, "cache_creation_tokens": 2, "cost_usd": 0.01}
    no_cost = usage | {"cost_usd": None}
    cases = [{
        "with_skill": {"skill_loaded": True, "usage": usage},
        "without_skill": {"usage": usage},
        "grader": {"usage": no_cost},
        "expectations": [
            {"with_skill": True, "without_skill": False},
            {"with_skill": True, "without_skill": True},
        ],
    }]
    summary = skill_evals.summarize(cases)
    assert summary["met_with_skill"] == 2 and summary["met_without_skill"] == 1
    assert summary["pass_rate_with_skill"] == 1.0 and summary["pass_rate_without_skill"] == 0.5
    assert summary["skill_loaded"] == 1 and summary["input_tokens"] == 30 and summary["cost_usd"] == 0.02


# --- run queue ---

def test_a_skill_has_one_open_run_and_runs_end_done_or_failed(skill):
    first = db.queue_skill_eval(skill, "admin", "probe")
    assert db.queue_skill_eval(skill, "tool", "probe")["id"] == first["id"]
    claimed = db.claim_next_skill_eval()
    assert claimed["id"] == first["id"] and claimed["status"] == "running"
    assert db.claim_next_skill_eval() is None
    db.finish_skill_eval(first["id"], {"cases": [], "summary": {}})
    assert db.get_skill_eval_run(first["id"])["status"] == "done"
    second = db.queue_skill_eval(skill, "reflect", "reflect")
    assert second["id"] != first["id"]
    db.claim_next_skill_eval()
    assert db.fail_interrupted_skill_evals() == 1
    failed = db.get_skill_eval_run(second["id"])
    assert failed["status"] == "failed" and failed["error"] == "interrupted by a restart"
    with pytest.raises(ValueError):
        db.queue_skill_eval(skill, "cron", "probe")


# --- grading ---

def test_grade_answer_is_parsed_strictly():
    exp = ("one", "two")
    good = {"expectations": [
        {"with_skill": True, "without_skill": False, "evidence": "a"},
        {"with_skill": False, "without_skill": False, "evidence": "b"},
    ]}
    verdicts = skill_eval.parse_grade(json.dumps(good), exp)
    assert [v["text"] for v in verdicts] == ["one", "two"] and verdicts[0]["with_skill"] is True
    assert skill_eval.parse_grade("```json\n" + json.dumps(good) + "\n```", exp) == verdicts
    with pytest.raises(ValueError):
        skill_eval.parse_grade(json.dumps({"expectations": good["expectations"][:1]}), exp)
    with pytest.raises(ValueError):
        skill_eval.parse_grade(json.dumps({"expectations": [{"with_skill": "yes", "without_skill": False, "evidence": ""}] * 2}), exp)
    with pytest.raises(ValueError):
        skill_eval.parse_grade("not json", exp)


def test_a_run_stores_its_cases_and_totals(skill, monkeypatch):
    write_cases(skill, CASES)
    turns = []

    async def fake_turn(cfg, *, title, prompt, effort, exclude_skills):
        cid = str(uuid.uuid4())
        db.create_conversation(cid, SKILL_EVAL_CHANNEL, SKILL_EVAL_CHANNEL, title, "m")
        turns.append((title, exclude_skills))
        return cid, None

    async def fake_grade(cfg, name, case, with_id, without_id):
        cid = str(uuid.uuid4())
        db.create_conversation(cid, SKILL_EVAL_CHANNEL, SKILL_EVAL_CHANNEL, "grade", "m")
        return cid, [{"text": e, "with_skill": True, "without_skill": False, "evidence": "seen"} for e in case.expectations]

    monkeypatch.setattr(skill_eval, "_turn", fake_turn)
    monkeypatch.setattr(skill_eval, "_grade", fake_grade)
    db.queue_skill_eval(skill, "admin", "probe")
    run = db.claim_next_skill_eval()
    asyncio.run(skill_eval.execute(run))
    done = db.get_skill_eval_run(run["id"])
    assert done["status"] == "done" and len(done["result"]["cases"]) == 2
    assert done["result"]["summary"]["met_with_skill"] == 3 and done["result"]["summary"]["met_without_skill"] == 0
    # Each case: one turn with every skill, one without the tested skill.
    assert [ex for _, ex in turns] == [(), (skill,), (), (skill,)]


def test_a_failing_run_keeps_its_finished_cases(skill, monkeypatch):
    write_cases(skill, CASES)
    calls = {"n": 0}

    async def flaky_case(cfg, name, case):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("grader answer must be an object with an 'expectations' list")
        usage = db.conversation_usage("none")
        part = {"conversation_id": "c", "error": None, "usage": usage}
        return {"name": case.name, "prompt": case.prompt, "with_skill": part | {"skill_loaded": True},
                "without_skill": part, "grader": part, "expectations": []}

    monkeypatch.setattr(skill_eval, "run_case", flaky_case)
    db.queue_skill_eval(skill, "admin", "probe")
    run = db.claim_next_skill_eval()
    asyncio.run(skill_eval.execute(run))
    failed = db.get_skill_eval_run(run["id"])
    assert failed["status"] == "failed" and "expectations" in failed["error"] and len(failed["result"]["cases"]) == 1


# --- containment ---

def eval_options(exclude: tuple[str, ...]):
    cfg = load_config()
    cid = str(uuid.uuid4())
    conv = runtime.ensure_conv_dirs(cid)
    ch = cfg.channels[SKILL_EVAL_CHANNEL]
    profile = TurnProfile(
        model=cfg.models[ch.main.role].model, effort=ch.main.effort,
        subagent=SubagentProfile(model=cfg.models[ch.subagent.role].model, effort=ch.subagent.effort),
        sampling=None, exclude_skills=exclude,
    )

    async def no_switch(_model):
        return None

    return agent._options(cfg, cid, cid, None, users.system_actor(SKILL_EVAL_CHANNEL, is_admin=True),
                          SKILL_EVAL_CHANNEL, profile, conv, no_switch)


def test_eval_turns_get_no_external_servers_no_env_and_can_drop_a_skill(skill):
    had_env = ENV_PATH.exists()
    before = ENV_PATH.read_text(encoding="utf-8") if had_env else None
    ENV_PATH.write_text("SERVICE_TOKEN=abcdefgh12345678\n", encoding="utf-8")
    try:
        options = eval_options(())
        assert list(options.mcp_servers) == ["pris"] and options.skills == "all"
        assert "SERVICE_TOKEN" not in options.env and "ANTHROPIC_API_KEY" in options.env
        assert "SERVICE_TOKEN" in load_config().child_env()
        without = eval_options((skill,))
        assert skill not in without.skills and set(without.skills) == set(skills.active_skill_names()) - {skill}
    finally:
        if had_env:
            ENV_PATH.write_text(before, encoding="utf-8")
        else:
            ENV_PATH.unlink()


def test_eval_turns_change_nothing_in_the_brain(fake_run):
    conversation_id, run = fake_run(SKILL_EVAL_CHANNEL)
    before, head_before = brain.snapshot(BRAIN_DIR), brain.head(BRAIN_DIR)
    memory = (BRAIN_DIR / "MEMORY.md").read_text()
    write("MEMORY.md", memory + "\n- eval wrote this\n")
    write("skills/actions/eval-made/SKILL.md", "---\nname: eval-made\ndescription: x\n---\n")
    runtime._settle_brain(conversation_id, run, before, head_before)
    assert (BRAIN_DIR / "MEMORY.md").read_text() == memory
    assert not (BRAIN_DIR / "skills/actions/eval-made/SKILL.md").exists()
    notice = db.conversation_events(conversation_id)[0]
    assert notice["type"] == "notice" and "MEMORY.md" in notice["text"]


def test_an_eval_turn_keeps_what_a_persons_turn_finished_meanwhile(fake_run):
    person_id, person = fake_run("web")
    eval_id, run = fake_run(SKILL_EVAL_CHANNEL)
    before, head_before = brain.snapshot(BRAIN_DIR), brain.head(BRAIN_DIR)
    write("skills/actions/rewritten/SKILL.md", "---\nname: rewritten\ndescription: x\n---\n")
    append("MEMORY.md", "\n- the person's turn\n")
    (BRAIN_DIR / "IDENTITY.md").unlink()
    memory = (BRAIN_DIR / "MEMORY.md").read_text()
    runtime._settle_brain(person_id, person, before, head_before)
    person.turn.finished = True
    # The eval turn then writes over one of those files, brings another back and touches one of its own.
    append("MEMORY.md", "- eval wrote this\n")
    write("IDENTITY.md", "eval\n")
    append("SOUL.md", "\neval\n")
    soul = brain.git(BRAIN_DIR, "show", "HEAD:SOUL.md")
    after = runtime._settle_brain(eval_id, run, before, head_before)
    assert (BRAIN_DIR / "skills/actions/rewritten/SKILL.md").is_file()
    assert (BRAIN_DIR / "MEMORY.md").read_text() == memory
    assert not (BRAIN_DIR / "IDENTITY.md").exists()
    assert (BRAIN_DIR / "SOUL.md").read_text() == soul
    notice = db.conversation_events(eval_id)[0]["text"]
    assert all(name in notice for name in ("MEMORY.md", "IDENTITY.md", "SOUL.md")) and "rewritten" not in notice
    # Its next stretch starts from there: a new write is still put back.
    append("MEMORY.md", "- again\n")
    runtime._settle_brain(eval_id, run, after, head_before)
    assert (BRAIN_DIR / "MEMORY.md").read_text() == memory


def test_an_eval_turn_keeps_what_an_admin_did_meanwhile(fake_run):
    append("SOUL.md", "\npending, discarded below\n")
    conversation_id, run = fake_run(SKILL_EVAL_CHANNEL)
    before, head_before = brain.snapshot(BRAIN_DIR), brain.head(BRAIN_DIR)
    append("MEMORY.md", "\n- saved in the panel\n")
    brain.approve(BRAIN_DIR, ["MEMORY.md"])
    brain.discard(BRAIN_DIR, ["SOUL.md"], BRAIN_ARCHIVE_DIR)
    runtime._settle_brain(conversation_id, run, before, head_before)
    assert brain.pending(BRAIN_DIR) == []
    assert "saved in the panel" in (BRAIN_DIR / "MEMORY.md").read_text()
    assert all(e["type"] != "notice" for e in db.conversation_events(conversation_id))


def test_eval_conversations_stay_out_of_reflection():
    now = 1_900_000_000.0
    cid = str(uuid.uuid4())
    db.create_conversation(cid, SKILL_EVAL_CHANNEL, SKILL_EVAL_CHANNEL, "skill eval x", "m")
    ids = {c["id"] for c in db.conversations_in_window(0, now, exclude_sources=("reflect", SKILL_EVAL_CHANNEL))}
    assert cid not in ids


# --- reflection queues evals ---

def test_reflection_queues_changed_skills_with_cases_up_to_the_cap(skill, pristine_config):
    other = f"{skill}-b"
    write(f"skills/actions/{other}/SKILL.md", f"---\nname: {other}\ndescription: y\n---\n")
    skills.sync_workspace_skills()
    try:
        write_cases(skill, CASES)
        write_cases(other, CASES)
        cid = str(uuid.uuid4())
        db.create_conversation(cid, "reflect", "reflect", "reflection", "m")
        db.append_event(cid, {"type": "brain", "files": [
            f"skills/actions/{skill}/SKILL.md", f"skills/actions/{other}/SKILL.md", "skills/actions/nocases/SKILL.md",
        ], "diff": ""})
        update_config_sections({"reflection": {"enabled": True, "at": "04:30", "skill_evals": 1}})
        queued, skipped = cron_channel.queue_reflection_evals(load_config(), cid)
        assert queued == (skill,) and set(skipped) == {other, "nocases"}
        assert db.list_skill_eval_runs(skill)[0]["trigger"] == "reflect"
    finally:
        shutil.rmtree(DATA_DIR / "skills" / other, ignore_errors=True)
        shutil.rmtree(BRAIN_DIR / "skills" / "actions" / other, ignore_errors=True)
        skills.sync_workspace_skills()


def test_reflection_eval_cap_is_validated_and_kept(pristine_config):
    update_config_sections({"reflection": {"enabled": True, "at": "05:00", "skill_evals": 2}})
    assert load_config().reflection.skill_evals == 2
    update_config_sections({"reflection": {"enabled": True, "at": "06:00"}})
    assert load_config().reflection.skill_evals == 2 and load_config().reflection.at == "06:00"
    with pytest.raises(ValueError):
        update_config_sections({"reflection": {"enabled": True, "at": "06:00", "skill_evals": -1}})


# --- admin API ---

def test_admin_reads_cases_and_queues_runs(admin_client, skill):
    url = f"/api/admin/skills/{skill}/evals"
    empty = admin_client.get(url).json()
    assert empty["cases"] is None and empty["cases_error"] is None and empty["runs"] == []
    assert admin_client.post(f"{url}/run").status_code == 400
    write_cases(skill, {"evals": []})
    assert admin_client.get(url).json()["cases_error"] is not None
    write_cases(skill, CASES)
    assert len(admin_client.get(url).json()["cases"]) == 2
    res = admin_client.post(f"{url}/run")
    assert res.status_code == 202 and res.json()["run"]["trigger"] == "admin"
    assert admin_client.get(url).json()["runs"][0]["status"] == "queued"
    assert admin_client.get("/api/admin/skills/no-such-skill/evals").status_code == 404
    assert admin_client.get("/api/admin/skills/bad%20name/evals").status_code == 400


def test_admin_lists_the_runs_of_every_skill(admin_client, member_client, skill):
    run = db.queue_skill_eval(skill, "admin", "probe")
    runs = admin_client.get("/api/admin/skill-evals").json()["runs"]
    assert (runs[0]["id"], runs[0]["skill"], runs[0]["status"]) == (run["id"], skill, run["status"])
    assert member_client.get("/api/admin/skill-evals").status_code in (401, 403)


def test_members_cannot_read_or_run_evals(member_client, skill):
    assert member_client.get(f"/api/admin/skills/{skill}/evals").status_code in (401, 403)
    assert member_client.post(f"/api/admin/skills/{skill}/evals/run").status_code in (401, 403)


def test_eval_turns_get_only_side_effect_free_tools(admin):
    import subprocess
    import sys

    code = "import asyncio; from pris.tools.server import build_server; print(sorted(t.name for t in asyncio.run(build_server().list_tools())))"
    args = eval_options(()).mcp_servers["pris"]["args"]
    env = dict(arg.split("=", 1) for arg in args[1:args.index(sys.executable)])
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-800:]
    names = set(ast.literal_eval(result.stdout))
    assert "session_search" in names
    assert not names & {"restart_when_idle", "cron_add", "send_telegram", "skill_eval_run", "close_topic", "speak_tts"}
    # An admin's own turn can queue and read eval runs.
    cfg = load_config()
    cid = str(uuid.uuid4())
    conv = runtime.ensure_conv_dirs(cid)
    ch = cfg.channels["telegram"]
    profile = TurnProfile(model=cfg.models[ch.main.role].model, effort=ch.main.effort,
                          subagent=SubagentProfile(model=cfg.models[ch.subagent.role].model, effort=ch.subagent.effort),
                          sampling=None)

    async def no_switch(_model):
        return None

    opts = agent._options(cfg, cid, cid, None, users.actor_for_user(admin), "telegram", profile, conv, no_switch)
    args = opts.mcp_servers["pris"]["args"]
    env = dict(arg.split("=", 1) for arg in args[1:args.index(sys.executable)])
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-800:]
    assert {"skill_eval_run", "skill_eval_results"} <= set(ast.literal_eval(result.stdout))


# --- skill-creator's checker ---

def run_check(*args: str) -> subprocess.CompletedProcess[str]:
    src = Path(__file__).parents[1]
    script = src / "skills" / "skill-creator" / "scripts" / "check.py"
    # The source under test, not the installed one.
    env = os.environ | {"PYTHONPATH": str(src)}
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, env=env)


def test_check_finds_what_breaks_a_skill(tmp_path):
    skill_dir = tmp_path / "demo"
    (skill_dir / "references").mkdir(parents=True)
    main = skill_dir / "SKILL.md"
    (skill_dir / "references" / "used.md").write_text("x\n", encoding="utf-8")
    main.write_text('---\nname: demo\ndescription: "Reports: weekly."\n---\n\nRead `references/used.md`.\n', encoding="utf-8")
    cases = tmp_path / "evals.json"
    cases.write_text(json.dumps(CASES), encoding="utf-8")
    good = run_check(str(skill_dir), str(cases))
    assert good.returncode == 0 and good.stdout == "ok\n", good.stderr

    main.write_text("---\nname: demo\ndescription: Reports: weekly.\n---\n\nRead `references/gone.md`.\n", encoding="utf-8")
    cases.write_text('{"skill_name": "demo", "evals": []}', encoding="utf-8")
    bad = run_check(str(skill_dir), str(cases))
    assert bad.returncode == 1
    for problem in ("not valid YAML", "references/gone.md, which does not exist", "when to read references/used.md", "test cases:"):
        assert problem in bad.stderr
