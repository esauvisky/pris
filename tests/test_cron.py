import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from pris.channels import cron
from pris.core import db, runtime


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
