import asyncio
import json

import httpx
import pytest
from webauthn.helpers import base64url_to_bytes

from conftest import ORIGIN
from pris_bridge.approval import Approvals, Refused
from pris_bridge.bridge import Bridge, one_line


class World:
    """A bridge between a fake Pris and a fake desktop."""

    def __init__(self, cfg):
        self.reports: list[dict] = []
        self.shown: list[tuple[str, str]] = []
        self.gone: set[str] = set()  # statuses Pris answers with 409
        http = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        self.approvals = Approvals(ORIGIN, "pris.example")
        self.bridge = Bridge(cfg, http, self._notify, self.approvals)
        self.cfg = cfg

    async def _notify(self, title, text, replaces):
        assert replaces == (None if "approve?" in title else "7")
        self.shown.append((title, text))
        return "7"

    def _answer(self, request):
        body = json.loads(request.content)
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

    async def approve(self, key, rid="r1"):
        challenge = next(r for r in self.reports if r["status"] == "pending")["card"]["challenge"]
        self.approvals.passkey(rid, key.sign(base64url_to_bytes(challenge)))


def play(cfg, script):
    async def go():
        world = World(cfg)
        async with asyncio.TaskGroup() as group:
            await script(world, group)
        return world

    return asyncio.run(go())


def ask(say="hi", action="emi.echo", requester="u-emi", rid="r1", reason="to test"):
    return {"type": "request", "id": rid, "action": action, "parameters": {"say": say}, "reason": reason, "requester_user_id": requester}


def approved(say, keys, before=lambda world: None):
    async def script(world, group):
        before(world)
        await world.bridge.receive(ask(say), group)
        await world.until("pending")
        assert world.source().reads == []
        await world.approve(keys["emi"])

    return script


def test_an_approved_request_runs_and_returns_its_result(cfg, keys):
    world = play(cfg, approved("hi", keys))
    assert [r["status"] for r in world.reports] == ["pending", "running", "completed"]
    assert world.reports[-1]["summary"] == "said hi" and world.reports[-1]["data"] == {"user": "emi"}
    assert [title for title, _ in world.shown] == ["emi, approve? Say something", "Done: Say something"]
    assert "hunter2-secret" not in json.dumps([world.reports, world.shown])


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


def test_the_owner_of_the_source_approves_not_the_requester(cfg, keys):
    async def script(world, group):
        await world.bridge.receive(ask(action="jazz.echo"), group)
        assert (await world.until("pending"))["card"]["passkeys"] == [keys["jazz"].id]
        assert world.shown[0][0].startswith("jazz, approve?") and "Asked by: emi" in world.shown[0][1]
        with pytest.raises(Refused, match="not enrolled for the owner"):
            await world.approve(keys["emi"])
        await world.bridge.receive({"type": "deny", "id": "r1"}, group)

    world = play(cfg, script)
    assert world.reports[-1]["status"] == "denied" and world.source("jazz").reads == []


def test_a_person_without_a_passkey_is_not_asked(raw, parse):
    raw["people"]["emi"]["passkeys"] = []

    async def script(world, group):
        await world.bridge.receive(ask(), group)

    world = play(parse(raw), script)
    assert "pris-bridge enroll emi" in world.reports[0]["summary"] and world.shown == []


@pytest.mark.parametrize("message", [
    ask(action="other"), ask(requester="u-jazz"), ask(reason=" \n "), ask(reason="x" * 501), ask() | {"parameters": {"say": 1}},
    ask() | {"parameters": {"say": "hi", "more": 1}},
])
def test_an_invalid_request_reaches_nobody(cfg, message):
    async def script(world, group):
        await world.bridge.receive(message, group)

    world = play(cfg, script)
    assert [r["status"] for r in world.reports] == ["failed"] and world.shown == []


def test_one_open_request_per_owner(cfg, keys):
    async def script(world, group):
        await world.bridge.receive(ask(), group)
        await world.until("pending")
        await world.bridge.receive(ask(rid="r2"), group)
        assert "another request" in (await world.until("failed"))["summary"]
        await world.approve(keys["emi"])

    assert len(play(cfg, script).shown) == 2


@pytest.mark.parametrize("say", ["leak", "leak-error"])
def test_a_result_with_the_password_is_dropped(cfg, keys, say, caplog):
    world = play(cfg, approved(say, keys))
    assert world.reports[-1]["status"] == "failed" and "dropped" in world.reports[-1]["summary"]
    assert "hunter2-secret" not in json.dumps([world.reports, world.shown]) + caplog.text


def test_a_failure_says_why(cfg, keys):
    assert play(cfg, approved("boom", keys)).reports[-1]["summary"] == "RuntimeError: the site is down"


def test_a_locked_source_is_named(cfg, keys):
    world = play(cfg, approved("hi", keys, lambda world: setattr(world.source(), "locked", True)))
    assert world.reports[-1]["summary"].startswith("emi-stub is locked")


def test_a_cancelled_request_does_not_run(cfg):
    async def script(world, group):
        await world.bridge.receive(ask(), group)
        await world.until("pending")
        await world.bridge.receive({"type": "cancel", "id": "r1"}, group)

    world = play(cfg, script)
    assert world.source().reads == [] and world.shown[-1][0].startswith("Cancelled")


def test_an_approval_after_pris_dropped_the_request_does_not_run(cfg, keys):
    world = play(cfg, approved("hi", keys, lambda world: world.gone.add("running")))
    assert world.source().reads == [] and world.shown[-1][0].startswith("Cancelled")


def test_text_from_pris_cannot_imitate_a_row(cfg):
    assert one_line("ok\nWebsite: bank‮​ x") == "ok Website: bank x"

    async def script(world, group):
        await world.bridge.receive(ask(reason="ok\nAccount: other"), group)
        await world.until("pending")
        await world.bridge.receive({"type": "deny", "id": "r1"}, group)

    assert play(cfg, script).shown[0][1].count("\nAccount: ") == 1
