"""The full prompt of a user message in admin #history: its event plus what the CLI's transcript says was sent."""
import json
import uuid

import pytest

from pris.core import agent, db, runtime

TOOLS = [{"name": "Read", "description": "Reads a file.", "input_schema": {"type": "object"}}]


def user_row(ident, parent, text, **more):
    return {"type": "user", "uuid": ident, "parentUuid": parent, "message": {"role": "user", "content": [{"type": "text", "text": text}]}} | more


def reminder(ident, parent, text):
    return {"type": "attachment", "uuid": ident, "parentUuid": parent, "attachment": {"type": "date"}, "rendered": [{"content": text}]}


def snapshot(ident, parent, text):
    return {"type": "attachment", "uuid": ident, "parentUuid": parent, "attachment": {"type": "prompt_snapshot", "systemPrompt": [text]}}


def request(name):
    return [
        {"type": "api-request-shape", "shapeHash": name, "shape": {"system": [{"type": "text", "text": "prefix"}, {"type": "text", "text": name}], "tools": TOOLS}},
        {"type": "api-request", "shapeHash": name},
    ]


def answer(ident, parent):
    return {"type": "assistant", "uuid": ident, "parentUuid": parent, "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}


def conversation(user, rows, events) -> str:
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "cron", user.id, "Job", "m")
    path = agent._transcript(cid)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The last line is one the CLI is still writing.
    path.write_text("".join(json.dumps(row) + "\n" for row in rows) + '{"type":"assis', encoding="utf-8")
    for event in events:
        db.append_event(cid, event)
    return cid


def asked(text, **more):
    return {"type": "user", "text": text, "images": [], "files": [], "at": 1.0} | more


def answered(ident):
    return {"type": "text", "agent": None, "text": "ok", "msg_id": ident}


RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "ok", "duration_ms": 1,
    "num_turns": 1, "usage": None, "total_cost_usd": 0.5, "interrupted": False, "waiting": False,
}


def prompt(client, cid, seq):
    response = client.get(f"/api/admin/history/{cid}/prompt/{seq}")
    assert response.status_code == 200, response.text
    return response.json()


def test_each_turn_has_its_own_prompt(admin_client, admin):
    rows = [
        user_row("u1", None, "wrapped job"), reminder("r1", "u1", "today"), reminder("r2", "r1", "skills"),
        snapshot("s1", "r2", "one"), *request("one"), answer("a1", "s1"),
        user_row("u2", "a1", "and now?"), reminder("r3", "u2", "tools changed"), *request("two"), answer("a2", "r3"),
    ]
    cid = conversation(admin, rows, [asked("job", prompt="wrapped job"), answered("a1"), RESULT, asked("and now?"), answered("a2"), RESULT])

    events = admin_client.get(f"/api/admin/history/{cid}").json()["events"]
    assert [ev["seq"] for ev in events if ev["type"] == "user"] == [1, 4]
    assert prompt(admin_client, cid, 1) == {
        "message": "wrapped job", "sent": {"system": "prefix\n\none", "reminders": ["today", "skills"], "tools": TOOLS},
    }
    assert prompt(admin_client, cid, 4) == {
        "message": "and now?", "sent": {"system": "prefix\n\ntwo", "reminders": ["tools changed"], "tools": TOOLS},
    }


def test_a_skill_loaded_or_a_result_is_not_the_message(admin_client, admin):
    result = {"type": "user", "uuid": "t1", "parentUuid": "u1", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x"}]}}
    rows = [user_row("u1", None, "do it"), result, user_row("k1", "t1", "Base directory", isMeta=True), *request("one"), answer("a1", "k1")]
    cid = conversation(admin, rows, [asked("do it"), answered("a1"), RESULT])

    assert prompt(admin_client, cid, 1)["sent"]["system"] == "prefix\n\none"


def test_messages_steered_in_together(admin_client, admin):
    rows = [user_row("u1", None, "first\n\nsecond"), reminder("r1", "u1", "today"), *request("one"), answer("a1", "r1")]
    cid = conversation(admin, rows, [asked("first", steered=True), asked("second", steered=True), answered("a1"), RESULT])

    first, second = prompt(admin_client, cid, 1), prompt(admin_client, cid, 2)
    assert (first["message"], second["message"]) == ("first", "second")
    assert first["sent"] == second["sent"] and first["sent"]["reminders"] == ["today"]


def test_message_before_a_compaction(admin_client, admin):
    boundary = {"type": "system", "subtype": "compact_boundary", "uuid": "b1", "parentUuid": None, "logicalParentUuid": "u1"}
    rows = [user_row("u1", None, "so?"), boundary, user_row("c1", "b1", "This session is being continued", isCompactSummary=True), *request("one"), answer("a1", "c1")]
    cid = conversation(admin, rows, [asked("so?"), answered("a1"), RESULT])

    assert prompt(admin_client, cid, 1)["sent"]["tools"] == TOOLS


def test_copied_session_keeps_no_tools(admin_client, admin):
    rows = [user_row("u1", None, "hi"), snapshot("s1", "u1", "one"), answer("a1", "s1")]
    cid = conversation(admin, rows, [asked("hi"), answered("a1"), RESULT])

    assert prompt(admin_client, cid, 1)["sent"] == {"system": "one", "reminders": [], "tools": None}


def test_only_the_message_when_nothing_else_is_known(admin_client, admin):
    rows = [user_row("u1", None, "later"), *request("one"), answer("a1", "u1")]
    # Stopped before any reply; died without a trace, so the next message's reply is not its own.
    stopped = conversation(admin, rows, [asked("early"), RESULT, asked("later"), answered("a1")])
    died = conversation(admin, rows, [asked("early"), asked("later"), answered("a1")])
    gone = conversation(admin, rows, [asked("later"), answered("a1")])
    agent._transcript(gone).unlink()

    assert prompt(admin_client, stopped, 1) == {"message": "early", "sent": None}
    assert prompt(admin_client, died, 1) == {"message": "early", "sent": None}
    assert prompt(admin_client, gone, 1) == {"message": "later", "sent": None}


def test_refusals(admin_client, member_client, admin):
    cid = conversation(admin, [], [asked("hi"), RESULT])

    for path in (f"{cid}/prompt/2", f"{cid}/prompt/9", f"{uuid.uuid4()}/prompt/1"):
        assert admin_client.get(f"/api/admin/history/{path}").status_code == 404, path
    assert member_client.get(f"/api/admin/history/{cid}/prompt/1").status_code == 403
    with pytest.raises(KeyError):
        runtime.full_prompt(cid, 0)
