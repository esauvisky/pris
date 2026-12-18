import asyncio
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import write
from pris.channels import cron
from pris.core import db, runtime, skills
from pris.core.config import BRAIN_DIR


def _make_once_job(admin, *, deliver_chat_id: str = "111") -> dict:
    future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="seconds")
    job = db.add_cron_job(
        name="one-shot delivery test",
        kind="once",
        schedule_expr=None,
        run_at=future,
        prompt="ping",
        deliver_chat_id=deliver_chat_id,
        model=None,
        owner_user_id=admin.id,
    )
    db._conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (time.time() - 5, job["id"]))
    return db.get_cron_job(job["id"])


def test_once_cron_delivery_failure_disables_job_and_alerts_admins(admin, monkeypatch):
    job = _make_once_job(admin)
    alerts = []

    async def fake_start(cfg, cid, **kw):
        return runtime.Started(cid, 0, False, {}, "m", "low")

    async def fake_collect(started):
        return runtime.TurnOutput(text="done", files=[], error=None, interrupted=False, notices=[])

    async def broken_send(bot, chat_id, topic_id, text):
        raise RuntimeError("Bad Request: chat not found")

    async def capture_alerts(bot, notices):
        alerts.extend(notices)

    monkeypatch.setattr(cron, "start_or_steer", fake_start)
    monkeypatch.setattr(cron, "collect_turn_output", fake_collect)
    monkeypatch.setattr(cron, "send_answer", broken_send)
    monkeypatch.setattr(cron, "send_admin_notices", capture_alerts)

    with pytest.raises(RuntimeError, match="chat not found"):
        asyncio.run(cron._run_job(object(), job, asyncio.Event()))

    after = db.get_cron_job(job["id"])
    assert after["enabled"] == 0 and after["next_run_at"] is None
    assert "delivery" in after["last_status"] and "chat not found" in after["last_status"]
    assert all(j["id"] != job["id"] for j in db.due_cron_jobs())
    assert len(alerts) == 1 and "111" in alerts[0] and "chat not found" in alerts[0]


def test_recurring_cron_delivery_failure_advances_next_run(admin, monkeypatch):
    job = db.add_cron_job(
        name="interval delivery test",
        kind="interval",
        schedule_expr="60",
        run_at=None,
        prompt="ping",
        deliver_chat_id="111",
        model=None,
        owner_user_id=admin.id,
    )
    db._conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (time.time() - 5, job["id"]))
    job = db.get_cron_job(job["id"])
    alerts = []

    async def fake_start(cfg, cid, **kw):
        return runtime.Started(cid, 0, False, {}, "m", "low")

    async def fake_collect(started):
        return runtime.TurnOutput(text="done", files=[], error=None, interrupted=False, notices=[])

    async def broken_send(bot, chat_id, topic_id, text):
        raise RuntimeError("Forbidden: bot was kicked")

    async def capture_alerts(bot, notices):
        alerts.extend(notices)

    monkeypatch.setattr(cron, "start_or_steer", fake_start)
    monkeypatch.setattr(cron, "collect_turn_output", fake_collect)
    monkeypatch.setattr(cron, "send_answer", broken_send)
    monkeypatch.setattr(cron, "send_admin_notices", capture_alerts)

    with pytest.raises(RuntimeError, match="bot was kicked"):
        asyncio.run(cron._run_job(object(), job, asyncio.Event()))

    after = db.get_cron_job(job["id"])
    assert after["enabled"] == 1 and after["next_run_at"] > time.time() + 3000
    assert "delivery" in after["last_status"]
    assert all(j["id"] != job["id"] for j in db.due_cron_jobs())
    assert len(alerts) == 1 and "bot was kicked" in alerts[0]


def test_cron_start_exception_marks_job_failed_unless_shutting_down(admin, monkeypatch):
    job = _make_once_job(admin, deliver_chat_id="111")

    async def broken_start(cfg, cid, **kw):
        raise ValueError("bad prompt")

    monkeypatch.setattr(cron, "start_or_steer", broken_start)

    with pytest.raises(ValueError, match="bad prompt"):
        asyncio.run(cron._run_job(object(), job, asyncio.Event()))

    after = db.get_cron_job(job["id"])
    assert after["enabled"] == 0 and after["next_run_at"] is None
    assert "bad prompt" in after["last_status"]
    assert all(j["id"] != job["id"] for j in db.due_cron_jobs())


def test_cron_start_exception_during_shutdown_keeps_job_due(admin, monkeypatch):
    job = _make_once_job(admin, deliver_chat_id="111")
    stop_event = asyncio.Event()

    async def broken_start(cfg, cid, **kw):
        stop_event.set()
        raise ValueError("cancelled by shutdown")

    monkeypatch.setattr(cron, "start_or_steer", broken_start)

    with pytest.raises(ValueError, match="cancelled by shutdown"):
        asyncio.run(cron._run_job(object(), job, stop_event))

    after = db.get_cron_job(job["id"])
    assert after["enabled"] == 1 and after["last_status"] == "running"
    assert any(j["id"] == job["id"] for j in db.due_cron_jobs())


def test_cron_admin_notice_failure_still_records_job_state(admin, monkeypatch):
    job = _make_once_job(admin, deliver_chat_id="111")
    answers = []

    async def fake_start(cfg, cid, **kw):
        return runtime.Started(cid, 0, False, {}, "m", "low")

    async def fake_collect(started):
        return runtime.TurnOutput(text="done", files=[], error=None, interrupted=False, notices=["heads up"])

    async def capture_send(bot, chat_id, topic_id, text):
        answers.append(text)

    async def broken_alerts(bot, notices):
        raise RuntimeError("no admin with a telegram id")

    monkeypatch.setattr(cron, "start_or_steer", fake_start)
    monkeypatch.setattr(cron, "collect_turn_output", fake_collect)
    monkeypatch.setattr(cron, "send_answer", capture_send)
    monkeypatch.setattr(cron, "send_admin_notices", broken_alerts)

    with pytest.raises(RuntimeError, match="no admin"):
        asyncio.run(cron._run_job(object(), job, asyncio.Event()))

    assert answers == ["done"]
    # A one-shot that ran ok is deleted.
    assert db.get_cron_job(job["id"]) is None
    assert all(j["id"] != job["id"] for j in db.due_cron_jobs())


def test_cron_turn_cancelled_by_shutdown_keeps_job_due(admin, monkeypatch):
    job = _make_once_job(admin, deliver_chat_id="111")
    stop_event = asyncio.Event()
    sent = []

    async def fake_start(cfg, cid, **kw):
        return runtime.Started(cid, 0, False, {}, "m", "low")

    async def fake_collect(started):
        stop_event.set()
        return runtime.TurnOutput(text="", files=[], error="interrupted by shutdown", interrupted=False, notices=[])

    class FakeBot:
        async def send_message(self, **kw):
            sent.append(kw)

    monkeypatch.setattr(cron, "start_or_steer", fake_start)
    monkeypatch.setattr(cron, "collect_turn_output", fake_collect)

    asyncio.run(cron._run_job(FakeBot(), job, stop_event))

    after = db.get_cron_job(job["id"])
    assert after["enabled"] == 1 and after["last_status"] == "running"
    assert any(j["id"] == job["id"] for j in db.due_cron_jobs())
    assert sent == []


def test_reflection_skips_a_day_without_conversations():
    result = asyncio.run(cron.run_reflection(day=date(2000, 1, 1)))
    assert result.skipped and result.conversation_id is None and result.error is None


def _job_skill(name: str, frontmatter: str = "", body: str = "Do the thing.") -> None:
    write(f"skills/actions/{name}/SKILL.md", f"---\nname: {name}\ndescription: Use when testing cron skills.\n{frontmatter}---\n\n{body}\n")


def test_cron_job_skills_roundtrip(admin):
    _job_skill("cron-a")
    _job_skill("cron-b")
    job = db.add_cron_job(
        name="skills roundtrip", kind="interval", schedule_expr="60", run_at=None, prompt="p",
        deliver_chat_id="111", model=None, owner_user_id=admin.id, skills=["cron-a", "cron-b"],
    )
    assert job["skills"] == ["cron-a", "cron-b"]
    assert any(j["id"] == job["id"] and j["skills"] == ["cron-a", "cron-b"] for j in db.list_cron_jobs())
    assert db.update_cron_job(job["id"], name="renamed")["skills"] == ["cron-a", "cron-b"]
    assert db.update_cron_job(job["id"], skills=["cron-b"])["skills"] == ["cron-b"]
    assert db.update_cron_job(job["id"], skills=[])["skills"] == []
    db.update_cron_job(job["id"], skills=["cron-a"])
    assert db.delete_cron_job(job["id"])
    assert db._conn.execute("SELECT COUNT(*) FROM cron_job_skills WHERE job_id = ?", (job["id"],)).fetchone()[0] == 0


def test_job_skills_must_be_active_and_listed_once():
    _job_skill("cron-ok")
    write("skills/actions/cron-off/SKILL.md.disabled", "---\nname: cron-off\ndescription: x\n---\nbody\n")
    skills.require_job_skills(["cron-ok"])
    for bad, match in ((["nope"], "no active skill"), (["cron-off"], "no active skill"), (["cron-ok", "cron-ok"], "twice")):
        with pytest.raises(ValueError, match=match):
            skills.require_job_skills(bad)


def test_a_job_runs_with_its_skills_in_the_prompt_and_their_frontmatter(admin, monkeypatch):
    _job_skill("cron-base", body="Base rules.")
    _job_skill("cron-specific", frontmatter="model: skill-model\neffort: low\n", body="Specific steps.")
    job = db.add_cron_job(
        name="skills run", kind="interval", schedule_expr="60", run_at=None, prompt="Check item 42.",
        deliver_chat_id="111", model=None, owner_user_id=admin.id, skills=["cron-base", "cron-specific"],
    )
    seen = {}

    async def fake_start(cfg, cid, **kw):
        seen.update(kw, cid=cid)
        db.create_conversation(cid, "cron", admin.id, "skills run", "m")
        return runtime.Started(cid, 0, False, {}, "m", "low")

    async def fake_collect(started):
        return runtime.TurnOutput(text="[SILENT]", files=[], error=None, interrupted=False, notices=[])

    monkeypatch.setattr(cron, "start_or_steer", fake_start)
    monkeypatch.setattr(cron, "collect_turn_output", fake_collect)
    asyncio.run(cron._run_job(object(), db.get_cron_job(job["id"]), asyncio.Event()))

    prompt = seen["prompt"]
    assert prompt.index("Base rules.") < prompt.index("Specific steps.") < prompt.index("Check item 42.")
    assert "skills/actions/cron-specific" in prompt and "description: Use when testing" not in prompt
    assert seen["model"] == "skill-model" and seen["effort"] == "low"
    assert "skills: cron-base, cron-specific" in seen["user_event"]["text"]
    used = db.skill_usage()
    assert used["cron-base"]["use_count"] >= 1 and used["cron-specific"]["use_count"] >= 1

    db.update_cron_job(job["id"], model="job-model")
    asyncio.run(cron._run_job(object(), db.get_cron_job(job["id"]), asyncio.Event()))
    assert seen["model"] == "job-model"


def test_a_job_whose_skill_is_gone_fails_the_run(admin, monkeypatch):
    _job_skill("cron-gone")
    job = db.add_cron_job(
        name="gone skill", kind="interval", schedule_expr="60", run_at=None, prompt="p",
        deliver_chat_id="111", model=None, owner_user_id=admin.id, skills=["cron-gone"],
    )
    (BRAIN_DIR / "skills/actions/cron-gone/SKILL.md").unlink()
    with pytest.raises(ValueError, match="no active skill"):
        asyncio.run(cron._run_job(object(), db.get_cron_job(job["id"]), asyncio.Event()))
    assert "no active skill" in db.get_cron_job(job["id"])["last_status"]


def test_admin_cron_api_takes_and_checks_skills(admin_client):
    _job_skill("cron-api")
    body = {"name": "api skills", "kind": "interval", "schedule_expr": "60", "prompt": "p", "skills": ["cron-api"]}
    created = admin_client.post("/api/admin/cron", json=body)
    assert created.status_code == 201 and created.json()["skills"] == ["cron-api"]
    jid = created.json()["id"]
    assert admin_client.put(f"/api/admin/cron/{jid}", json={"skills": ["nope"]}).status_code == 400
    assert admin_client.put(f"/api/admin/cron/{jid}", json={"skills": []}).json()["skills"] == []
    assert admin_client.post("/api/admin/cron", json=body | {"skills": ["nope"]}).status_code == 400
