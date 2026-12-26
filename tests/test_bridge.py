"""Actions on a person's own computer: who may ask, who may answer, and that this side only relays."""
import asyncio
import dataclasses
import json
import types
import uuid

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.channels.web import bridge as routes
from pris.core import bridge, db, users
from pris.core.config import SECRET_MASK, load_config, update_config_sections
from pris.tools import bridge as tool
from test_agent import options_for

TOKENS = {"laptop": "a" * 32, "other": "b" * 32}
CARD = {"challenge": "Y2hhbGxlbmdl", "expires_at": 4102444800.0, "passkeys": ["key"], "title": "Check an order",
        "rows": [{"label": "Website", "value": "Shop"}]}


@pytest.fixture(autouse=True)
def bridge_on(monkeypatch):
    update_config_sections({"bridge": {"enabled": True, "helpers": {n: {"token": t} for n, t in TOKENS.items()}}})
    monkeypatch.setattr(routes, "POLL_SECONDS", 0.0)
    yield
    bridge.cancel_all()
    for table in ("bridge_messages", "bridge_helpers"):
        db._conn.execute(f"DELETE FROM {table}")
    bridge._sessions.clear()
    update_config_sections({"bridge": {"enabled": False}})


class Helper:
    def __init__(self, client, name="laptop"):
        self.client, self.headers, self.session = client, {"Authorization": f"Bearer {TOKENS[name]}"}, ""

    def advertise(self, owner, requesters, name="shop.order"):
        action = {"name": name, "title": "Check an order", "description": "d", "parameters": {"type": "object"},
                  "owner_user_id": owner.id, "requesters": [u.id for u in requesters]}
        r = self.client.post("/api/bridge/helper/actions", headers=self.headers, json={"protocol": 1, "actions": [action]})
        if r.status_code == 200:
            self.session = r.json()["session"]
        return r

    def next(self):
        return self.client.get("/api/bridge/helper/next", headers=self.headers, params={"session": self.session})

    def report(self, request_id, status, **fields):
        return self.client.post(f"/api/bridge/helper/requests/{request_id}", headers=self.headers,
                                json={"session": self.session, "status": status, **fields}).status_code


@pytest.fixture
def helper(unlinked_client):
    return Helper(unlinked_client)


def _conversation(user) -> str:
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "web", user.id, "bridge", "m")
    return conversation_id


def _ask(user, conversation_id=None) -> str:
    return bridge.create(load_config(), conversation_id=conversation_id or _conversation(user), user_id=user.id,
                         action="shop.order", parameters={"order": "1"}, reason="to know")


def _events(request_id) -> list[dict]:
    return [e for e in db.conversation_events(db.get_bridge_request(request_id)["conversation_id"], 0) if e["type"].startswith("bridge")]


def test_a_request_goes_to_the_helper_and_its_result_comes_back(helper, admin, admin_client):
    helper.advertise(admin, [admin])
    rid = _ask(admin)
    message = helper.next().json()
    assert message == {"type": "request", "id": rid, "action": "shop.order", "parameters": {"order": "1"}, "reason": "to know",
                       "requester_user_id": admin.id}
    assert helper.report(rid, "pending", card=CARD) == 204
    [waiting] = admin_client.get("/api/bridge/requests").json()
    assert waiting["id"] == rid and waiting["rows"] == CARD["rows"] and waiting["requester"] == "Ana"
    assert admin_client.post(f"/api/bridge/requests/{rid}/approve", json={"id": "key"}).status_code == 202
    assert helper.next().json() == {"type": "approve", "credential": {"id": "key"}, "id": rid}
    # The answer alone runs nothing: the helper has the last word.
    assert db.get_bridge_request(rid)["status"] == "pending"
    assert helper.report(rid, "refused", summary="not valid") == 204
    assert helper.report(rid, "running", via="web") == 204
    assert helper.report(rid, "completed", summary="Delivered", data={"status": "Delivered"}) == 204
    assert [(e["type"], e.get("status")) for e in _events(rid)] == [
        ("bridge_request", None), ("bridge_update", "pending"), ("bridge_update", "running"), ("bridge_update", "completed")]
    assert db.get_bridge_request(rid)["data"] == {"status": "Delivered"}
    assert helper.next().status_code == 204 and admin_client.get("/api/bridge/requests").json() == []


def test_the_owner_answers_and_the_requester_does_not(helper, admin, member, admin_client, member_client):
    helper.advertise(member, [admin])
    rid = _ask(admin)
    helper.report(rid, "pending", card=CARD)
    assert admin_client.get("/api/bridge/requests").json() == []
    assert [r["id"] for r in member_client.get("/api/bridge/requests").json()] == [rid]
    for verdict in ("approve", "deny"):
        assert admin_client.post(f"/api/bridge/requests/{rid}/{verdict}", json={}).status_code == 404
    assert member_client.post(f"/api/bridge/requests/{rid}/deny").status_code == 202
    helper.next()
    assert helper.next().json() == {"type": "deny", "id": rid}


def test_only_people_the_helper_accepts_may_ask(helper, admin, member):
    helper.advertise(admin, [admin])
    with pytest.raises(bridge.Unavailable, match="no such action"):
        _ask(member)


def test_helper_routes_need_the_helpers_token_and_session(helper, admin, admin_client, unlinked_client):
    assert admin_client.get("/api/bridge/helper/next", params={"session": ""}).status_code == 401
    assert unlinked_client.get("/api/bridge/requests").status_code == 403
    assert helper.next().status_code == 409
    helper.advertise(admin, [admin])
    rid = _ask(admin)
    other = Helper(unlinked_client, "other")
    other.advertise(admin, [admin], name="other.action")
    assert other.next().status_code == 204 and other.report(rid, "pending", card=CARD) == 404
    # An action belongs to one helper.
    assert other.advertise(admin, [admin]).status_code == 400
    update_config_sections({"bridge": {"enabled": False}})
    assert helper.next().status_code == 401


def test_a_helper_that_starts_again_ends_what_was_open(helper, admin):
    helper.advertise(admin, [admin])
    rid, old = _ask(admin), helper.session
    helper.advertise(admin, [admin])
    assert db.get_bridge_request(rid)["status"] == "cancelled" and helper.next().status_code == 204
    helper.session = old
    assert helper.next().status_code == 409 and helper.report(rid, "running", via="web") == 409


def test_a_closed_request_takes_no_more_reports(helper, admin):
    helper.advertise(admin, [admin])
    rid = _ask(admin)
    assert helper.report(rid, "running", via="web") == 409
    helper.report(rid, "pending", card=CARD)
    bridge.cancel(rid, "x")
    assert helper.report(rid, "running", via="web") == 409
    assert helper.report(rid, "completed", summary="late") == 409
    helper.next()
    assert helper.next().json() == {"type": "cancel", "id": rid}


def test_stopping_the_turn_or_pris_cancels(helper, admin):
    helper.advertise(admin, [admin])
    conversation_id = _conversation(admin)
    first, second = _ask(admin, conversation_id), _ask(admin)
    bridge.cancel_for_conversation(conversation_id)
    assert [db.get_bridge_request(r)["status"] for r in (first, second)] == ["cancelled", "waiting"]
    bridge.cancel_all()
    assert db.get_bridge_request(second)["status"] == "cancelled"


def _run(admin, during, monkeypatch, running=True):
    """Calls bridge_run and lets during(request id) play the helper."""
    conversation_id = _conversation(admin)
    mcp = MCPServer("test")
    tool.register(mcp, load_config(), conversation_id=conversation_id, user_id=admin.id)
    if running:
        db.mark_turn_running(conversation_id)

    async def play():
        call = asyncio.create_task(mcp.call_tool("bridge_run", {"action": "shop.order", "parameters": {}, "reason": "r"}))
        while not call.done() and not db.list_bridge_requests(("waiting",)):
            await asyncio.sleep(0.01)
        if not call.done():
            during(db.list_bridge_requests(("waiting",))[0]["id"])
        return str(await call)

    try:
        return asyncio.run(play())
    finally:
        db.mark_turn_done(conversation_id)


def test_the_tool_returns_the_result(helper, admin, monkeypatch):
    helper.advertise(admin, [admin])

    def during(rid):
        helper.report(rid, "pending", card=CARD)
        helper.report(rid, "running", via="web")
        helper.report(rid, "completed", summary="Delivered", data={})

    assert "Delivered" in _run(admin, during, monkeypatch)


def test_the_tool_says_why_nothing_came_back(helper, admin, monkeypatch):
    helper.advertise(admin, [admin])

    def deny(rid):
        helper.report(rid, "pending", card=CARD)
        helper.report(rid, "denied", via="web")

    with pytest.raises(ToolError, match="denied"):
        _run(admin, deny, monkeypatch)
    with pytest.raises(ToolError, match="no such order"):
        _run(admin, lambda rid: helper.report(rid, "failed", summary="no such order"), monkeypatch)
    with pytest.raises(ToolError, match="turn ended"):
        _run(admin, lambda rid: None, monkeypatch, running=False)
    # A computer that goes away, then one that was away before the request.
    with pytest.raises(ToolError, match="went offline"):
        _run(admin, lambda rid: monkeypatch.setattr(bridge, "ONLINE_SECONDS", 0), monkeypatch)
    with pytest.raises(ToolError, match="offline"):
        _run(admin, lambda rid: None, monkeypatch)
    assert db.list_bridge_requests(bridge.OPEN) == []


def _tools(user, channel, own_chat, monkeypatch) -> set[str]:
    from pris.tools.server import build_server

    env = {"PRIS_USER_ID": user.id, "PRIS_USER_NAME": user.name, "PRIS_CONVERSATION_ID": _conversation(user), "PRIS_CHANNEL": channel,
           "PRIS_IS_ADMIN": str(int(user.is_admin)), "PRIS_OWN_CHAT": str(int(own_chat))}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return {t.name for t in asyncio.run(build_server().list_tools()) if t.name.startswith("bridge_")}


def test_the_tools_are_for_accepted_people_in_their_own_chat(helper, admin, member, monkeypatch):
    helper.advertise(admin, [admin])
    both = {"bridge_actions", "bridge_run"}
    assert _tools(admin, "web", True, monkeypatch) == both and _tools(admin, "telegram", True, monkeypatch) == both
    assert _tools(admin, "telegram", False, monkeypatch) == set()
    assert _tools(admin, "cron", True, monkeypatch) == set() and _tools(admin, "voice", True, monkeypatch) == set()
    assert _tools(member, "web", True, monkeypatch) == set()


def test_the_tool_server_is_told_whose_chat_it_is(admin):
    options, _ = options_for(users.actor_for_user(admin), "telegram")
    assert "PRIS_OWN_CHAT=0" in options.mcp_servers["pris"]["args"]


def test_the_admin_sees_and_cancels_requests_but_no_token(helper, admin, admin_client, member_client):
    helper.advertise(admin, [admin])
    rid = _ask(admin)
    assert member_client.get("/api/admin/bridge").status_code == 403
    state = admin_client.get("/api/admin/bridge").json()
    assert [(h["name"], h["online"]) for h in state["helpers"]] == [("laptop", True), ("other", False)]
    assert state["requests"][0]["id"] == rid and state["requests"][0]["open"]
    assert admin_client.post(f"/api/admin/bridge/requests/{rid}/cancel").status_code == 200
    assert admin_client.post(f"/api/admin/bridge/requests/{rid}/cancel").status_code == 409
    view = admin_client.get("/api/admin/config").json()
    assert view["bridge"]["helpers"]["laptop"] == {"token": SECRET_MASK} and TOKENS["laptop"] not in json.dumps(view)


def test_saving_the_mask_keeps_a_token(admin_client):
    r = admin_client.put("/api/admin/config", json={"bridge": {"enabled": True, "helpers": {"laptop": {"token": SECRET_MASK}}}})
    assert r.status_code == 200 and load_config().bridge == {"laptop": TOKENS["laptop"]}
    for helpers in ({}, {"new": {"token": SECRET_MASK}}, {"x": {"token": "short"}}, {"a b": {"token": "c" * 32}},
                    {"a": {"token": "c" * 32}, "b": {"token": "c" * 32}}):
        assert admin_client.put("/api/admin/config", json={"bridge": {"enabled": True, "helpers": helpers}}).status_code == 400
    assert TOKENS["laptop"] in load_config().secret_values()


def _tell(rid, monkeypatch, status=200) -> list[tuple[str, dict]]:
    """Runs tell_owner against a stand-in for Telegram and returns what it sent."""
    sent = []

    def answer(request):
        sent.append((str(request.url), json.loads(request.content)))
        return httpx.Response(status, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(answer), **kw))
    cfg = dataclasses.replace(load_config(), telegram=types.SimpleNamespace(bot_token="123:bot"),
                              web=dataclasses.replace(load_config().web, url="https://pris.example/"))
    monkeypatch.setattr(bridge, "load_config", lambda: cfg)
    asyncio.run(bridge.tell_owner(rid))
    return sent


def test_the_owner_gets_a_link_and_no_button_that_approves(helper, admin, member, monkeypatch):
    helper.advertise(member, [admin])
    rid = _ask(admin)
    helper.report(rid, "pending", card=CARD)
    [(_, message)] = _tell(rid, monkeypatch)
    assert message["chat_id"] == member.telegram_id and "Website: Shop" in message["text"] and "Reason: to know" in message["text"]
    assert message["reply_markup"]["inline_keyboard"] == [[{"text": "Review", "url": "https://pris.example/#approve"}]]


def test_the_link_goes_to_the_topic_that_asked_and_not_to_an_open_page(helper, admin, monkeypatch):
    helper.advertise(admin, [admin])
    rid = _ask(admin)
    helper.report(rid, "pending", card=CARD)
    monkeypatch.setattr(db, "chat_key_for_conversation", lambda _: "111:42")
    [(_, message)] = _tell(rid, monkeypatch)
    assert (message["chat_id"], message["message_thread_id"]) == ("111", 42)
    monkeypatch.setattr(bridge.push, "on_screen", lambda _: True)
    assert _tell(rid, monkeypatch) == []


def test_a_refused_telegram_message_is_logged_without_the_token(helper, admin, monkeypatch, caplog):
    helper.advertise(admin, [admin])
    rid = _ask(admin)
    helper.report(rid, "pending", card=CARD)
    _tell(rid, monkeypatch, status=403)
    assert "Could not tell Ana" in caplog.text and "123:bot" not in "".join(r.getMessage() for r in caplog.records if r.name == "pris.bridge")
