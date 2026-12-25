import asyncio
import types
import uuid

import pytest

from pris.channels import cron, webhook
from pris.core import db, runtime, users

RESULT = {"type": "result", "is_error": False, "errors": None, "result": "a", "usage": None, "interrupted": False, "waiting": False}


def conversation(user, title: str = "t", source: str = "web") -> str:
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, source, user.id, title, "m")
    return conversation_id


def answer(conversation_id: str) -> int:
    """Stores an answer nobody read and returns its seq."""
    seq = db.append_event(conversation_id, RESULT)
    db.mark_unread(conversation_id, seq)
    return seq


def unread(client, conversation_id: str) -> int | None:
    return next(row["unread"] for row in client.get("/api/conversations").json() if row["id"] == conversation_id)


def drive(conversation_id: str, *events: dict, fail: bool = False) -> None:
    """Runs the turn driver over a turn that yields `events`, without an agent."""
    class FakeTurn:
        conversation = runtime.ensure_conv_dirs(conversation_id)
        channel = "web"
        finished = False
        pending = ()

        async def events(self):
            for event in events:
                yield event
            if fail:
                raise ValueError("boom")

    async def run() -> None:
        entry = runtime.RUNS[conversation_id] = runtime.Run(FakeTurn())
        await runtime._drive(conversation_id, entry)

    asyncio.run(run())


def test_an_answer_or_a_failure_is_unread_and_a_stopped_turn_is_not(admin, admin_client):
    conversation_id = conversation(admin)
    drive(conversation_id, {"type": "text", "agent": None, "text": "half"}, RESULT | {"interrupted": True})
    assert unread(admin_client, conversation_id) is None
    drive(conversation_id, {"type": "text", "agent": None, "text": "a"}, RESULT)
    assert unread(admin_client, conversation_id) == db.event_count(conversation_id)
    db.mark_read(conversation_id)
    with pytest.raises(ValueError, match="boom"):
        drive(conversation_id, fail=True)
    assert unread(admin_client, conversation_id) == db.event_count(conversation_id)


def test_reading_clears_only_what_was_read(admin, admin_client):
    conversation_id = conversation(admin)
    url = f"/api/conversations/{conversation_id}/read"
    # A conversation without a row is read.
    db.append_event(conversation_id, RESULT)
    assert unread(admin_client, conversation_id) is None
    first, second = answer(conversation_id), answer(conversation_id)
    assert unread(admin_client, conversation_id) == second
    assert admin_client.post(url, json={"seq": first}).status_code == 204
    assert unread(admin_client, conversation_id) == second
    assert admin_client.post(url, json={"seq": second}).status_code == 204
    assert admin_client.post(url, json={"seq": second}).status_code == 204
    assert unread(admin_client, conversation_id) is None


def test_the_read_route_serves_only_the_callers_conversations(admin, admin_client, member_client, unlinked_client):
    conversation_id = conversation(admin)
    seq = answer(conversation_id)
    url = f"/api/conversations/{conversation_id}/read"
    assert member_client.post(url, json={"seq": seq}).status_code == 404
    assert unlinked_client.post(url, json={"seq": seq}).status_code == 403
    assert admin_client.post("/api/conversations/nope/read", json={"seq": seq}).status_code == 404
    assert unread(admin_client, conversation_id) == seq
    assert conversation_id not in db.unread_seqs(users.user_by_name("Bia").id)


def test_a_removed_answer_leaves_nothing_to_read(admin):
    conversation_id = conversation(admin)
    kept = answer(conversation_id)
    db.delete_events_from(conversation_id, kept + 1)
    assert db.unread_seqs(admin.id)[conversation_id] == kept
    db.delete_events_from(conversation_id, kept)
    assert conversation_id not in db.unread_seqs(admin.id)


def test_a_telegram_message_of_the_conversation_reads_it(admin):
    conversation_id = conversation(admin, source="telegram")
    answer(conversation_id)
    db.add_telegram_message("111", 90001, conversation_id)
    assert conversation_id not in db.unread_seqs(admin.id)


def test_an_unread_conversation_is_listed_however_old_it_is(admin, admin_client, monkeypatch):
    old = conversation(admin, "ancient medlar")
    answer(old)
    db._conn.execute("UPDATE conversations SET last_activity_at = 1 WHERE id = ?", (old,))
    newer = conversation(admin, "fresh medlar")
    monkeypatch.setattr(db.list_conversations, "__defaults__", (1,))
    monkeypatch.setitem(db.search_conversations.__kwdefaults__, "limit", 1)
    for params in ({}, {"q": "medlar"}):
        assert old in [row["id"] for row in admin_client.get("/api/conversations", params=params).json()], params
    db.mark_read(old)
    assert [row["id"] for row in admin_client.get("/api/conversations", params={"q": "medlar"}).json()] == [newer]


@pytest.mark.parametrize("text", ["done", cron.SILENCE_TOKEN])
def test_a_delivered_or_silent_cron_run_is_read(admin, monkeypatch, text):
    job = db.add_cron_job(
        name="read on telegram", kind="interval", schedule_expr="60", run_at=None, prompt="p",
        deliver_chat_id="111", model=None, owner_user_id=admin.id,
    )
    ran = []

    async def fake_start(cfg, cid, **kw):
        db.create_conversation(cid, "cron", admin.id, "read on telegram", "m")
        answer(cid)
        ran.append(cid)
        return runtime.Started(cid, 0, False, {}, "m", "low")

    async def fake_collect(started):
        return runtime.TurnOutput(text=text, files=[], error=None, interrupted=False, notices=[])

    async def fake_send(bot, chat_id, topic_id, sent):
        assert ran[0] in db.unread_seqs(admin.id)

    monkeypatch.setattr(cron, "start_or_steer", fake_start)
    monkeypatch.setattr(cron, "collect_turn_output", fake_collect)
    monkeypatch.setattr(cron, "send_answer", fake_send)
    asyncio.run(cron._run_job(object(), job, asyncio.Event()))
    assert ran[0] not in db.unread_seqs(admin.id)
    db.delete_cron_job(job["id"])


def test_a_webhook_answer_is_read_only_when_its_owner_was_sent_it(admin, member, monkeypatch):
    async def fake_collect(started):
        return runtime.TurnOutput(text="done", files=[], error=None, interrupted=False, notices=[])

    async def fake_send(bot, chat_id, topic_id, text):
        pass

    monkeypatch.setattr(webhook, "collect_turn_output", fake_collect)
    monkeypatch.setattr(webhook, "send_answer", fake_send)
    monkeypatch.setattr(webhook, "_bot", object())
    cfg = types.SimpleNamespace(telegram=True)
    for owner, announce, read in ((admin, True, True), (admin, False, False), (member, True, False)):
        conversation_id = conversation(owner, source="webhook")
        answer(conversation_id)
        started = runtime.Started(conversation_id, 0, False, {}, "m", "low")
        asyncio.run(webhook._deliver(cfg, started, announce))
        assert (conversation_id not in db.unread_seqs(owner.id)) is read, (owner.name, announce)
