"""An option of a single-select question may carry a preview: stored with the option, shown by web and Telegram."""

import asyncio
import json
import types

import pytest
from aiogram.methods import SendRichMessage
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.channels.telegram import bot as tg_bot
from pris.channels.telegram.format import RICH_BYTES
from pris.core import db
from pris.core.config import load_config, load_prompt
from pris.tools import interaction

SKETCH = "  +------+\n  | side |\n  +------+"


def _ask(conversation_id: str, questions: list[dict]) -> str:
    """Calls ask_user and answers each of its questions with its first option while it waits."""
    mcp = MCPServer("test")
    interaction.register(mcp, load_config(), conversation_id=conversation_id)
    db.mark_turn_running(conversation_id)

    async def play():
        call = asyncio.create_task(mcp.call_tool("ask_user", {"questions": questions}))
        while not call.done():
            pending = db.active_pending_question(conversation_id)
            if pending is not None:
                db.answer_pending_question(pending["id"], pending["options"][0]["label"])
            await asyncio.sleep(0.05)
        return await call

    try:
        return asyncio.run(play())
    finally:
        db.mark_turn_done(conversation_id)


def _conversation(cid: str) -> str:
    db.create_conversation(cid, "web", "x", "Question", "m1")
    return cid


def test_a_preview_is_stored_with_its_option_and_keeps_its_indent():
    cid = _conversation("c-preview-store")
    _ask(cid, [{"question": "Which?", "options": [{"label": "A", "preview": f"\n{SKETCH}\n\n"}, {"label": "B", "preview": " \n "}]}])

    asked = next(ev for ev in db.conversation_events(cid) if ev["type"] == "question")
    assert asked["options"] == [{"label": "A", "description": "", "preview": SKETCH}, {"label": "B", "description": ""}]


@pytest.mark.parametrize(("question", "error"), [
    ({"question": "Which?", "multi": True, "options": [{"label": "A", "preview": "x"}]}, "only for single-select"),
    ({"question": "Which?", "options": [{"label": "A", "preview": "x" * (interaction.MAX_PREVIEW_LEN + 1)}]}, "preview exceeds"),
])
def test_a_preview_is_refused(question, error):
    with pytest.raises(ToolError, match=error):
        _ask(_conversation(f"c-preview-{error}"), [question])


def test_the_tool_description_names_the_preview():
    text = load_prompt("tool-ask_user")
    assert "`preview`" in text and f"at most {interaction.MAX_PREVIEW_LEN} characters" in text


def test_a_question_stored_without_previews_reads_as_it_was():
    cid = _conversation("c-preview-old")
    options = [{"label": "yes", "description": ""}]
    qid = db.create_pending_question(cid, "Old?", options, False)["id"]
    stored = db._conn.execute("SELECT options FROM pending_questions WHERE id = ?", (qid,)).fetchone()["options"]
    assert json.loads(stored) == {"multi": False, "items": options}
    assert db.get_pending_question(qid)["options"] == options


def _telegram(chat_id: int, question: str, options: list[dict]) -> str:
    calls = []

    async def fake_bot(method):
        calls.append(method)
        return types.SimpleNamespace(message_id=1)

    cid = _conversation(f"c-preview-tg-{chat_id}")
    asyncio.run(tg_bot._send_question_msg(fake_bot, chat_id, None, cid, f"q-{cid}", question, options, False))
    [sent] = calls
    assert isinstance(sent, SendRichMessage)
    return sent.rich_message.markdown


def test_telegram_puts_each_preview_in_a_code_block_under_its_option():
    options = [
        {"label": "Side", "description": "beside", "preview": f"{SKETCH}\n**as written** $5"},
        {"label": "Fenced", "description": "", "preview": "Run:\n```sh\nwater --now\n```"},
        {"label": "Plain", "description": ""},
    ]
    assert _telegram(501, "Which layout?", options) == (
        "**Question**\n\nWhich layout?\n\n"
        f"**1.** Side  \n<i>beside</i>\n\n```\n{SKETCH}\n**as written** $5\n```\n\n"
        "**2.** Fenced\n\n```\nRun:\nwater --now\n```\n\n"
        "**3.** Plain\n\n"
        "<i>Pick a number or reply with your own answer.</i>"
    )


def test_telegram_message_with_the_longest_previews_fits():
    options = [
        {"label": "l" * interaction.MAX_OPTION_LEN, "description": "d" * interaction.MAX_DESCRIPTION_LEN,
         "preview": "─" * interaction.MAX_PREVIEW_LEN}
        for _ in range(interaction.MAX_OPTIONS)
    ]
    text = _telegram(502, "q" * 10_000, options)
    assert len(text.encode()) <= RICH_BYTES
    assert text.count("─" * interaction.MAX_PREVIEW_LEN) == interaction.MAX_OPTIONS
