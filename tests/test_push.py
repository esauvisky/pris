"""Web push: the device routes, what reaches a push service (stubbed at requests.post, so the real encryption and
signing run) and which turns notify."""
import asyncio
import base64
import json
import logging
import os
import stat
import threading
import time
import types
import uuid

import http_ece
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from pris.core import db, push, runtime, users
from pris.core.config import CONFIG_PATH, load_config


@pytest.fixture(autouse=True)
def no_devices():
    yield
    for session_id in db.push_session_ids():
        db.delete_session_push_subscription(session_id)
    push._views.clear()


@pytest.fixture
def switched_off():
    before = CONFIG_PATH.read_text(encoding="utf-8")
    raw = json.loads(before)
    raw["web"]["notifications"] = False
    CONFIG_PATH.write_text(json.dumps(raw), encoding="utf-8")
    yield
    CONFIG_PATH.write_text(before, encoding="utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Browser:
    """A browser's push subscription: it can read what the push service was given for it."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.endpoint = f"https://push.test/send/{uuid.uuid4().hex}"

    def json(self) -> dict:
        point = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return {"endpoint": self.endpoint, "expirationTime": None, "keys": {"p256dh": _b64(point), "auth": _b64(self.auth)}}

    def read(self, data: bytes) -> dict:
        return json.loads(http_ece.decrypt(data, private_key=self.key, auth_secret=self.auth, version="aes128gcm"))


def _subscribe(client) -> Browser:
    browser = Browser()
    saved = client.put("/api/push/subscription", json=browser.json(), headers={"Origin": "https://pris.test"})
    assert saved.status_code == 204, saved.text
    return browser


@pytest.fixture
def service(monkeypatch):
    """The push service: posts is what it received, status maps an endpoint to what it answers (201 otherwise)."""
    stub = types.SimpleNamespace(posts=[], status={})

    def post(url, data=None, headers=None, timeout=None, **kwargs):
        stub.posts.append(types.SimpleNamespace(url=url, data=data, headers=headers, timeout=timeout))
        response = requests.Response()
        response.status_code = stub.status.get(url, 201)
        response._content = b""
        return response

    monkeypatch.setattr(requests, "post", post)
    return stub


def _conversation(user, source: str = "web", title: str = "Garden") -> str:
    cid = str(uuid.uuid4())
    db.create_conversation(cid, source, user.id, title, "m")
    return cid


def _notify(conversation_id: str, body: str = "Done: ok.") -> None:
    async def run():
        push.notify(conversation_id, body)
        await asyncio.wait(push._TASKS)

    asyncio.run(run())


def test_the_key_is_made_once_and_is_private():
    push.VAPID_PATH.unlink(missing_ok=True)
    key = push.public_key()
    assert stat.S_IMODE(push.VAPID_PATH.stat().st_mode) == 0o600
    stored = push.VAPID_PATH.read_bytes()
    assert push.public_key() == key and push.VAPID_PATH.read_bytes() == stored
    # An uncompressed P-256 point, what applicationServerKey takes.
    assert len(_unb64(key)) == 65 and _unb64(key)[0] == 4


def test_a_device_subscribes_and_only_for_its_own_session(admin_client, member_client):
    assert admin_client.get("/api/push").json() == {"key": push.public_key(), "endpoint": None}
    browser = _subscribe(admin_client)
    assert admin_client.get("/api/push").json()["endpoint"] == browser.endpoint
    assert member_client.get("/api/push").json()["endpoint"] is None
    # One subscription per session: a new one replaces the old.
    newer = _subscribe(admin_client)
    assert admin_client.get("/api/push").json()["endpoint"] == newer.endpoint
    assert len(db.push_session_ids()) == 1
    assert member_client.delete("/api/push/subscription").status_code == 204
    assert admin_client.get("/api/push").json()["endpoint"] == newer.endpoint
    assert admin_client.delete("/api/push/subscription").status_code == 204
    assert admin_client.get("/api/push").json()["endpoint"] is None and db.push_session_ids() == set()
    plain = Browser().json() | {"endpoint": "http://push.test/x"}
    assert admin_client.put("/api/push/subscription", json=plain, headers={"Origin": "https://pris.test"}).status_code == 422


def test_the_push_routes_need_a_linked_session(unlinked_client):
    from fastapi.testclient import TestClient

    from pris.channels.web.app import web_app
    for client, status in ((TestClient(web_app), 401), (unlinked_client, 403)):
        assert client.get("/api/push").status_code == status
        assert client.put("/api/push/subscription", json=Browser().json(), headers={"Origin": "https://pris.test"}).status_code == status
        assert client.delete("/api/push/subscription").status_code == status
        assert client.post("/api/conversations/x/view", json={"page": "1", "visible": True}).status_code == status


def test_a_page_only_reports_its_own_conversations(member_client, admin):
    cid = _conversation(admin)
    for conversation_id in (cid, "unknown"):
        refused = member_client.post(f"/api/conversations/{conversation_id}/view", json={"page": "1", "visible": True})
        assert refused.status_code == 404
    assert not push.on_screen(cid)


def test_the_subscription_goes_with_the_session_and_the_admin_sees_it(admin_client, member_client):
    _subscribe(member_client)
    sessions = admin_client.get("/api/admin/sessions").json()["sessions"]
    subscribed = [s for s in sessions if s["notifications"]]
    assert [s["user_name"] for s in subscribed] == ["Bia"]
    assert admin_client.delete(f"/api/admin/sessions/{subscribed[0]['id']}").status_code == 200
    assert db.push_session_ids() == set()


def test_the_owners_devices_get_the_title_the_line_and_the_address(admin_client, member_client, admin, service):
    browser = _subscribe(admin_client)
    _subscribe(member_client)
    cid = _conversation(admin, title="Garden watering")
    _notify(cid, "Done: Watered.")
    [sent] = service.posts
    assert sent.url == browser.endpoint and sent.timeout == push.SEND_TIMEOUT_SECONDS
    assert browser.read(sent.data) == {"title": "Garden watering", "body": "Done: Watered.", "url": f"/c/{cid}"}
    scheme, token = sent.headers["authorization"].split(" ", 1)
    parts = dict(part.strip().split("=", 1) for part in token.split(","))
    claims = json.loads(_unb64(parts["t"].split(".")[1]))
    assert scheme == "vapid" and parts["k"] == push.public_key()
    assert claims["aud"] == "https://push.test" and claims["sub"] == "https://pris.test"


@pytest.mark.parametrize("gone", [404, 410])
def test_an_expired_subscription_is_deleted(admin_client, admin, service, caplog, gone):
    browser = _subscribe(admin_client)
    service.status[browser.endpoint] = gone
    _notify(_conversation(admin))
    assert db.push_session_ids() == set()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_failed_send_is_logged_and_keeps_the_subscription(admin_client, admin, service, caplog, monkeypatch):
    browser = _subscribe(admin_client)
    service.status[browser.endpoint] = 500
    cid = _conversation(admin)
    _notify(cid)
    assert len(db.push_session_ids()) == 1 and "Notification to web session" in caplog.text
    caplog.clear()

    def unreachable(*args, **kwargs):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(requests, "post", unreachable)
    _notify(cid)
    assert len(db.push_session_ids()) == 1 and "no route" in caplog.text


def test_sending_does_not_hold_up_the_event_loop(admin_client, admin, monkeypatch):
    _subscribe(admin_client)
    cid = _conversation(admin)
    release = threading.Event()

    def slow(*args, **kwargs):
        assert release.wait(5)
        response = requests.Response()
        response.status_code = 201
        return response

    monkeypatch.setattr(requests, "post", slow)

    async def run():
        push.notify(cid, "Done")
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert not release.is_set() and push._TASKS
        release.set()
        await asyncio.wait(push._TASKS)

    asyncio.run(run())


def test_nothing_is_sent_for_a_conversation_on_screen(admin_client, admin, service, monkeypatch):
    _subscribe(admin_client)
    cid = _conversation(admin)
    now = [1000.0]
    monkeypatch.setattr(push, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    view = lambda page, visible: admin_client.post(f"/api/conversations/{cid}/view", json={"page": page, "visible": visible})
    assert view("a", True).status_code == 204 and view("b", True).status_code == 204
    _notify(cid)
    # One page left it; the other still shows it.
    view("a", False)
    _notify(cid)
    assert service.posts == []
    view("b", False)
    _notify(cid)
    assert len(service.posts) == 1
    # A page that stops saying it (a dead connection) stops counting.
    view("a", True)
    now[0] += push.VIEW_SECONDS + 1
    _notify(cid)
    assert len(service.posts) == 2


def test_nothing_is_sent_for_telegram_chats_resume_searches_or_while_off(admin_client, admin, service, request):
    _subscribe(admin_client)
    telegram = _conversation(admin, "telegram")
    db.ensure_chat_session("111", telegram)
    search = _conversation(admin)
    db.start_resume_search(search)
    for cid in (telegram, search):
        _notify(cid)
    assert service.posts == []
    # /resume in the web chat moves a Telegram session into it: it is told on the web from then on.
    db.move_chat_session(f"web:{admin.id}", telegram)
    _notify(telegram)
    assert len(service.posts) == 1

    request.getfixturevalue("switched_off")
    _notify(telegram)
    assert len(service.posts) == 1
    assert admin_client.get("/api/push").json()["key"] is None
    assert admin_client.put("/api/push/subscription", json=Browser().json(), headers={"Origin": "https://pris.test"}).status_code == 409


def test_the_switch_is_saved_from_the_admin_panel(admin_client):
    before = CONFIG_PATH.read_text(encoding="utf-8")
    try:
        section = admin_client.get("/api/admin/config").json()["web"]
        assert section["notifications"] is True
        assert admin_client.put("/api/admin/config", json={"web": section | {"notifications": False}}).status_code == 200
        assert load_config().web.notifications is False
        # A save that does not name it keeps it.
        del section["notifications"]
        assert admin_client.put("/api/admin/config", json={"web": section}).status_code == 200
        assert load_config().web.notifications is False
        assert admin_client.put("/api/admin/config", json={"web": section | {"notifications": "no"}}).status_code == 400
    finally:
        CONFIG_PATH.write_text(before, encoding="utf-8")


def test_a_line_drops_markdown_and_keeps_the_first_sentence():
    assert push.one_line("## Plan\n\nWater **early** in `north_bed`. Then rest.") == "Plan Water early in north_bed."
    assert push.one_line("See [the log](https://x.test/a.b)!\n```\ncode\n```") == "See the log!"
    assert len(push.one_line("word " * 100)) == push.LINE_CHARS


@pytest.mark.parametrize("text, line", [
    ("Run *all* the ~~old~~ tests now.", "Run all the old tests now."),
    ("__done__ and _really_ done.", "done and really done."),
    ("**Bold with *italics* inside** and ***both***", "Bold with italics inside and both"),
    ("**Run `make` now**", "Run make now"),
    ("Kept: north_bed_2, *.py and *.md, 2 * 3 * 4, __init__.py, ~/a and ~/b", None),
    ("Set `__name__` and `**kwargs**` in `a_b`", "Set __name__ and **kwargs** in a_b"),
])
def test_a_line_drops_paired_marks_and_keeps_names_and_code(text, line):
    assert push.one_line(text) == (text if line is None else line)


@pytest.mark.parametrize("text, line", [
    ("Read **README**.md first.", "Read README.md first."),
    ("Updated 3 **file**s in the repo.", "Updated 3 files in the repo."),
    ("これは**重要**です。", "これは重要です。"),
    ("**Atenção:**não regar.", "Atenção:não regar."),
    ("An unclosed ** goes", "An unclosed goes"),
])
def test_a_line_drops_bold_marks_wherever_they_stand(text, line):
    assert push.one_line(text) == line


@pytest.mark.parametrize("word", ["a *b ", "_a ", "[", "`", "\n"])
def test_a_line_of_a_long_answer_takes_no_time(word):
    started = time.monotonic()
    assert len(push.one_line("Done. " + word * 50_000)) <= push.LINE_CHARS
    assert time.monotonic() - started < 1


def test_a_notification_waits_four_weeks_for_a_device(admin_client, admin, service):
    _subscribe(admin_client)
    _notify(_conversation(admin))
    [sent] = service.posts
    assert sent.headers["ttl"] == str(28 * 24 * 60 * 60)


def _result(**over) -> dict:
    return {
        "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "All **done**. More.",
        "duration_ms": 1, "num_turns": 1, "usage": None, "total_cost_usd": None, "interrupted": False, "waiting": False,
    } | over


def _run_turn(monkeypatch, script, source: str = "web", **options) -> list[str]:
    """Runs a turn whose agent yields what `script(turn)` does, and returns the notification bodies it asked for."""
    sent = []
    cid = str(uuid.uuid4())
    monkeypatch.setattr(push, "notify", lambda conversation_id, body: sent.append(body) if conversation_id == cid else None)

    class FakeTurn:
        def __init__(self, **kwargs):
            vars(self).update(kwargs)
            self.finished = False
            self.failed = None
            self.pending = []
            self.interrupting = False
            self.started_at = time.time()

        async def events(self):
            async for event in script(self):
                yield event

    monkeypatch.setattr(runtime, "Turn", FakeTurn)

    async def run():
        await runtime.start_or_steer(
            load_config(), cid, source=source, actor=users.actor_for_user(users.user_by_name("Ana")), prompt="go",
            images=[], user_event={"type": "user", "text": "go", "images": [], "files": [], "at": time.time()},
            model=None, effort="high", **options,
        )
        await asyncio.wait({runtime.RUNS[cid].task})

    asyncio.run(run())
    return sent


def _answers(*results):
    async def script(turn):
        for result in results:
            turn.finished = not result["waiting"]
            yield result

    return script


def test_a_finished_or_failed_turn_notifies(monkeypatch):
    assert _run_turn(monkeypatch, _answers(_result())) == ["Done: All done."]
    assert _run_turn(monkeypatch, _answers(_result(result=None))) == ["Done"]
    failed = _result(subtype="error_during_execution", is_error=True, errors=["API Error: 529 overloaded"], result=None)
    assert _run_turn(monkeypatch, _answers(failed)) == ["Turn failed: API Error: 529 overloaded"]
    # An answer given while a background task runs is not the end.
    assert _run_turn(monkeypatch, _answers(_result(waiting=True), _result(result="Built."))) == ["Done: Built."]
    assert _run_turn(monkeypatch, _answers(_result(interrupted=True))) == []


def test_a_turn_that_crashes_notifies(monkeypatch):
    async def script(turn):
        raise RuntimeError("CLI stream ended without a result")
        yield

    assert _run_turn(monkeypatch, script) == ["Turn failed: RuntimeError: CLI stream ended without a result"]


@pytest.mark.parametrize("source, options", [
    ("cron", {}), ("reflect", {}), ("skill-eval", {}), ("telegram", {}), ("webhook", {"told_in_telegram": True}),
])
def test_an_unattended_or_telegram_turn_does_not_notify_its_end(monkeypatch, source, options):
    assert _run_turn(monkeypatch, _answers(_result()), source, **options) == []


def test_a_webhook_turn_nobody_else_hears_of_notifies(monkeypatch):
    assert _run_turn(monkeypatch, _answers(_result()), "webhook") == ["Done: All done."]


@pytest.mark.parametrize("source, after", [("web", ["Done: All done."]), ("cron", [])])
def test_a_question_notifies_once_per_call(monkeypatch, source, after):
    async def script(turn):
        for n in (1, 2):
            call = f"ask-{n}"
            yield {"type": "tool_use", "agent": None, "id": call, "name": "mcp__pris__ask_user", "input": {}}
            # The tool server stores the questions and waits for the answers.
            asked = [db.create_pending_question(turn.conversation_id, f"Call {n}, **which** one?", None, False) for _ in range(2)]
            await asyncio.sleep(0.2)
            for question in asked:
                db.answer_pending_question(question["id"], "that")
            yield {"type": "tool_result", "agent": None, "tool_use_id": call, "is_error": False, "content": "ok", "images": []}
        turn.finished = True
        yield _result()

    # The conversation id is chosen by _run_turn; the fake turn learns it from its folder.
    async def named(turn):
        turn.conversation_id = turn.conversation.name
        async for event in script(turn):
            yield event

    assert _run_turn(monkeypatch, named, source) == [
        "Question: Call 1, which one? (+1 more)", "Question: Call 2, which one? (+1 more)", *after,
    ]


@pytest.mark.parametrize("count, suffix", [(1, ""), (4, " (+3 more)")])
def test_a_question_says_how_many_more_wait(monkeypatch, count, suffix):
    async def script(turn):
        cid = turn.conversation.name
        yield {"type": "tool_use", "agent": None, "id": "ask", "name": "mcp__pris__ask_user", "input": {}}
        asked = db.create_pending_questions(cid, [(f"Question {n}?", None, False) for n in range(1, count + 1)])
        await asyncio.sleep(0.2)
        for question in asked:
            db.answer_pending_question(question["id"], "that")
        yield {"type": "tool_result", "agent": None, "tool_use_id": "ask", "is_error": False, "content": "ok", "images": []}
        turn.finished = True
        yield _result()

    assert _run_turn(monkeypatch, script) == [f"Question: Question 1?{suffix}", "Done: All done."]
