import asyncio
import dataclasses
import uuid

import pytest

from pris.channels.web import app as web_app_mod
from pris.core import agent, db, runtime, users
from pris.core.config import SubagentProfile, TurnProfile, load_config

URL = "/api/active-model"


@pytest.fixture(autouse=True)
def no_overrides(admin):
    yield
    db.clear_chat_override(f"web:{admin.id}", "model")
    db.clear_chat_override(f"web:{admin.id}", "effort")


def _conversation(user_id: str) -> str:
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "web", user_id, "header", "model-a")
    return conversation_id


def _default() -> dict:
    cfg = load_config()
    main = cfg.channels["web"].main
    return {"model": cfg.models[main.role].model, "effort": main.effort}


def _get(client, conversation_id: str | None) -> dict:
    params = {} if conversation_id is None else {"conversation_id": conversation_id}
    response = client.get(URL, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_everybody_reads_the_model_of_their_own_conversations_only(admin_client, member_client, unlinked_client, admin, member):
    own, foreign = _conversation(member.id), _conversation(admin.id)
    assert _get(member_client, own) == {"used": None, "next": _default(), "running": False}
    assert member_client.get(URL, params={"conversation_id": foreign}).status_code == 404
    assert member_client.get(URL, params={"conversation_id": str(uuid.uuid4())}).status_code == 404
    assert admin_client.get(URL, params={"conversation_id": own}).status_code == 404
    assert unlinked_client.get(URL).status_code == 403


def test_the_next_turn_shows_only_when_it_differs_from_the_last(admin_client, admin):
    conversation_id = _conversation(admin.id)
    asked = _default()
    db.set_turn_profile(conversation_id, asked["model"], asked["effort"])
    assert _get(admin_client, conversation_id) == {"used": asked, "next": None, "running": False}

    # The API's own name for the model is shown, and is not mistaken for a change.
    db.update_turn_profile(conversation_id, served_model="model-a-dated")
    used = {"model": "model-a-dated", "effort": asked["effort"]}
    assert _get(admin_client, conversation_id) == {"used": used, "next": None, "running": False}

    db.set_chat_state(f"web:{admin.id}", model="model-b")
    assert _get(admin_client, conversation_id)["next"] == {"model": "model-b", "effort": asked["effort"]}
    assert _get(admin_client, None) == {"used": None, "next": {"model": "model-b", "effort": asked["effort"]}, "running": False}

    db.clear_chat_override(f"web:{admin.id}", "model")
    db.set_chat_state(f"web:{admin.id}", effort="max")
    assert _get(admin_client, conversation_id)["next"] == {"model": asked["model"], "effort": "max"}


def test_an_effort_left_to_the_decision_model_is_not_announced_as_a_change(admin_client, admin, monkeypatch):
    cfg = load_config()
    web = dataclasses.replace(cfg.channels["web"], efforts=("low", "high"))
    cfg = dataclasses.replace(cfg, channels=cfg.channels | {"web": web})
    monkeypatch.setattr(web_app_mod, "load_config", lambda: cfg)
    assert _get(admin_client, None)["next"]["effort"] is None
    conversation_id = _conversation(admin.id)
    db.set_turn_profile(conversation_id, _default()["model"], "low")
    assert _get(admin_client, conversation_id)["next"] is None


def test_a_started_turn_records_what_it_runs_on(admin, monkeypatch):
    class FakeTurn:
        def __init__(self, **kw):
            self.profile = kw["profile"]

    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    monkeypatch.setattr(runtime, "_drive", lambda c, r: asyncio.sleep(0))
    monkeypatch.setattr(runtime.db, "mark_turn_running", lambda c: None)
    conversation_id = _conversation(admin.id)
    db.set_turn_profile(conversation_id, "old-model", "low")
    db.update_turn_profile(conversation_id, served_model="old-model-dated")

    async def start():
        await runtime.start_or_steer(
            load_config(), conversation_id, source="web", actor=users.actor_for_user(admin), prompt="hi", images=[],
            user_event={"type": "user", "text": "hi", "images": [], "files": [], "at": 0.0},
            model="model-b", effort="high",
        )

    asyncio.run(start())
    assert db.turn_profile(conversation_id) == {"model": "model-b", "effort": "high", "served_model": None}


def test_a_turn_follows_the_reply_model_a_skills_switch_and_the_hooks_effort(admin, monkeypatch):
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    def reply(model: str, parent: str | None) -> AssistantMessage:
        return AssistantMessage(content=[TextBlock(text="ok")], model=model, parent_tool_use_id=parent)

    class FakeSDKClient:
        def __init__(self, options):
            self.options = options

        async def connect(self):
            pass

        async def query(self, _stream):
            pass

        async def set_model(self, model: str):
            pass

        async def receive_messages(self):
            yield reply("main-model-dated", None)
            yield reply("subagent-model", "toolu_1")
            yield reply("<synthetic>", None)
            yield ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id="s", total_cost_usd=0.01, usage={}, result="ok",
            )

        async def disconnect(self):
            pass

    monkeypatch.setattr(agent, "ClaudeSDKClient", FakeSDKClient)
    cfg = load_config()
    conversation_id = _conversation(admin.id)
    db.set_turn_profile(conversation_id, "main-model", "low")
    turn = agent.Turn(
        cfg=cfg, conversation_id=conversation_id, session_id=conversation_id, resume_at=None,
        actor=users.actor_for_user(admin), channel="cron",
        profile=TurnProfile("main-model", "low", SubagentProfile("subagent-model", "low"), None),
        prompt="hi", images=[], conversation=runtime.ensure_conv_dirs(conversation_id),
    )

    async def play():
        async for _ in turn.events():
            pass

    asyncio.run(play())
    assert db.turn_profile(conversation_id) == {"model": "main-model", "effort": "low", "served_model": "main-model-dated"}

    asyncio.run(turn._switch_model("skill-model"))
    assert db.turn_profile(conversation_id) == {"model": "skill-model", "effort": "low", "served_model": None}

    stop = turn.client.options.hooks["Stop"][0].hooks[0]
    # A subagent's effort is its own, and a model that takes none reports none.
    asyncio.run(stop({"agent_id": "a1", "effort": {"level": "max"}}, None, None))
    asyncio.run(stop({}, None, None))
    assert db.turn_profile(conversation_id)["effort"] == "low"
    asyncio.run(stop({"effort": {"level": "high"}}, None, None))
    assert db.turn_profile(conversation_id)["effort"] == "high"
    assert stop in turn.client.options.hooks["PostToolUse"][0].hooks
