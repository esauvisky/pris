"""The message the CLI expects next, for the web composer. A fake CLI client."""
import asyncio
import types
import uuid

import pytest
from claude_agent_sdk import ResultMessage

from pris.core import agent, db, runtime
from pris.core.config import CONFIG_PATH, SubagentProfile, TurnProfile, load_config
from pris.core.users import Actor
from test_agent import options_for


class FakeClient:
    """Its raw stream is what follows the result, as the CLI sends it."""

    def __init__(self, options):
        self.raw: asyncio.Queue = asyncio.Queue()
        self.disconnected = False
        self._query = types.SimpleNamespace(receive_messages=self._raw)

    async def _raw(self):
        while True:
            yield await self.raw.get()

    async def connect(self):
        pass

    async def query(self, prompt):
        pass

    async def receive_messages(self):
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s", result="Run it?",
        )

    async def disconnect(self):
        self.disconnected = True


@pytest.fixture
def clients(monkeypatch):
    made = []

    def make(options):
        made.append(FakeClient(options))
        return made[-1]

    monkeypatch.setattr(agent, "ClaudeSDKClient", make)
    return made


def _conversation(admin) -> str:
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "web", admin.id, "Suggest", "m1")
    return cid


async def _run_turn(admin, cid, channel="web"):
    conversation = runtime.ensure_conv_dirs(cid)
    turn = agent.Turn(
        cfg=load_config(), conversation_id=cid, session_id=cid, resume_at=None, actor=Actor(admin.id, admin.name, True, None),
        channel=channel, profile=TurnProfile(model="m", effort="high", subagent=SubagentProfile(model="s", effort="low"), sampling=None),
        prompt="hi", images=[], conversation=conversation,
    )
    async for _ in turn.events():
        pass


def test_only_a_web_turn_asks_for_suggestions(admin):
    actor = Actor(admin.id, admin.name, True, None)
    assert options_for(actor, "web")[0].extra_args == {"prompt-suggestions": "true"}
    assert options_for(actor, "telegram")[0].extra_args == {}


def test_a_suggestion_lasts_until_the_next_turn(admin, clients):
    async def play():
        cid = _conversation(admin)
        assert await runtime.suggestion(cid) is None
        await _run_turn(admin, cid)
        # Asked for before the CLI has sent it.
        waiting = asyncio.create_task(runtime.suggestion(cid))
        await asyncio.sleep(0)
        clients[0].raw.put_nowait({"type": "system", "subtype": "session_state_changed"})
        clients[0].raw.put_nowait({"type": "prompt_suggestion", "suggestion": "yes, run it"})
        assert await waiting == "yes, run it"
        assert await runtime.suggestion(cid) == "yes, run it"

        # The next turn takes over the stream of the same client; who still waits for a suggestion gets none.
        await _run_turn(admin, cid)
        waiting = asyncio.create_task(runtime.suggestion(cid))
        await asyncio.sleep(0)
        await _run_turn(admin, cid)
        assert await waiting is None and len(clients) == 1
        await agent.close_warm_clients()
        assert clients[0].disconnected and await runtime.suggestion(cid) is None

    asyncio.run(play())


def test_a_cli_with_no_idea_ends_the_wait(admin, clients, monkeypatch):
    monkeypatch.setattr(agent, "SUGGESTION_SECONDS", 0.01)

    async def play():
        cid = _conversation(admin)
        await _run_turn(admin, cid)
        assert await runtime.suggestion(cid) is None
        await agent.close_warm_clients()

    asyncio.run(play())


def test_only_the_owner_reads_a_suggestion(admin, admin_client, member_client):
    cid = _conversation(admin)
    assert admin_client.get(f"/api/conversations/{cid}/suggestion").json() == {"text": None}
    assert member_client.get(f"/api/conversations/{cid}/suggestion").status_code == 404


def test_the_switch_is_saved_from_the_admin_panel(admin, admin_client):
    before = CONFIG_PATH.read_text(encoding="utf-8")
    try:
        section = admin_client.get("/api/admin/config").json()["web"]
        assert section["suggestions"] is True
        assert admin_client.put("/api/admin/config", json={"web": section | {"suggestions": False}}).status_code == 200
        assert options_for(Actor(admin.id, admin.name, True, None), "web")[0].extra_args == {}
        # A save that does not name it keeps it.
        del section["suggestions"]
        assert admin_client.put("/api/admin/config", json={"web": section}).status_code == 200
        assert load_config().web.suggestions is False
        assert admin_client.put("/api/admin/config", json={"web": section | {"suggestions": "no"}}).status_code == 400
    finally:
        CONFIG_PATH.write_text(before, encoding="utf-8")
