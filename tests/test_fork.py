"""/fork: a conversation copied with its events, files and CLI session. No turn reaches a model."""
import asyncio
import dataclasses
import json
import time
import types
import uuid

import pytest

from pris.channels.telegram import bot as tg_bot
from pris.core import agent, db, runtime, users
from pris.core.config import CONVERSATIONS_DIR, load_config


@pytest.fixture
def turns(monkeypatch):
    """Stands in for agent.Turn: records each turn started and answers "Done" at once."""
    seen = []

    class FakeTurn:
        def __init__(self, **kwargs):
            vars(self).update(kwargs)
            self.finished, self.failed, self.interrupting = False, None, False
            self.started_at = time.time()
            seen.append(self)

        async def events(self):
            self.finished = True
            yield {
                "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "Done",
                "duration_ms": 1, "num_turns": 1, "usage": None, "total_cost_usd": None,
                "interrupted": False, "waiting": False,
            }

    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    return seen


def conversation(user, source="web") -> str:
    """One finished turn with an upload, an output file, a saved tool output and a CLI transcript."""
    cid = str(uuid.uuid4())
    db.create_conversation(cid, source, user.id, "Garden plan", "m-conv")
    db.set_conversation_effort(cid, "low")
    db.set_conversation_model(cid, "m-conv")
    folder = runtime.ensure_conv_dirs(cid)
    (folder / "uploads" / "a.txt").write_text("hose", encoding="utf-8")
    (folder / "out" / "plan.md").write_text("plan", encoding="utf-8")
    asked, answered = str(uuid.uuid4()), str(uuid.uuid4())
    path = agent._transcript(cid)
    saved = path.parent / cid / "tool-results" / "r.txt"
    saved.parent.mkdir(parents=True)
    saved.write_text("long output", encoding="utf-8")
    entries = [
        {"type": "user", "uuid": asked, "parentUuid": None, "sessionId": cid,
         "message": {"role": "user", "content": f"Read {folder}/uploads/a.txt"}},
        {"type": "assistant", "uuid": answered, "parentUuid": asked, "sessionId": cid,
         "message": {"role": "assistant", "content": [{"type": "text", "text": f"Saved in {saved}"}]}},
        {"type": "cost-state", "totalCostUSD": 0.5},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    db.append_event(cid, {
        "type": "user", "text": "plan watering", "prompt": f"plan watering\n{folder}/uploads/a.txt",
        "images": [], "files": [{"name": "a.txt", "stored": "a.txt"}], "at": time.time(),
    })
    db.append_event(cid, {"type": "text", "agent": None, "text": "Water early.", "msg_id": answered})
    db.append_event(cid, {
        "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "Water early.",
        "duration_ms": 1, "num_turns": 1, "usage": None, "total_cost_usd": 0.5, "interrupted": False, "waiting": False,
    })
    return cid


def snapshot(cid):
    folder = CONVERSATIONS_DIR / cid
    files = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    transcript = agent._transcript(db.get_conversation(cid)["session_id"]).read_bytes()
    return db.get_conversation(cid), db.conversation_events(cid), files, transcript


def sse(response):
    return [json.loads(frame.removeprefix("data: ")) for frame in response.text.split("\n\n") if frame]


def fork(client, cid, message="/fork"):
    response = client.post("/api/chat", json={"conversation_id": cid, "message": message})
    assert response.status_code == 200, response.text
    return sse(response)[0]["id"]


def test_fork_copies_the_conversation_and_leaves_the_original(turns, admin, admin_client):
    cid = conversation(admin)
    before = snapshot(cid)
    new = fork(admin_client, cid)
    assert new != cid and turns == [] and snapshot(cid) == before

    conv = db.get_conversation(new)
    assert (conv["user_id"], conv["source"], conv["title"]) == (admin.id, "web", "Fork: Garden plan")
    assert conv["session_id"] not in (cid, new) and conv["resume_at"] is None
    assert db.conversation_effort(new) == "low" and db.conversation_model(new) == "m-conv"
    assert (CONVERSATIONS_DIR / new / "uploads" / "a.txt").read_text() == "hose"
    assert (CONVERSATIONS_DIR / new / "out" / "plan.md").read_text() == "plan"
    assert [r["id"] for r in db.search_conversations("early", user_id=admin.id) if r["id"] in (cid, new)].count(new) == 1

    events = db.conversation_events(new)
    assert [e["type"] for e in events] == ["user", "text", "result", "notice"]
    assert events[0]["prompt"] == f"plan watering\n{CONVERSATIONS_DIR / new}/uploads/a.txt"
    # The CLI counts the copy's cost from zero.
    assert events[2]["total_cost_usd"] is None and events[3]["text"] == 'Forked from "Garden plan".'

    transcript = agent._transcript(conv["session_id"]).read_text(encoding="utf-8")
    assert cid not in transcript.replace(f'"sessionId":"{cid}"', "")
    assert (agent._transcript(cid).parent / conv["session_id"] / "tool-results" / "r.txt").read_text() == "long output"
    # The copied events point at the messages of the copied session, so it can be rewound.
    uuids = [json.loads(line).get("uuid") for line in transcript.splitlines()]
    assert events[1]["msg_id"] in uuids and events[1]["msg_id"] != before[1][1]["msg_id"]

    # Neither affects the other.
    db.append_event(cid, {"type": "user", "text": "more", "images": [], "files": [], "at": time.time()})
    (CONVERSATIONS_DIR / new / "out" / "plan.md").write_text("changed", encoding="utf-8")
    assert len(db.conversation_events(new)) == 4 and (CONVERSATIONS_DIR / cid / "out" / "plan.md").read_text() == "plan"


def test_fork_with_a_prompt_starts_it_in_the_copy(turns, admin, admin_client):
    cid = conversation(admin)
    before = snapshot(cid)
    new = fork(admin_client, cid, "/fork /status of the\n roses")
    turn, = turns
    assert turn.conversation_id == new
    assert turn.session_id == db.get_conversation(new)["session_id"]
    assert turn.prompt.startswith("This conversation was forked") and turn.prompt.endswith("/status of the\n roses")
    assert db.get_conversation(new)["title"] == "Fork: Garden plan [/status of the roses]"
    user = [e for e in db.conversation_events(new) if e["type"] == "user"][-1]
    assert user["text"] == "/status of the\n roses" and user["prompt"] == turn.prompt
    assert snapshot(cid) == before


def test_fork_takes_attachments_to_the_copy(turns, admin, admin_client):
    cid = conversation(admin)
    response = admin_client.post("/api/chat", json={
        "conversation_id": cid, "message": "/fork", "files": [{"name": "b.txt", "data": "aGk="}],
    })
    new = sse(response)[0]["id"]
    assert new != cid and turns[0].conversation_id == new
    stored = [e for e in db.conversation_events(new) if e["type"] == "user"][-1]["files"][0]["stored"]
    assert (CONVERSATIONS_DIR / new / "uploads" / stored).read_text() == "hi"
    assert not (CONVERSATIONS_DIR / cid / "uploads" / stored).exists()


def test_fork_refuses_an_empty_conversation(turns, admin, admin_client):
    def refusal(cid):
        response = admin_client.post("/api/chat", json={"conversation_id": cid, "message": "/fork go"})
        assert response.status_code == 400
        return response.json()["detail"]

    assert refusal(None) == "nothing to fork yet: send a message first"
    empty = str(uuid.uuid4())
    db.create_conversation(empty, "web", admin.id, "no turn yet", "m")
    assert refusal(empty) == "nothing to fork yet: send a message first"
    db.append_event(empty, {"type": "user", "text": "hi", "images": [], "files": [], "at": time.time()})
    assert refusal(empty) == "cannot fork: this conversation has no saved session"
    assert turns == [] and len([c for c in db.list_conversations(user_id=admin.id) if c["title"] == "no turn yet"]) == 1


def test_fork_serves_only_the_callers_conversation(turns, admin, member_client, unlinked_client):
    cid = conversation(admin)
    count = len(db.list_conversations(limit=10_000))
    body = {"conversation_id": cid, "message": "/fork"}
    assert member_client.post("/api/chat", json=body).status_code == 404
    assert unlinked_client.post("/api/chat", json=body).status_code == 403
    assert len(db.list_conversations(limit=10_000)) == count


def test_a_running_turn_goes_on_and_the_copy_is_closed(admin, admin_client):
    cid = conversation(admin)
    db.append_event(cid, {"type": "user", "text": "and now?", "images": [], "files": [], "at": time.time()})
    db.append_event(cid, {"type": "question", "id": "q1", "question": "Which?", "options": None, "multi": False})
    db.append_event(cid, {"type": "text", "agent": None, "text": "Looking.", "msg_id": str(uuid.uuid4())})
    turn = types.SimpleNamespace(channel="web", finished=False, failed=None, started_at=time.time())
    runtime.RUNS[cid] = types.SimpleNamespace(turn=turn)
    before = db.conversation_events(cid)
    new = fork(admin_client, cid)
    assert db.conversation_events(cid) == before and runtime.is_running(cid) and not runtime.is_running(new)
    events = db.conversation_events(new)
    assert [e["type"] for e in events[-3:]] == ["question_answered", "result", "notice"]
    assert events[-3]["status"] == "cancelled" and events[-1]["text"].endswith("goes on there.")
    # Not in the CLI's history yet, so no point to rewind to.
    assert "msg_id" not in events[-4]


def test_a_titled_fork_is_named_by_the_model_unless_its_topic_names_it(admin):
    cid = conversation(admin)
    for rename in (True, False):
        new = asyncio.run(runtime.fork_conversation(
            cid, source="web", actor=users.actor_for_user(admin), prompt="", rename=rename,
        ))
        assert (db.count_titled_message(new) is not None) is rename


def telegram_dispatcher(monkeypatch, topics):
    cfg = load_config()
    cfg_with_tg = dataclasses.replace(
        cfg, telegram=dataclasses.replace(cfg.telegram, bot_token="123456:TESTTOKEN", topics=topics)
    )
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg_with_tg)
    sent, delivered = [], []

    async def call(bot, method, request_timeout=None):
        sent.append(method)
        return types.SimpleNamespace(message_id=900 + len(sent), message_thread_id=77)

    async def me(bot):
        return types.SimpleNamespace(username="prisbot")

    async def deliver(bot, cfg, chat_id, topic_id, started, **kwargs):
        delivered.append((chat_id, topic_id, started.conversation_id))

    monkeypatch.setattr(tg_bot.Bot, "__call__", call)
    monkeypatch.setattr(tg_bot.Bot, "me", me)
    monkeypatch.setattr(tg_bot, "deliver_turn_to_chat", deliver)
    _, dp = tg_bot.build_telegram_bot(cfg_with_tg)
    handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
    return handlers, sent, delivered


def telegram_message(user, chat_id, **fields):
    return types.SimpleNamespace(**{
        "message_id": 501, "text": None, "caption": None, "from_user": types.SimpleNamespace(id=int(user.telegram_id)),
        "chat": types.SimpleNamespace(id=chat_id, type="private"), "is_topic_message": False, "message_thread_id": None,
        "quote": None, "reply_to_message": None, "media_group_id": None,
        "answer": lambda text, reply_markup=None: types.SimpleNamespace(text=text),
    } | fields)


def test_telegram_fork_moves_the_chat_to_the_copy(turns, admin, monkeypatch):
    handlers, sent, delivered = telegram_dispatcher(monkeypatch, topics=False)
    cid = conversation(admin, "telegram")
    db.ensure_chat_session("8001", cid)
    db.set_chat_state("8001", active_conversation_id=cid)
    before = snapshot(cid)
    asyncio.run(handlers["handle_command"](telegram_message(admin, 8001, text="/fork and the roses?")))
    new = db.get_chat_state("8001")["active_conversation_id"]
    assert new != cid and snapshot(cid) == before
    assert sent[0].text == "forked: this chat is now in the copy, session 2. The original stays as it was."
    assert delivered == [(8001, None, new)] and turns[0].conversation_id == new
    assert turns[0].prompt.endswith("and the roses?")
    assert db.telegram_message_conversation("8001", 501) == new


def test_telegram_fork_opens_a_topic(turns, admin, monkeypatch):
    handlers, sent, delivered = telegram_dispatcher(monkeypatch, topics=True)
    cid = conversation(admin, "telegram")
    db.set_chat_state("8002:5", active_conversation_id=cid, effort="high")
    in_topic = {"is_topic_message": True, "message_thread_id": 5}
    asyncio.run(handlers["handle_command"](telegram_message(admin, 8002, text="/fork", **in_topic)))
    state = db.get_chat_state("8002:77")
    new = state["active_conversation_id"]
    assert new != cid and state["effort"] == "high" and db.get_chat_state("8002:5")["active_conversation_id"] == cid
    assert sent[0].name == "Fork: Garden plan" and db.get_telegram_topic(8002, 77)["name"] == sent[0].name
    assert sent[1].message_thread_id == 5 and "https://t.me/prisbot/77" in sent[1].text
    assert turns == [] and delivered == [] and db.count_titled_message(new) is None


def test_telegram_fork_refusals(turns, admin, monkeypatch):
    handlers, sent, _ = telegram_dispatcher(monkeypatch, topics=False)
    asyncio.run(handlers["handle_command"](telegram_message(admin, 8003, text="/fork")))
    asyncio.run(handlers["handle_message"](telegram_message(admin, 8003, caption="/fork look")))
    assert [m.text for m in sent] == ["nothing to fork yet: send a message first.", "/fork takes text only."]
    handlers, sent, _ = telegram_dispatcher(monkeypatch, topics=True)
    asyncio.run(handlers["handle_command"](telegram_message(admin, 8003, text="/fork")))
    assert [m.text for m in sent] == ["turns run in topics here: send /fork in the topic."]
    assert turns == []


def test_btw_fork_embeds_side_exchanges_and_preserves_them_on_edit(turns, admin, admin_client):
    cid = conversation(admin)
    before = snapshot(cid)
    response = admin_client.post(f"/api/conversations/{cid}/btw/fork", json={
        "reply": "implement option 2",
        "earlier": [{"question": "compare options", "answer": "Option 2 is simpler."}],
    })
    assert response.status_code == 200, response.text
    new = response.json()["id"]
    assert new != cid and snapshot(cid) == before
    assert len(turns) == 1 and turns[0].conversation_id == new
    assert "Asked earlier in this side chat: compare options" in turns[0].prompt
    assert "You answered: Option 2 is simpler." in turns[0].prompt
    assert turns[0].prompt.endswith("implement option 2")
    events = db.conversation_events_with_seq(new)
    user_seq, user_ev = [(s, e) for s, e in events if e["type"] == "user"][-1]
    assert user_ev["text"] == "implement option 2"
    assert user_ev["fork"] is True
    assert user_ev["btw"] == [{"question": "compare options", "answer": "Option 2 is simpler."}]

    # Editing that forked turn keeps both the fork notice and the /btw context.
    edit_res = admin_client.post(f"/api/conversations/{new}/edit", json={"seq": user_seq, "message": "implement option 3"})
    assert edit_res.status_code == 200, edit_res.text
    assert len(turns) == 2
    assert "Asked earlier in this side chat: compare options" in turns[1].prompt
    assert turns[1].prompt.endswith("implement option 3")


def test_btw_fork_refuses_empty_reply_and_foreign_conversation(turns, admin, member, admin_client, member_client):
    cid = conversation(admin)
    assert admin_client.post(f"/api/conversations/{cid}/btw/fork", json={"reply": "   "}).status_code == 400
    assert member_client.post(f"/api/conversations/{cid}/btw/fork", json={"reply": "hi"}).status_code == 404
    assert turns == []
