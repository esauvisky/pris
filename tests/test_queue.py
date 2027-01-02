"""Messages queued for when the running turn ends. The agent is stubbed; runs, events and the table are real."""
import asyncio
import dataclasses
import time
import types
import uuid

import pytest
from aiogram.methods import EditMessageText
from aiogram.types import Chat, Message

from pris.channels.telegram import bot as tg_bot
from pris.core import db, runtime, users
from pris.core.config import load_config


class FakeTurn:
    """Answers when its gate opens, as a stopped turn once it was stopped."""

    turns: list["FakeTurn"] = []

    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)
        self.finished = False
        self.failed = None
        self.pending: list = []
        self.stopping = False
        self.interrupting = False
        self.started_at = time.time()
        self.gate = asyncio.Event()
        self.steered: list[str] = []
        FakeTurn.turns.append(self)

    async def events(self):
        await self.gate.wait()
        yield {"type": "text", "agent": None, "text": f"re: {self.prompt}"}
        self.finished = True
        yield {
            "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "", "duration_ms": 1,
            "num_turns": 1, "usage": None, "total_cost_usd": None, "interrupted": self.stopping, "waiting": False,
        }

    async def steer(self, prompt: str, images: list[dict], user_event: dict) -> None:
        self.steered.append(prompt)

    async def stop(self) -> None:
        self.stopping = True
        self.gate.set()

    def terminate(self) -> None:
        pass


@pytest.fixture(autouse=True)
def empty_queue():
    """What one test leaves waiting must not be resumed by another."""
    yield
    db._conn.execute("DELETE FROM queued_messages")


@pytest.fixture
def fake_turns(monkeypatch):
    FakeTurn.turns = []
    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    return FakeTurn.turns


def _conversation(user, source: str = "web") -> str:
    cid = str(uuid.uuid4())
    db.create_conversation(cid, source, user.id, "queue", "m")
    return cid


def _busy(cid: str) -> None:
    turn = types.SimpleNamespace(channel="web", finished=False, failed=None)
    runtime.RUNS[cid] = types.SimpleNamespace(turn=turn, notify=lambda: None)


def _event(text: str) -> dict:
    return {"type": "user", "text": text, "images": [], "files": [], "at": time.time()}


async def _start(cid: str, user, text: str) -> None:
    await runtime.start_or_steer(
        load_config(), cid, source="web", actor=users.actor_for_user(user), own_chat=True, prompt=text, images=[],
        user_event=_event(text), model=None, effort=None,
    )


def _queue(cid: str, user, text: str) -> None:
    runtime.enqueue(
        cid, source="web", actor=users.actor_for_user(user), chat_key=f"web:{user.id}", own_chat=True, prompt=text,
        user_event=_event(text),
    )


async def _until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def _asked(cid: str) -> list[str]:
    return [ev["text"] for ev in db.conversation_events(cid) if ev["type"] == "user"]


def _waiting(cid: str) -> list[tuple[str, bool]]:
    return [(q["text"], q["held"]) for q in runtime.queue_view(cid)]


def test_undo_a_web_steer_while_its_answer_runs(admin, monkeypatch):
    cid = _conversation(admin)

    class SteeringTurn(FakeTurn):
        async def steer(self, prompt, images, user_event):
            self.pending.append((prompt, images, user_event))
            self.gate.set()

        async def events(self):
            await self.gate.wait()
            if self.pending:
                yield {"type": "tool_result", "msg_id": "checkpoint", "content": "wet", "tool_use_id": "read"}
                yield {"type": "result", "interrupted": True, "usage": None, "total_cost_usd": None}
                self.gate.clear()
                yield self.pending.pop()[2]
            async for event in super().events():
                yield event

    monkeypatch.setattr(runtime, "Turn", SteeringTurn)

    async def play():
        await _start(cid, admin, "first")
        first = runtime.RUNS[cid].turn
        await _start(cid, admin, "oops")
        await _until(lambda: len(_asked(cid)) == 2)
        last = db.conversation_events(cid)[-1]
        assert last["steered"] is True
        await runtime.start_or_steer(
            load_config(), cid, source="web", actor=users.actor_for_user(admin), own_chat=True, prompt="resume",
            images=[], user_event=runtime.Recovery(3, last["at"], 4), model=None, effort=None,
        )
        resumed = runtime.RUNS[cid]
        assert first.stopping and resumed.turn.resume_at == "checkpoint"
        resumed.turn.gate.set()
        await resumed.task
        assert _asked(cid) == ["first"]

    asyncio.run(play())


def test_web_queue_routes_keep_a_message_waiting(admin, admin_client):
    cid = _conversation(admin)
    _busy(cid)
    sent = admin_client.post("/api/chat", json={"conversation_id": cid, "message": "after this", "queue": True})
    assert sent.status_code == 200 and sent.json()["idle"] is False
    (item,) = sent.json()["items"]
    assert (item["text"], item["held"]) == ("after this", False)
    body = admin_client.get(f"/api/conversations/{cid}").json()
    # Waiting, not said: it is no event of the conversation yet.
    assert body["queued"] == [item] and body["events"] == [] and body["starting"] is False

    removed = admin_client.delete(f"/api/conversations/{cid}/queue/{item['id']}")
    assert removed.json() == {"removed": {"text": "after this", "images": [], "files": []}, "items": []}
    assert admin_client.delete(f"/api/conversations/{cid}/queue/{item['id']}").status_code == 404
    assert admin_client.post("/api/chat", json={"message": "x", "queue": True}).status_code == 400


def test_queue_routes_serve_only_the_callers_conversations(admin, member, admin_client, member_client, unlinked_client):
    cid = _conversation(admin)
    _busy(cid)
    _queue(cid, admin, "mine")
    (item,) = runtime.queue_view(cid)
    url = f"/api/conversations/{cid}/queue/{item['id']}"
    assert member_client.delete(url).status_code == 404
    assert member_client.post(f"{url}/send").status_code == 404
    assert member_client.post("/api/chat", json={"conversation_id": cid, "message": "x", "queue": True}).status_code == 404
    assert unlinked_client.delete(url).status_code == 403 and unlinked_client.post(f"{url}/send").status_code == 403
    # A foreign message under the caller's own conversation id answers the same.
    own = _conversation(member)
    assert member_client.delete(f"/api/conversations/{own}/queue/{item['id']}").status_code == 404
    assert member_client.post(f"/api/conversations/{own}/queue/{item['id']}/send").status_code == 404
    assert _waiting(cid) == [("mine", False)]


def test_queued_messages_go_in_order_when_the_turn_ends(admin, fake_turns):
    cid = _conversation(admin)

    async def play():
        await _start(cid, admin, "first")
        _queue(cid, admin, "second")
        _queue(cid, admin, "third")
        seen: list[dict] = []

        async def watch() -> None:
            async for event in runtime.follow(cid, 0, queue=True):
                seen.append(event)

        watcher = asyncio.create_task(watch())
        for n in range(3):
            await _until(lambda: len(fake_turns) > n)
            assert len(fake_turns) == n + 1 and not fake_turns[n].steered
            fake_turns[n].gate.set()
        await asyncio.wait_for(watcher, 10)
        return seen

    seen = asyncio.run(play())
    assert [t.prompt for t in fake_turns] == ["first", "second", "third"]
    # One stream carried all three turns, each once, and what waited as it shrank.
    stored = [ev for ev in seen if ev["type"] != "queue"]
    assert [ev["seq"] for ev in stored] == list(range(1, 10))
    lists = [[q["text"] for q in ev["items"]] for ev in seen if ev["type"] == "queue"]
    assert lists == [["second", "third"], ["third"], []]


def test_a_stop_holds_the_queue_until_the_next_message(admin, fake_turns):
    cid = _conversation(admin)

    async def play():
        await _start(cid, admin, "first")
        _queue(cid, admin, "later")
        seen = []

        async def watch() -> None:
            async for event in runtime.follow(cid, 0, queue=True):
                seen.append(event)

        watcher = asyncio.create_task(watch())
        await asyncio.sleep(0.05)
        assert await runtime.stop_turn(cid)
        await asyncio.wait_for(watcher, 10)
        await _until(lambda: cid not in runtime.RUNS)
        assert len(fake_turns) == 1 and _waiting(cid) == [("later", True)]
        assert seen[-1]["type"] == "queue" and seen[-1]["items"][0]["held"]

        await _start(cid, admin, "next")
        assert _waiting(cid) == [("later", False)]
        fake_turns[1].gate.set()
        await _until(lambda: len(fake_turns) == 3)
        fake_turns[2].gate.set()
        await _until(lambda: cid not in runtime.RUNS)

    asyncio.run(play())
    assert _asked(cid) == ["first", "next", "later"] and _waiting(cid) == []


def test_send_now_steers_a_running_turn_and_starts_one_when_idle(admin, fake_turns):
    cid = _conversation(admin)

    async def play():
        await _start(cid, admin, "first")
        _queue(cid, admin, "one")
        _queue(cid, admin, "two")
        first = db.queued_messages(cid)[0]
        started = await runtime.send_queued(first, send_now=True)
        assert started.steered and fake_turns[0].steered == ["one"]
        # Sent once: the same message is gone for a second attempt.
        assert await runtime.send_queued(first, send_now=True) is None

        await runtime.stop_turn(cid)
        await _until(lambda: cid not in runtime.RUNS)
        assert _waiting(cid) == [("two", True)]
        started = await runtime.send_queued(db.queued_messages(cid)[0], send_now=True)
        assert not started.steered and fake_turns[1].prompt == "two" and _waiting(cid) == []
        fake_turns[1].gate.set()
        await _until(lambda: cid not in runtime.RUNS)

    asyncio.run(play())


def test_send_now_answers_a_waiting_question(admin, admin_client):
    cid = _conversation(admin)
    _busy(cid)
    question = db.create_pending_question(cid, "Which bed?", None, False)
    _queue(cid, admin, "the north one")
    (item,) = runtime.queue_view(cid)
    sent = admin_client.post(f"/api/conversations/{cid}/queue/{item['id']}/send")
    assert sent.json() == {"items": [], "steered": True}
    assert db.get_pending_question(question["id"])["answer"] == "the north one"


def test_the_queue_survives_a_restart(admin, fake_turns):
    cid = _conversation(admin)
    for text in ("kept", "also kept"):
        db.add_queued(
            cid, user_id=admin.id, source="web", chat_key=f"web:{admin.id}", own_chat=True, prompt=text,
            user_event=_event(text),
        )

    async def play():
        # A conversation that goes on with a continuation first keeps its queue for after it.
        runtime.resume_queues(cid)
        await asyncio.sleep(0.05)
        assert not fake_turns and len(_waiting(cid)) == 2
        runtime.resume_queues(None)
        for n in range(2):
            await _until(lambda: len(fake_turns) > n)
            fake_turns[n].gate.set()
        await _until(lambda: cid not in runtime.RUNS)

    asyncio.run(play())
    assert _asked(cid) == ["kept", "also kept"] and _waiting(cid) == []


def _tg_message(user, message_id: int, text: str) -> types.SimpleNamespace:
    uid = int(user.telegram_id)
    return types.SimpleNamespace(
        message_id=message_id, text=text, caption=None, photo=None, voice=None, audio=None, document=None, quote=None,
        video=None, video_note=None,
        reply_to_message=None, from_user=types.SimpleNamespace(id=uid), chat=types.SimpleNamespace(id=uid, type="private"),
        is_topic_message=False, message_thread_id=None, media_group_id=None,
    )


def test_telegram_queue_command(admin, monkeypatch):
    cfg = dataclasses.replace(
        load_config(), telegram=types.SimpleNamespace(bot_token="123456:TESTTOKEN", home_channel=111, topics=False)
    )
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    _, dp = tg_bot.build_telegram_bot(cfg)
    handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
    unqueue = next(h.callback for h in dp.callback_query.handlers if h.callback.__name__ == "handle_unqueue_callback")
    replies: list[tuple] = []
    steered: list[str] = []
    edits: list[str] = []

    async def fake_reply(bot, msg, text, reply_markup=None):
        replies.append((text, reply_markup))

    async def fake_send_api(bot, method):
        assert isinstance(method, EditMessageText)
        edits.append(method.text)

    async def fake_start_or_steer(cur_cfg, conversation_id, *, prompt, **_):
        steered.append(prompt)
        return runtime.Started(conversation_id, 0, True, {}, "m", "high")

    monkeypatch.setattr(tg_bot, "reply_plain", fake_reply)
    monkeypatch.setattr(tg_bot, "send_api", fake_send_api)
    monkeypatch.setattr(tg_bot, "start_or_steer", fake_start_or_steer)
    monkeypatch.setitem(tg_bot._collecting, "tg-queue", 1)
    chat_key = admin.telegram_id
    cid = "tg-queue"
    db.create_conversation(cid, "telegram", admin.id, "queue", "m")
    db.set_chat_state(chat_key, active_conversation_id=cid)
    _busy(cid)

    async def play():
        await handlers["handle_command"](_tg_message(admin, 900, "/queue then water the plants"))
        assert steered == [] and replies[-1][0].startswith("queued.")
        # Without the command a message steers, as ever.
        await handlers["handle_message"](_tg_message(admin, 901, "and hurry"))
        assert steered == ["and hurry"] and _waiting(cid) == [("then water the plants", False)]

        await dp.edited_message.handlers[0].callback(_tg_message(admin, 900, "/queue something else"))
        assert replies[-1][0].startswith("cannot edit a queued message")

        await handlers["handle_command"](_tg_message(admin, 902, "/queue"))
        listing, markup = replies[-1]
        assert listing == "queued:\n1. then water the plants"
        (button,) = markup.inline_keyboard[0]
        shown = Message(
            message_id=903, date=0, chat=Chat(id=int(admin.telegram_id), type="private"), text=listing,
            reply_markup=markup,
        )
        press = types.SimpleNamespace(
            data=button.callback_data, message=shown, from_user=types.SimpleNamespace(id=int(admin.telegram_id)),
            answer=lambda *a, **k: asyncio.sleep(0),
        )
        await unqueue(press)
        assert edits == ["nothing queued."] and _waiting(cid) == []

        # With no turn running there is nothing to wait for.
        del runtime.RUNS[cid]
        db.touch_conversation(cid, "m")
        await handlers["handle_message"](_tg_message(admin, 904, "/queue right away"))
        assert steered == ["and hurry", "right away"] and _waiting(cid) == []

    asyncio.run(play())


def test_a_message_queued_in_telegram_is_answered_there(admin, fake_turns, monkeypatch):
    cfg = dataclasses.replace(
        load_config(), telegram=types.SimpleNamespace(bot_token="123456:TESTTOKEN", home_channel=111, topics=False)
    )
    delivered: list[tuple] = []

    async def fake_deliver(bot, cur_cfg, chat_id, topic_id, started, *, reply_to, **_):
        delivered.append((chat_id, topic_id, started.conversation_id, reply_to))

    monkeypatch.setattr(tg_bot, "deliver_turn_to_chat", fake_deliver)
    tg_bot.build_telegram_bot(cfg)
    cid = _conversation(admin, "telegram")
    db.add_queued(
        cid, user_id=admin.id, source="telegram", chat_key=f"{admin.telegram_id}:7", own_chat=True, prompt="from the chat",
        user_event=_event("from the chat") | {"tg_message_id": 950},
    )

    async def play():
        runtime.resume_queues(None)
        await _until(lambda: delivered)
        fake_turns[0].gate.set()
        await _until(lambda: cid not in runtime.RUNS)

    asyncio.run(play())
    assert delivered == [(int(admin.telegram_id), 7, cid, 950)] and fake_turns[0].channel == "telegram"
