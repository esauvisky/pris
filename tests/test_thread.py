"""The web chat's open conversation: reading it again, and what forks and edits keep. No turn reaches a model."""
import time
import uuid

from pris.core import db, runtime
from pris.core.config import load_prompt
from test_fork import conversation as cli_conversation, fork, sse, turns  # noqa: F401 (a fixture)


def conversation(user) -> str:
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "web", user.id, "Garden plan", "m")
    db.append_event(cid, {"type": "user", "text": "plan", "images": [], "files": [], "at": time.time()})
    return cid


def test_an_open_conversation_is_sent_again_only_after_something_happened(admin, admin_client, member_client):
    cid = conversation(admin)
    drawn = admin_client.get(f"/api/conversations/{cid}").json()["activity"]
    assert admin_client.get(f"/api/conversations/{cid}", params={"activity": drawn}).status_code == 204
    assert member_client.get(f"/api/conversations/{cid}", params={"activity": drawn}).status_code == 404
    db.append_event(cid, {"type": "notice", "text": "from another surface"})
    again = admin_client.get(f"/api/conversations/{cid}", params={"activity": drawn})
    assert again.status_code == 200 and again.json()["events"][-1]["text"] == "from another surface"
    assert again.json()["activity"] != drawn


def test_a_fork_links_both_ways_and_marks_its_row(turns, admin, member, admin_client, member_client):
    cid = cli_conversation(admin)
    drawn = admin_client.get(f"/api/conversations/{cid}").json()
    assert (drawn["fork"], drawn["fork_of"], drawn["forks"]) == (False, None, [])
    new = fork(admin_client, cid)
    # The original hears of the copy at its next look.
    again = admin_client.get(f"/api/conversations/{cid}", params={"activity": drawn["activity"]})
    assert again.status_code == 200 and again.json()["forks"] == [{"id": new, "title": "Fork: Garden plan"}]
    copy = admin_client.get(f"/api/conversations/{new}").json()
    assert (copy["fork"], copy["fork_of"], copy["forks"]) == (True, {"id": cid, "title": "Garden plan"}, [])
    db.set_conversation_title(new, "Renamed by the model")
    rows = {row["id"]: row["fork"] for row in admin_client.get("/api/conversations").json()}
    assert rows[new] is True and rows[cid] is False
    assert member_client.get(f"/api/conversations/{new}").status_code == 404
    # A copy of somebody else's conversation says it is one and names nothing.
    theirs = str(uuid.uuid4())
    db.copy_conversation(
        cid, theirs, source="telegram", user_id=member.id, title="Fork", session_id="s", rewrite=lambda ev: ev
    )
    copy = member_client.get(f"/api/conversations/{theirs}").json()
    assert (copy["fork"], copy["fork_of"]) == (True, None)
    assert [f["id"] for f in admin_client.get(f"/api/conversations/{cid}").json()["forks"]] == [new]


def test_edit_and_retry_keep_the_fork_notice(turns, admin, admin_client):
    cid = cli_conversation(admin)
    new = fork(admin_client, cid, "/fork try rye")

    def asked() -> tuple[int, dict]:
        return [(s, e) for s, e in db.conversation_events_with_seq(new) if e["type"] == "user"][-1]

    for message in ("try spelt", "try oats"):
        response = admin_client.post(f"/api/conversations/{new}/edit", json={"seq": asked()[0], "message": message})
        assert response.status_code == 200, response.text
        assert turns[-1].prompt.startswith("This conversation was forked") and turns[-1].prompt.endswith(message)
        assert asked()[1]["fork"] is True and asked()[1]["text"] == message
    for command in ("/retry", "/retry try barley", "/retry try corn"):
        response = admin_client.post("/api/chat", json={"conversation_id": new, "message": command})
        assert response.status_code == 200, response.text
        assert turns[-1].prompt.startswith("This conversation was forked") and asked()[1]["fork"] is True
    assert turns[-1].prompt.endswith("try corn")


def test_edit_and_retry_after_an_unanswered_first_turn(turns, admin, admin_client):
    cid = conversation(admin)  # stopped before the model said anything: the message alone
    db.append_event(cid, {"type": "user", "text": "north bed only", "images": [], "files": [], "at": time.time()})

    def asked() -> tuple[int, dict]:
        return [(s, e) for s, e in db.conversation_events_with_seq(cid) if e["type"] == "user"][-1]

    response = admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": asked()[0], "message": "south bed only"})
    assert response.status_code == 200, response.text
    assert asked()[1]["text"] == "south bed only" and db.get_conversation(cid)["session_id"] != cid
    for _ in range(2):
        assert turns[-1].prompt.count("\nplan\n") == 1 and turns[-1].prompt.endswith("south bed only")
        assert turns[-1].session_id == db.get_conversation(cid)["session_id"] and turns[-1].resume_at is None
        assert asked()[1]["unanswered"] == "plan"
        response = admin_client.post("/api/chat", json={"conversation_id": cid, "message": "/retry"})
        assert response.status_code == 200, response.text


def test_an_answer_is_stored_with_the_time_it_arrived(monkeypatch, admin, admin_client):
    class Answering:
        def __init__(self, **kwargs):
            vars(self).update(kwargs)
            self.finished, self.failed, self.interrupting = False, None, False
            self.started_at = time.time()

        async def events(self):
            yield {"type": "text", "agent": "sub", "text": "a subagent's"}
            yield {"type": "text", "agent": None, "text": "Water early."}
            self.finished = True
            yield {
                "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "Water early.",
                "duration_ms": 1, "num_turns": 1, "usage": None, "total_cost_usd": None,
                "interrupted": False, "waiting": False,
            }

    monkeypatch.setattr(runtime, "Turn", Answering)
    before = time.time()
    response = admin_client.post("/api/chat", json={"message": "plan"})
    assert response.status_code == 200, response.text
    stored = db.conversation_events(sse(response)[0]["id"])
    subagent, answer = [e for e in stored if e["type"] == "text"]
    assert "at" not in subagent and before <= answer["at"] <= time.time()


def test_a_prompt_built_anew_wraps_files_images_fork_and_unanswered_in_that_order(turns, admin, admin_client):
    cid = conversation(admin)  # stopped before the model said anything
    uploads = runtime.ensure_conv_dirs(cid) / "uploads"
    (uploads / "x.png").write_bytes(b"png")
    (uploads / "a.txt").write_text("hose", encoding="utf-8")
    db.append_event(cid, {
        "type": "user", "text": "south bed", "images": ["x.png"], "image_numbers": [3], "fork": True,
        "files": [{"name": "a.txt", "stored": "a.txt"}], "at": time.time(),
    })

    def built(text: str) -> str:
        files = load_prompt("attached-file", path=str(uploads / "a.txt"), name="a.txt")
        prompt = load_prompt("attached-files", text=text, files=files)
        prompt = load_prompt("attached-images", text=prompt, labels="[Image #3]")
        prompt = load_prompt("fork", text=prompt)
        return load_prompt("unanswered", earlier="plan", text=prompt)

    seq = db.conversation_events_with_seq(cid)[-1][0]
    response = admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": seq, "message": "north bed"})
    assert response.status_code == 200, response.text
    assert turns[-1].prompt == built("north bed")
    # Sent again as stored, then with new words.
    for command, text in (("/retry", "north bed"), ("/retry east bed", "east bed")):
        response = admin_client.post("/api/chat", json={"conversation_id": cid, "message": command})
        assert response.status_code == 200, response.text
        assert turns[-1].prompt == built(text)


def test_continue_stays_in_the_stopped_turn(turns, admin, admin_client):
    cid = conversation(admin)
    asked = db.conversation_events(cid)[0]
    stop = db.append_event(cid, {"type": "result", "interrupted": True, "duration_ms": 10})
    body = {"stop_seq": stop, "user_at": asked["at"]}
    url = f"/api/conversations/{cid}/continue"
    response = admin_client.post(url, json=body)
    assert response.status_code == 204, response.text
    assert turns[0].prompt == asked["text"]  # stopped before even the first CLI message was saved
    events = admin_client.get(f"/api/conversations/{cid}").json()["events"]
    assert [ev["text"] for ev in events if ev["type"] == "user"] == ["plan"]
    assert events[1]["continued"] is True
    assert admin_client.post(url, json=body).status_code == 409
    assert len(turns) == 1


def test_undo_steer_resumes_after_the_last_tool_result(turns, admin, admin_client, member_client):
    cid = cli_conversation(admin)
    db.append_event(cid, {"type": "user", "text": "water", "images": [], "files": [], "at": time.time()})
    db.append_event(cid, {"type": "tool_result", "msg_id": "checkpoint", "content": "wet"})
    stop = db.append_event(cid, {"type": "result", "interrupted": True, "duration_ms": 10})
    db.append_event(cid, {"type": "brain", "files": []})
    at = time.time()
    undo = db.append_event(cid, {"type": "user", "text": "oops", "images": [], "files": [], "at": at, "steered": True})
    db.append_event(cid, {"type": "text", "text": "unwanted", "agent": None})
    body = {"stop_seq": stop, "user_at": at, "undo_seq": undo}
    url = f"/api/conversations/{cid}/continue"
    assert member_client.post(url, json=body).status_code == 404
    assert admin_client.post(url, json=body | {"user_at": at - 1}).status_code == 409
    response = admin_client.post(url, json=body)
    assert response.status_code == 204, response.text
    assert turns[0].resume_at == "checkpoint" and turns[0].prompt == load_prompt("continue")
    events = db.conversation_events(cid)
    assert [ev["text"] for ev in events if ev["type"] == "user"] == ["plan watering", "water"]
    assert events[stop - 1]["continued"] is True and events[stop]["type"] == "brain"
    assert "unwanted" not in str(events) and load_prompt("continue") not in str(events)


def test_recovery_refuses_regular_and_superseded_messages(turns, admin, admin_client):
    cid = conversation(admin)
    stop = db.append_event(cid, {"type": "result", "interrupted": True, "duration_ms": 10})
    at = time.time()
    msg = {"type": "user", "text": "later", "images": [], "files": [], "at": at}
    undo = db.append_event(cid, msg)
    body = {"stop_seq": stop, "user_at": at, "undo_seq": undo}
    url = f"/api/conversations/{cid}/continue"
    assert admin_client.post(url, json=body).status_code == 409
    db.delete_events_from(cid, undo)
    db.append_event(cid, msg | {"steered": True})
    db.append_event(cid, msg | {"at": at + 1})
    before = db.conversation_events(cid)
    assert admin_client.post(url, json=body).status_code == 409
    assert db.conversation_events(cid) == before and not turns
