import asyncio
import dataclasses
import types
import uuid

import pytest

from pris.channels.web import app as web_app_mod
from pris.core import commands, db, runtime
from pris.core.config import load_config

URL = "/api/model-choices"


@pytest.fixture(autouse=True)
def gateway_models(monkeypatch):
    async def fetch(cfg):
        return ["model-a", "model-b"]

    monkeypatch.setattr(commands, "fetch_models", fetch)


@pytest.fixture(autouse=True)
def no_overrides(admin):
    yield
    db.clear_chat_override(f"web:{admin.id}", "model")
    db.clear_chat_override(f"web:{admin.id}", "effort")


def _conversation(user_id: str) -> str:
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "web", user_id, "picker", "model-a")
    return conversation_id


def _command(client, line: str, conversation_id: str | None) -> str:
    response = client.post("/api/chat", json={"message": line, "conversation_id": conversation_id})
    assert response.status_code == 200, response.text
    return response.text


def _decided_efforts(monkeypatch, efforts: tuple[str, ...]) -> None:
    """The web channel with the decision model's effort pick on."""
    cfg = load_config()
    web = dataclasses.replace(cfg.channels["web"], efforts=efforts)
    cfg = dataclasses.replace(cfg, channels=cfg.channels | {"web": web})
    monkeypatch.setattr(web_app_mod, "load_config", lambda: cfg)


def test_only_an_admin_reads_the_picker(member_client, unlinked_client, member):
    assert member_client.get(URL).status_code == 403
    assert member_client.get(URL, params={"conversation_id": _conversation(member.id)}).status_code == 403
    assert unlinked_client.get(URL).status_code == 403


def test_the_picker_serves_only_the_callers_conversations(admin_client, admin, member):
    assert admin_client.get(URL, params={"conversation_id": _conversation(admin.id)}).status_code == 200
    assert admin_client.get(URL, params={"conversation_id": _conversation(member.id)}).status_code == 404
    assert admin_client.get(URL, params={"conversation_id": str(uuid.uuid4())}).status_code == 404


def test_the_picker_shows_the_override_the_commands_set(admin_client):
    channel = load_config().channels["web"]
    default = load_config().models[channel.main.role].model
    before = admin_client.get(URL).json()
    assert before["models"] == ["model-a", "model-b"] and before["running"] is None
    assert before["model"] == {"override": None, "default": default, "from_skill": False}
    assert before["effort"] == {"override": None, "default": channel.main.effort, "frozen": False}

    _command(admin_client, "/model model-b", None)
    _command(admin_client, "/effort max", None)
    after = admin_client.get(URL).json()
    assert after["model"]["override"] == "model-b" and after["effort"]["override"] == "max"

    _command(admin_client, "/model unlisted", None)
    assert admin_client.get(URL).json()["models"] == ["model-a", "model-b", "unlisted"]

    _command(admin_client, "/model default", None)
    _command(admin_client, "/effort default", None)
    assert admin_client.get(URL).json() == before


def test_default_is_the_skill_model_and_the_frozen_effort_of_the_conversation(admin_client, admin, monkeypatch):
    _decided_efforts(monkeypatch, ("low", "high"))
    conversation_id = _conversation(admin.id)
    db.set_conversation_model(conversation_id, "skill-model")
    db.set_conversation_effort(conversation_id, "high")
    got = admin_client.get(URL, params={"conversation_id": conversation_id}).json()
    assert got["model"] == {"override": None, "default": "skill-model", "from_skill": True}
    assert got["effort"] == {"override": None, "default": "high", "frozen": True}
    assert "model: skill-model (default)" in _command(admin_client, "/model default", conversation_id)
    assert "effort: high on skill-model (default)" in _command(admin_client, "/effort default", conversation_id)


def test_a_new_chats_effort_is_left_to_the_decision_model(admin_client, monkeypatch):
    _decided_efforts(monkeypatch, ("low", "high"))
    assert admin_client.get(URL).json()["effort"] == {"override": None, "default": None, "frozen": False}
    assert "effort: picked from the next message" in _command(admin_client, "/effort default", None)
    # One effort to choose from is taken without asking.
    _decided_efforts(monkeypatch, ("high",))
    assert admin_client.get(URL).json()["effort"]["default"] == "high"


def test_the_picker_says_what_runs_now_and_how_an_effort_the_model_refuses_runs(admin_client, admin, monkeypatch):
    async def efforts(cfg):
        return {"model-b": ("low", "high")}

    monkeypatch.setattr(commands, "model_efforts", efforts)
    conversation_id = _conversation(admin.id)
    profile = types.SimpleNamespace(model="model-a", effort="low")
    runtime.RUNS[conversation_id] = types.SimpleNamespace(
        changed=asyncio.Event(), turn=types.SimpleNamespace(finished=False, failed=None, profile=profile)
    )
    _command(admin_client, "/model model-b", conversation_id)
    got = admin_client.get(URL, params={"conversation_id": conversation_id}).json()
    assert got["running"] == {"model": "model-a", "effort": "low"} and got["model"]["override"] == "model-b"
    assert {"value": "medium", "runs_as": "high"} in got["efforts"]


def test_effort_next_steps_from_what_the_chat_runs_on(admin_client, monkeypatch):
    levels = list(commands.EFFORTS)
    start = levels.index(load_config().channels["web"].main.effort)
    for step in range(1, len(levels) + 1):
        expected = levels[(start + step) % len(levels)]
        assert f"effort: {expected} on " in _command(admin_client, "/effort next", None)
        assert admin_client.get(URL).json()["effort"]["override"] == expected

    # A default left to the decision model starts at the first level.
    _decided_efforts(monkeypatch, ("low", "high"))
    _command(admin_client, "/effort default", None)
    assert f"effort: {levels[0]} on " in _command(admin_client, "/effort next", None)
