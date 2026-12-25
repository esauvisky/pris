"""Editing an answer in place: the stored event and the CLI session change together, or neither does."""
import asyncio
import json
import sqlite3
import time
import types
import uuid

import pytest

from pris.core import agent, db, runtime, users

PRESERVED = "preserved"


def entry(role, text_or_blocks, ident, parent):
    return {"type": role, "uuid": ident, "parentUuid": parent, "message": {"role": role, "content": text_or_blocks}}


def conversation(user, *, blocks=("Water early.",), extra=(), reply=None) -> tuple[str, str]:
    """One finished turn whose answer is `blocks`, one transcript line and one event each, as the CLI writes them.
    Returns the conversation id and the message id of the first block."""
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "web", user.id, "Garden plan", "m")
    runtime.ensure_conv_dirs(cid)
    asked = str(uuid.uuid4())
    ids = [str(uuid.uuid4()) for _ in blocks]
    lines = [{"type": "queue-operation"}, entry("user", "plan watering", asked, None)]
    lines += [
        entry("assistant", [{"type": "text", "text": text}], ident, asked) | (reply or {})
        for ident, text in zip(ids, blocks)
    ]
    lines += [line | {"compactMetadata": {"preservedMessages": {"uuids": ids}}} if line.get(PRESERVED) else line for line in extra]
    path = agent._transcript(cid)
    path.parent.mkdir(parents=True, exist_ok=True)
    # As the CLI writes it: no spaces, and a line separator that str.splitlines would cut at.
    body = "".join(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n" for line in lines)
    path.write_text(body + '{"type":"last-prompt","lastPrompt":"a b"}\n', encoding="utf-8")
    db.append_event(cid, {"type": "user", "text": "plan watering", "images": [], "files": [], "at": time.time()})
    for ident, text in zip(ids, blocks):
        db.append_event(cid, {"type": "text", "agent": None, "text": text, "msg_id": ident})
    db.append_event(cid, {
        "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "".join(blocks),
        "duration_ms": 1, "num_turns": 1, "usage": None, "total_cost_usd": 0.5, "interrupted": False, "waiting": False,
    })
    return cid, ids[0]


def edit(client, cid, seq=2, message="Water at dusk."):
    return client.post(f"/api/conversations/{cid}/edit-answer", json={"seq": seq, "message": message})


def state(cid):
    path = agent._transcript(cid)
    index = db._conn.execute("SELECT role, text FROM events_fts WHERE conversation_id = ?", (cid,)).fetchall()
    return (
        db.conversation_events(cid),
        path.read_bytes() if path.exists() else None,
        sorted(tuple(row) for row in index),
    )


def test_answer_is_rewritten_everywhere(admin_client, admin):
    cid, _ = conversation(admin)
    before = agent._transcript(cid).read_bytes().split(b"\n")

    response = edit(admin_client, cid, message="  Water at **dusk**.  ")

    assert response.status_code == 204, response.text
    events = db.conversation_events(cid)
    assert events[1]["text"] == "Water at **dusk**." and events[2]["result"] == "Water at **dusk**."
    after = agent._transcript(cid).read_bytes().split(b"\n")
    assert [n for n, (old, new) in enumerate(zip(before, after, strict=True)) if old != new] == [2]
    assert json.loads(after[2])["message"]["content"] == [{"type": "text", "text": "Water at **dusk**."}]
    assert agent._transcript(cid).stat().st_mode & 0o077 == 0
    assert cid in [row["id"] for row in db.search_conversations("dusk", user_id=admin.id)]
    assert cid not in [row["id"] for row in db.search_conversations("early", user_id=admin.id)]
    history = admin_client.get(f"/api/admin/history/{cid}").json()
    assert history["events"][1]["text"] == "Water at **dusk**."


def test_one_block_of_a_longer_message(admin_client, admin):
    cid, _ = conversation(admin, blocks=("Same words.", "Same words."))

    assert edit(admin_client, cid, seq=3).status_code == 204

    assert [ev["text"] for ev in db.conversation_events(cid)[1:3]] == ["Same words.", "Water at dusk."]
    rows = [json.loads(line) for line in agent._transcript(cid).read_text(encoding="utf-8").split("\n")[2:4]]
    assert [row["message"]["content"][0]["text"] for row in rows] == ["Same words.", "Water at dusk."]


def test_foreign_and_unknown(admin_client, member_client, admin):
    cid, _ = conversation(admin)
    before = state(cid)

    assert edit(member_client, cid).status_code == 404
    assert edit(admin_client, str(uuid.uuid4())).status_code == 404
    assert edit(admin_client, cid, seq=99).status_code == 404
    assert state(cid) == before


def test_only_the_assistants_text(admin_client, admin):
    cid, msg_id = conversation(admin)
    db.append_event(cid, {"type": "text", "agent": "toolu_1", "text": "subagent words", "msg_id": msg_id})
    db.append_event(cid, {"type": "text", "agent": None, "text": "a fork's copy of an unsaved message"})
    before = state(cid)

    for seq in (1, 3, 4, 5):
        assert edit(admin_client, cid, seq=seq).status_code == 400, seq
    assert edit(admin_client, cid, message="  \n ").status_code == 400
    assert state(cid) == before


def _lose_session(cid):
    agent._transcript(cid).unlink()


def _rewrite(old, new):
    def change(cid):
        path = agent._transcript(cid)
        path.write_bytes(path.read_bytes().replace(old, new))
    return change


def _cut_line(cid):
    with agent._transcript(cid).open("a", encoding="utf-8") as f:
        f.write('{"type":"assist')


@pytest.mark.parametrize("damage", [
    _lose_session,
    _cut_line,
    _rewrite(b'"uuid"', b'"id"'),
    _rewrite(b'"content"', b'"parts"'),
    _rewrite(b"Water early.", b"Water late."),
])
def test_unexpected_session_changes_nothing(admin_client, admin, damage):
    cid, _ = conversation(admin)
    damage(cid)
    before = state(cid)

    response = edit(admin_client, cid)

    assert response.status_code == 409 and response.json()["detail"].startswith("cannot edit")
    assert state(cid) == before
    assert not list(agent._transcript(cid).parent.glob("*.new"))


def test_failed_request_report_is_not_editable(admin_client, admin):
    cid, _ = conversation(admin, reply={"isApiErrorMessage": True})
    before = state(cid)

    assert edit(admin_client, cid).status_code == 409
    assert state(cid) == before


BOUNDARY = {"type": "system", "subtype": "compact_boundary", "uuid": "b", "parentUuid": None, "compactMetadata": {}}


def test_compacted_away(admin_client, admin):
    cid, _ = conversation(admin, extra=(BOUNDARY,))
    before = state(cid)

    response = edit(admin_client, cid)

    assert response.status_code == 409 and "compacted" in response.json()["detail"]
    assert state(cid) == before


def test_kept_through_a_compaction(admin_client, admin):
    cid, _ = conversation(admin, extra=(BOUNDARY | {PRESERVED: True},))

    assert edit(admin_client, cid).status_code == 204


def test_database_failure_puts_the_session_back(admin, monkeypatch):
    cid, _ = conversation(admin)
    before = state(cid)

    def refuse(*args):
        assert b"Water at dusk." in agent._transcript(cid).read_bytes()
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "replace_answer_text", refuse)
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(runtime.edit_answer(cid, 2, "Water at dusk."))
    assert state(cid) == before


def test_refused_while_a_turn_runs(admin_client, admin):
    cid, _ = conversation(admin)
    before = state(cid)
    runtime.RUNS[cid] = types.SimpleNamespace(turn=types.SimpleNamespace(finished=False, failed=None))

    response = edit(admin_client, cid)

    assert response.status_code == 409 and "running" in response.json()["detail"]
    assert state(cid) == before


def test_waits_for_the_cli_to_close(admin):
    """A turn that has answered keeps its CLI open for a moment, or parks it: both are gone before the write."""
    cid, _ = conversation(admin)
    closed = []

    class Client:
        async def disconnect(self):
            closed.append(b"Water early." in agent._transcript(cid).read_bytes())

    async def main():
        async def close_down():
            await asyncio.sleep(0.01)
            idle = asyncio.create_task(asyncio.sleep(60))
            agent._warm_clients[cid] = agent._WarmClient(cid, Client(), (), [], idle)
            del runtime.RUNS[cid]

        run = types.SimpleNamespace(turn=types.SimpleNamespace(finished=True, failed=None))
        runtime.RUNS[cid] = run
        run.task = asyncio.create_task(close_down())
        await runtime.edit_answer(cid, 2, "Water at dusk.")

    asyncio.run(main())

    assert closed == [True] and cid not in agent._warm_clients
    assert db.conversation_events(cid)[1]["text"] == "Water at dusk."


def test_others_conversation_stays(admin_client, admin, member):
    cid, _ = conversation(users.get_user(member.id))
    before = state(cid)

    assert edit(admin_client, cid).status_code == 404
    assert state(cid) == before
