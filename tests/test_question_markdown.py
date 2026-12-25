"""A question on Telegram is formatted like an answer: its Markdown is rendered, not shown raw."""

import asyncio
import types

from aiogram.methods import EditMessageText, SendRichMessage

from pris.channels.telegram import bot as tg_bot
from pris.core import db


def test_telegram_question_is_rich_markdown_with_its_options():
    calls = []

    async def fake_bot(method):
        calls.append(method)
        return types.SimpleNamespace(message_id=1)

    options = [{"label": "**Early** `06:00`", "description": "see [the plan](https://x.test/p), $5"},
               {"label": "Late", "description": ""}]
    question = "Which **bed** for <name>?\nPick one."

    db.create_conversation("c-question-md", "telegram", "voice", "Question", "m1")

    async def play() -> None:
        await tg_bot._send_question_msg(fake_bot, 5, None, "c-question-md", "q-md", question, options, False)
        await tg_bot._edit_question_msg(fake_bot, "q-md", "answered", "**Early** `06:00`")

    asyncio.run(play())
    sent, edited = calls
    assert isinstance(sent, SendRichMessage) and isinstance(edited, EditMessageText)
    # Prose as answers have it: the line break kept, a placeholder shown as written, the dollar sign literal.
    body = "**Question**\n\nWhich **bed** for \\<name>?  \nPick one."
    assert sent.rich_message.markdown == (
        f"{body}\n\n"
        "**1.** **Early** `06:00`  \n<i>see [the plan](https://x.test/p), \\$5</i>  \n**2.** Late\n\n"
        "<i>Pick a number or reply with your own answer.</i>"
    )
    assert [b.callback_data for b in sent.reply_markup.inline_keyboard[0]] == ["ans:q-md:0", "ans:q-md:1"]
    assert edited.rich_message.markdown == f"{body}\n\n→ **Early** `06:00`"
    assert edited.text is None and edited.reply_markup is None
