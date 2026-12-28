"""An answer the model writes as several text blocks is delivered whole, not only its last block."""
import asyncio

import pytest

from pris.channels.skill_eval import parse_grade
from pris.core.agent import _Answer
from tests.test_progress import _progress, _use


def _text(text, agent=None):
    return {"type": "text", "agent": agent, "text": text}


def _run(*events):
    answer = _Answer()
    return [answer.take(e) for e in events][-1]["result"]


def test_result_has_every_block_after_the_last_tool_call():
    assert _run(
        _text("looking\n\n"), {"type": "tool_use", "agent": None}, {"type": "tool_result", "agent": None},
        _text("the bill\n\n"), {"type": "thinking", "agent": None, "text": ""}, _text("inner", agent="a1"),
        _text("pay it?"), {"type": "result", "result": "pay it?"},
    ) == "the bill\n\npay it?"


@pytest.mark.parametrize("result", [None, "API Error: 500"])
def test_a_result_that_is_not_the_last_block_stays(result):
    assert _run(_text("a\n\n"), _text("b"), {"type": "result", "result": result}) == result


def test_blocks_do_not_leak_into_the_next_result():
    assert _run(
        _text("one"), {"type": "result", "result": "one"}, _text("two"), {"type": "result", "result": "two"},
    ) == "two"


def test_telegram_trail_does_not_repeat_the_answers_blocks():
    async def play():
        p, _ = _progress()
        p.add(_text("looking around\n\n"))
        _use(p, "b1", "Bash", {"command": "ls"})
        p.add(_text("the bill\n\n"))
        p.add(_text("pay it?"))
        out = p._compose(
            "the bill\n\npay it?", 0.0, interrupted=False, error=None, error_buttons=(), reply_to=None,
            sent=lambda _: None,
        )
        p.stop()
        return "".join(out.messages)

    text = asyncio.run(play())
    assert text.count("the bill") == 1 and text.count("pay it?") == 1 and "looking around" in text


def test_grade_is_read_after_a_note():
    verdict = '{"expectations": [{"with_skill": true, "without_skill": false, "evidence": "x"}]}'
    assert parse_grade(f"Both read.\n\n```json\n{verdict}\n```", ("e",))[0]["with_skill"] is True
