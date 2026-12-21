import asyncio
import json
import subprocess
import sys
import time
import types
import uuid

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.channels import cron
from pris.core import db, decision, runtime, users
from pris.core.config import CONFIG_PATH, load_config, save_config
from pris.tools import classify, topics
from test_agent import options_for, pris_env


@pytest.fixture(autouse=True)
def pristine_config():
    before = CONFIG_PATH.read_text(encoding="utf-8")
    yield
    CONFIG_PATH.write_text(before, encoding="utf-8")


def _serve(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def _topic(admin, chat_id: int, title: str, idle_days: float) -> tuple[int, str]:
    """A live topic of `chat_id` whose session's last message was `idle_days` ago. Returns (topic id, conversation id)."""
    topic_id = int(uuid.uuid4().int % 1_000_000_000)
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "telegram", admin.id, title, "m")
    db.append_event(cid, {"type": "user", "text": f"question about {title}", "images": [], "files": [], "at": time.time()})
    db.append_event(cid, {"type": "text", "agent": None, "text": f"answer about {title}"})
    last = time.time() - idle_days * 86400
    db._conn.execute("UPDATE conversations SET created_at = ?, last_activity_at = ? WHERE id = ?", (last, last, cid))
    db.upsert_telegram_topic(chat_id, topic_id, name=title)
    db.set_chat_state(f"{chat_id}:{topic_id}", active_conversation_id=cid)
    return topic_id, cid


def _set_threshold(value: float | None) -> None:
    raw = load_config().raw
    raw["channels"]["reflect"]["close_topic_probability"] = value
    save_config(raw)


def test_close_topic_probability_roundtrip_and_validation(admin_client):
    channels = admin_client.get("/api/admin/roles").json()["channels"]
    assert channels["reflect"]["close_topic_probability"] == 0.8

    def put(reflect: dict, **others: dict):
        return admin_client.put("/api/admin/channels", json={"channels": channels | {"reflect": reflect} | others})

    assert put(channels["reflect"] | {"close_topic_probability": 0.7}).status_code == 200
    assert load_config().channels["reflect"].close_topic_probability == 0.7
    assert put(channels["reflect"] | {"close_topic_probability": None}).status_code == 200
    assert load_config().channels["reflect"].close_topic_probability is None
    assert put(channels["reflect"] | {"close_topic_probability": 1.5}).status_code == 400
    # A reflect-only option on another channel is refused.
    telegram = channels["telegram"] | {"close_topic_probability": 0.5}
    assert put(channels["reflect"], telegram=telegram).status_code == 400


def test_without_the_close_use_every_live_dm_topic_is_offered(admin, tmp_path, monkeypatch):
    _set_threshold(None)

    async def no_model(*args):
        raise AssertionError("the decision model is off for this use")

    monkeypatch.setattr(decision, "choose", no_model)
    _, offered = _topic(admin, 111, "Offered topic", 3)
    _, group = _topic(admin, -100111, "Group forum topic", 3)
    deleted_tid, deleted = _topic(admin, 111, "Deleted topic", 3)
    db.mark_telegram_topic_deleted(111, deleted_tid)
    _, running = _topic(admin, 111, "Running topic", 3)
    runtime.RUNS[running] = types.SimpleNamespace(turn=types.SimpleNamespace(finished=False, failed=None))

    block = asyncio.run(cron.topics_to_review(load_config(), tmp_path))
    listed = (tmp_path / "topics.md").read_text(encoding="utf-8")
    assert "mcp__pris__close_topic" in block and "decision model" not in block
    assert offered in listed and "answer about Offered topic" in listed and "CLOSE" not in listed
    assert group not in listed and deleted not in listed and running not in listed


def test_the_close_use_offers_only_topics_at_the_threshold(admin, tmp_path, monkeypatch):
    _set_threshold(0.8)
    states = []

    async def fake_choose(state, criteria):
        states.append(state)
        assert set(criteria) == {"CLOSE", "KEEP"}
        close = 0.9 if "Finished trip" in state else 0.3
        return {"CLOSE": close, "KEEP": 1 - close}

    monkeypatch.setattr(decision, "choose", fake_choose)
    _, done = _topic(admin, 111, "Finished trip", 10)
    _, open_ = _topic(admin, 111, "Ongoing project", 1)

    block = asyncio.run(cron.topics_to_review(load_config(), tmp_path))
    listed = (tmp_path / "topics.md").read_text(encoding="utf-8")
    assert done in listed and "CLOSE 0.90" in listed and open_ not in listed
    assert "0.80 or above" in block
    finished_state = next(s for s in states if "Finished trip" in s)
    assert "10 days ago" in finished_state and "answer about Finished trip" in finished_state


def test_no_topics_to_offer_adds_nothing(admin, tmp_path, monkeypatch):
    _set_threshold(0.8)

    async def keep_all(state, criteria):
        return {"CLOSE": 0.1, "KEEP": 0.9}

    monkeypatch.setattr(decision, "choose", keep_all)
    _topic(admin, 111, "Kept topic", 2)
    assert asyncio.run(cron.topics_to_review(load_config(), tmp_path)) == ""
    assert not (tmp_path / "topics.md").exists()


def _call(mcp: MCPServer, name: str, arguments: dict):
    return asyncio.run(mcp.call_tool(name, arguments))


def test_close_topic_deletes_it_on_telegram_and_clears_the_session(admin, monkeypatch):
    topic_id, cid = _topic(admin, 111, "To close", 5)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": True})

    _serve(monkeypatch, handler)
    mcp = MCPServer("test")
    topics.register(mcp, load_config())
    result = _call(mcp, "close_topic", {"conversation_id": cid})
    assert json.loads(result.content[0].text) == {"closed": "To close", "already_gone": False}
    assert str(seen[0].url).endswith("/deleteForumTopic")
    assert json.loads(seen[0].content) == {"chat_id": 111, "message_thread_id": topic_id}
    assert db.get_telegram_topic(111, topic_id)["deleted_at"] is not None
    assert db.get_chat_state(f"111:{topic_id}")["active_conversation_id"] is None
    assert db.get_conversation(cid) is not None
    with pytest.raises(ToolError, match="not an open Telegram topic"):
        _call(mcp, "close_topic", {"conversation_id": cid})


def test_close_topic_marks_a_topic_deleted_by_hand_and_refuses_a_running_one(admin, monkeypatch):
    gone_tid, gone = _topic(admin, 111, "Gone by hand", 5)
    _, running = _topic(admin, 111, "Busy", 5)
    db.mark_turn_running(running)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "description": "Bad Request: TOPIC_ID_INVALID"})

    _serve(monkeypatch, handler)
    mcp = MCPServer("test")
    topics.register(mcp, load_config())
    assert json.loads(_call(mcp, "close_topic", {"conversation_id": gone}).content[0].text)["already_gone"]
    assert db.get_telegram_topic(111, gone_tid)["deleted_at"] is not None
    with pytest.raises(ToolError, match="running turn"):
        _call(mcp, "close_topic", {"conversation_id": running})
    db.mark_turn_done(running)


def test_close_topic_reports_other_telegram_errors(admin, monkeypatch):
    topic_id, cid = _topic(admin, 111, "Refused", 5)
    _serve(monkeypatch, lambda request: httpx.Response(403, json={"ok": False, "description": "Forbidden"}))
    mcp = MCPServer("test")
    topics.register(mcp, load_config())
    with pytest.raises(ToolError, match="HTTP 403"):
        _call(mcp, "close_topic", {"conversation_id": cid})
    assert db.get_telegram_topic(111, topic_id)["deleted_at"] is None


def test_classify_scrubs_secrets_and_returns_the_probabilities(monkeypatch):
    cfg = load_config()
    secret = cfg.decision.access_token
    seen = []

    async def fake_choose(state, criteria):
        seen.append((state, criteria))
        return {"A": 0.25, "B": 0.75}

    monkeypatch.setattr(decision, "choose", fake_choose)
    mcp = MCPServer("test")
    classify.register(mcp, cfg)
    result = _call(mcp, "classify", {"state": f"token {secret}", "options": {"A": "first", "B": f"has {secret}"}})
    assert json.loads(result.content[0].text) == {"A": 0.25, "B": 0.75}
    assert secret not in json.dumps(seen)
    with pytest.raises(ToolError, match="two or more"):
        _call(mcp, "classify", {"state": "x", "options": {"A": "only"}})


@pytest.mark.parametrize("is_admin,has_close", [(True, True), (False, False)])
def test_tool_server_offers_classify_to_everyone_and_close_topic_to_admins(admin, member, is_admin, has_close):
    options, _ = options_for(users.actor_for_user(admin if is_admin else member), "telegram")
    code = "import asyncio; from pris.tools.server import build_server; print(sorted(t.name for t in asyncio.run(build_server().list_tools())))"
    result = subprocess.run([sys.executable, "-c", code], env=pris_env(options), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-800:]
    assert "classify" in result.stdout
    assert ("close_topic" in result.stdout) == has_close


def test_a_waiting_process_finds_the_refreshed_token_under_the_file_lock(monkeypatch):
    """Another process holding the refresh lock refreshes first: this one then reads its pair and sends nothing."""
    from datetime import datetime, timedelta, timezone

    raw = load_config().raw
    raw["decision"]["refresh"]["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    save_config(raw)
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    holder = subprocess.Popen(
        [sys.executable, "-c", (
            "import fcntl, json, sys, time\n"
            f"lock = open({str(decision.REFRESH_LOCK_PATH)!r}, 'a'); fcntl.flock(lock, fcntl.LOCK_EX)\n"
            "print('locked', flush=True); time.sleep(0.5)\n"
            f"p = {str(CONFIG_PATH)!r}; raw = json.load(open(p))\n"
            "raw['decision']['access_token'] = 'access-other'; raw['decision']['refresh']['refresh_token'] = 'refresh-other'\n"
            f"raw['decision']['refresh']['expires_at'] = {later!r}\n"
            "with open(p, 'w') as f: json.dump(raw, f)\n"
        )],
        stdout=subprocess.PIPE, text=True,
    )
    assert holder.stdout.readline().strip() == "locked"
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"answers": {"choice": {"probabilities": {"A": 1.0}}}})

    _serve(monkeypatch, handler)
    asyncio.run(decision.choose("state", {"A": "only"}))
    assert holder.wait(timeout=10) == 0
    dec = load_config().decision
    assert sent == [dec.url] and dec.access_token == "access-other"


def test_a_stopped_turn_shows_in_the_topic_view(admin, tmp_path, monkeypatch):
    _set_threshold(None)
    _, cid = _topic(admin, 111, "Stopped request", 3)
    db.append_event(cid, {"type": "user", "text": "do it by the 30th", "images": [], "files": [], "at": time.time()})
    db.append_event(cid, {"type": "prompt", "text": "[Request interrupted by user]"})
    db.append_event(cid, {"type": "result", "interrupted": True, "is_error": True, "subtype": "error_during_execution",
                          "errors": [], "result": None})
    asyncio.run(cron.topics_to_review(load_config(), tmp_path))
    listed = (tmp_path / "topics.md").read_text(encoding="utf-8")
    section = listed.split("Stopped request", 1)[1]
    assert section.index("user: do it by the 30th") < section.index("harness: turn stopped before it finished")
    # Other uses of the conversation's history are unchanged.
    assert ("harness", "turn stopped before it finished") not in db.recent_messages(cid, 10)
