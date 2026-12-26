import asyncio
import json

import httpx
import pytest
from webauthn.helpers import base64url_to_bytes

from conftest import ORIGIN
from pris_bridge.approval import Approvals
from pris_bridge.bridge import Bridge, one_line
from pris_bridge.telegram import Bot


class World:
    """A bridge between a fake Pris and a fake Telegram."""

    def __init__(self, cfg):
        self.reports: list[dict] = []
        self.sent: list[dict] = []
        self.edits: list[str] = []
        self.gone: set[str] = set()  # statuses Pris answers with 409
        http = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        self.approvals = Approvals(ORIGIN, "pris.example")
        self.bridge = Bridge(cfg, http, Bot("bot-token", http), self.approvals)
        self.cfg = cfg

    def _answer(self, request):
        body = json.loads(request.content)
        if request.url.host == "api.telegram.org":
            method = request.url.path.rsplit("/", 1)[1]
            if method == "sendMessage":
                self.sent.append(body)
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
            assert method == "editMessageText"
            self.edits.append(body["text"])
            return httpx.Response(200, json={"ok": True, "result": True})
        assert request.headers["authorization"] == "Bearer helper-token"
        if body["status"] in self.gone:
            return httpx.Response(409)
        self.reports.append(body)
        return httpx.Response(204)

    async def until(self, status):
        async with asyncio.timeout(5):
            while status not in [r["status"] for r in self.reports]:
                await asyncio.sleep(0.005)
        return next(r for r in self.reports if r["status"] == status)

    def source(self, name="emi"):
        return self.cfg.actions[f"{name}.echo"].secrets["login"].source

    def tap(self, telegram_id, approve=True, n=-1):
        token = self.sent[n]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].removeprefix("y:")
        self.approvals.telegram(token, telegram_id, approve)


def play(cfg, script):
    async def go():
        world = World(cfg)
        async with asyncio.TaskGroup() as group:
            await script(world, group)
        return world

    return asyncio.run(go())


def ask(say="hi", action="emi.echo", requester="u-emi", rid="r1", reason="to test"):
    return {"type": "request", "id": rid, "action": action, "parameters": {"say": say}, "reason": reason, "requester_user_id": requester}


def approved(say, before=lambda world: None):
    async def script(world, group):
        before(world)
        await world.bridge.receive(ask(say), group)
        await world.until("pending")
        assert world.source().reads == []
        world.tap(111)

    return script


def test_an_approved_request_runs_and_returns_its_result(cfg):
    world = play(cfg, approved("hi"))
    assert [r["status"] for r in world.reports] == ["pending", "running", "completed"]
    assert world.reports[-1]["summary"] == "said hi" and world.reports[-1]["data"] == {"user": "emi"}
    assert world.edits[-1].endswith("Done: said hi")
    assert "hunter2-secret" not in json.dumps([world.reports, world.sent, world.edits])


def test_a_passkey_approves_through_pris(cfg, keys):
    async def script(world, group):
        await world.bridge.receive(ask(), group)
        card = (await world.until("pending"))["card"]
        assert card["passkeys"] == [keys["emi"].id]
        assert {"label": "Account", "value": "Personal (emi-stub)"} in card["rows"]
        await world.bridge.receive({"type": "approve", "id": "r1", "credential": {"id": keys["emi"].id}}, group)
        await world.bridge.receive({"type": "approve", "id": "r1", "credential": keys["emi"].sign(base64url_to_bytes(card["challenge"]))}, group)

    world = play(cfg, script)
    assert {"session": "", "status": "running", "via": "web"} in world.reports and world.reports[-1]["status"] == "completed"
    assert "refused" in [r["status"] for r in world.reports]


def test_the_owner_of_the_source_is_asked_not_the_requester(cfg):
    async def script(world, group):
        await world.bridge.receive(ask(action="jazz.echo"), group)
        await world.until("pending")
        assert world.sent[0]["chat_id"] == 222 and "Asked by: emi" in world.sent[0]["text"]
        with pytest.raises(Exception, match="only the owner"):
            world.tap(111)
        world.tap(222, approve=False)

    world = play(cfg, script)
    assert world.reports[-1]["status"] == "denied" and world.source("jazz").reads == []


@pytest.mark.parametrize("message", [
    ask(action="other"), ask(requester="u-jazz"), ask(reason=" \n "), ask(reason="x" * 501), ask() | {"parameters": {"say": 1}},
    ask() | {"parameters": {"say": "hi", "more": 1}},
])
def test_an_invalid_request_reaches_nobody(cfg, message):
    async def script(world, group):
        await world.bridge.receive(message, group)

    world = play(cfg, script)
    assert [r["status"] for r in world.reports] == ["failed"] and world.sent == []


def test_one_open_request_per_owner(cfg):
    async def script(world, group):
        await world.bridge.receive(ask(), group)
        await world.until("pending")
        await world.bridge.receive(ask(rid="r2"), group)
        assert "another request" in (await world.until("failed"))["summary"]
        world.tap(111)

    assert len(play(cfg, script).sent) == 1


@pytest.mark.parametrize("say", ["leak", "leak-error"])
def test_a_result_with_the_password_is_dropped(cfg, say, caplog):
    world = play(cfg, approved(say))
    assert world.reports[-1]["status"] == "failed" and "dropped" in world.reports[-1]["summary"]
    assert "hunter2-secret" not in json.dumps([world.reports, world.edits]) + caplog.text


def test_a_failure_says_why(cfg):
    assert play(cfg, approved("boom")).reports[-1]["summary"] == "RuntimeError: the site is down"


def test_a_locked_source_is_named(cfg):
    world = play(cfg, approved("hi", lambda world: setattr(world.source(), "locked", True)))
    assert world.reports[-1]["summary"].startswith("emi-stub is locked")


def test_a_cancelled_request_does_not_run(cfg):
    async def script(world, group):
        await world.bridge.receive(ask(), group)
        await world.until("pending")
        await world.bridge.receive({"type": "cancel", "id": "r1"}, group)

    world = play(cfg, script)
    assert world.source().reads == [] and world.edits[-1].endswith("Cancelled")


def test_an_approval_after_pris_dropped_the_request_does_not_run(cfg):
    world = play(cfg, approved("hi", lambda world: world.gone.add("running")))
    assert world.source().reads == [] and world.edits[-1].endswith("Cancelled")


def test_text_from_pris_cannot_imitate_a_row(cfg):
    assert one_line("ok\nWebsite: bank‮​ x") == "ok Website: bank x"

    async def script(world, group):
        await world.bridge.receive(ask(reason="ok\nAccount: other"), group)
        await world.until("pending")
        world.tap(111, approve=False)

    assert play(cfg, script).sent[0]["text"].count("\nAccount: ") == 1
