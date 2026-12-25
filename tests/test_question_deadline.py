"""A question asked in a web turn waits for as long as the person takes; in another channel's turn it gives up."""

import asyncio

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db, users
from pris.core.config import load_config
from pris.tools import interaction
from test_agent import options_for

QUESTIONS = [{"question": "Which?", "options": [{"label": "A"}]}]


def _ask(conversation_id: str, source: str, channel: str, monkeypatch) -> str:
    """Calls ask_user in a turn of that channel and answers its question only after it has waited past the deadline."""
    monkeypatch.setenv("PRIS_CHANNEL", channel)
    db.create_conversation(conversation_id, source, "x", "Question", "m1")
    mcp = MCPServer("test")
    interaction.register(mcp, load_config(), conversation_id=conversation_id)
    db.mark_turn_running(conversation_id)

    async def play():
        call = asyncio.create_task(mcp.call_tool("ask_user", {"questions": QUESTIONS}))
        await asyncio.sleep(0.5)
        pending = db.active_pending_question(conversation_id)
        if pending is not None:
            db.answer_pending_question(pending["id"], "A")
        return await call

    try:
        return str(asyncio.run(play()))
    finally:
        db.mark_turn_done(conversation_id)


@pytest.mark.parametrize("source", ["web", "telegram"])
def test_a_web_turns_question_has_no_deadline(source, monkeypatch):
    monkeypatch.setattr(interaction, "QUESTION_TIMEOUT_SECONDS", 0.0)
    assert '"answer": "A"' in _ask(f"c-deadline-web-{source}", source, "web", monkeypatch).replace("\\", "")


@pytest.mark.parametrize("source", ["web", "telegram"])
def test_a_question_of_another_channels_turn_times_out(source, monkeypatch):
    monkeypatch.setattr(interaction, "QUESTION_TIMEOUT_SECONDS", 0.0)
    with pytest.raises(ToolError, match="timed out"):
        _ask(f"c-deadline-telegram-{source}", source, "telegram", monkeypatch)


def test_only_the_web_chats_cli_waits_on_a_silent_tool_call(admin):
    actor = users.actor_for_user(admin)
    web, _ = options_for(actor, "web")
    telegram, _ = options_for(actor, "telegram")
    assert web.mcp_servers["pris"]["timeout"] == 2**31 - 1
    assert "timeout" not in telegram.mcp_servers["pris"]
