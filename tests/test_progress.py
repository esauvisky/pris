import asyncio
import types

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramServerError
from aiogram.methods import DeleteMessage, SendMessage, SendRichMessage, SendRichMessageDraft
from aiogram.types import InlineKeyboardButton

from pris.channels.telegram import format as tg_format
from pris.channels.telegram import progress
from pris.channels.telegram.progress import Progress
from pris.core.config import load_config


def _progress(chat_id: int = -5) -> tuple[Progress, list]:
    calls = []

    async def fake_bot(method):
        calls.append(method)
        return types.SimpleNamespace(message_id=len(calls))

    return Progress(fake_bot, chat_id, None, load_config(), model="m1", effort="low", session_number=4), calls


def _use(p: Progress, tool_id: str, name: str, tool_input: dict, *, error: bool = False) -> None:
    p.add({"type": "tool_use", "agent": None, "id": tool_id, "name": name, "input": tool_input})
    p.add({"type": "tool_result", "tool_use_id": tool_id, "is_error": error})


def test_shared_prefix_needs_most_calls_and_leaves_something():
    env = "cd /root/pris && PRIS_ROOT=/root/pris"
    assert progress._shared_prefix([f"{env} ls", f"{env} du -sh", f"{env} git log", "ping host"]) == env + " "
    assert progress._shared_prefix([f"{env} ls", "ping host", "git status"]) == ""
    # The whole of a call is never cut: something has to be left after the prefix.
    assert progress._shared_prefix(["docker compose ps", "docker compose ps"]) == "docker compose "
    # Too short to be worth cutting.
    assert progress._shared_prefix(["ls a", "ls b"]) == ""


def test_a_run_of_one_tool_is_one_row_with_its_count_and_no_shared_prefix():
    async def play() -> str:
        p, _ = _progress()
        env = "cd /root/pris && PRIS_ROOT=/root/pris"
        _use(p, "r1", "Read", {"file_path": "/x/notes.md"})
        _use(p, "b1", "Bash", {"command": f"{env} sqlite3 data.db"})
        _use(p, "b2", "Bash", {"command": f"{env} git log"}, error=True)
        _use(p, "b3", "Bash", {"command": f"{env} du -sh data"})
        _use(p, "r2", "Read", {"file_path": "/x/todo.md"})
        rows = p._rows([e for e in p._entries if isinstance(e, progress._Step)], 0.0)
        p.stop()
        return rows

    rows = asyncio.run(play()).removeprefix("<footer>").removesuffix("</footer>").split("<br>")
    assert rows == ["• Read notes.md", "• Bash (3x) du -sh data · 1 failed", "• Read todo.md"]


def test_a_run_that_all_failed_is_struck_through():
    async def play() -> str:
        p, _ = _progress()
        _use(p, "b1", "Bash", {"command": "ping a"}, error=True)
        _use(p, "b2", "Bash", {"command": "ping b"}, error=True)
        rows = p._rows(list(p._entries), 0.0)
        p.stop()
        return rows

    assert asyncio.run(play()) == "<footer><s>• Bash (2x) ping b · 2 failed</s></footer>"


def test_live_view_shows_the_newest_twenty_rows():
    async def play() -> str:
        p, _ = _progress()
        for i in range(25):
            _use(p, f"r{i}", "Read" if i % 2 else "Grep", {"file_path": f"/x/{i}.md", "pattern": f"p{i}"})
        view = p._live(0.0)
        p.stop()
        return view

    view = asyncio.run(play())
    assert "25 steps · latest 20 rows shown" in view and view.count("• ") == 20 and "p24" in view and "p4<" not in view


def test_the_inbox_link_ends_the_trail_and_the_summary_only_counts(monkeypatch):
    monkeypatch.setattr(progress.brain, "pending", lambda _: ["MEMORY.md", "memory/x.md"])

    async def play() -> str:
        p, _ = _progress()
        p._inbox_url = "https://pris.example.com/admin#inbox"
        _use(p, "r1", "Read", {"file_path": "/x/notes.md"})
        trail = p._trail(30000, 0.0, interrupted=False)
        p.stop()
        return trail

    trail = asyncio.run(play())
    summary, body = trail.split("</summary>")
    assert "2 brain changes to confirm" in summary and "<a " not in summary
    assert body.endswith('<footer><a href="https://pris.example.com/admin#inbox">Confirm 2 brain changes</a></footer></details>')


def test_parallel_running_step_stays_visible_when_newer_call_finishes_first():
    async def play() -> str:
        p, _ = _progress()
        p.add({"type": "tool_use", "agent": None, "id": "a1", "name": "Agent", "input": {"description": "first agent"}})
        p.add({"type": "tool_use", "agent": "a1", "id": "s1", "name": "Grep", "input": {"pattern": "x"}})
        p.add({"type": "tool_use", "agent": None, "id": "a2", "name": "Agent", "input": {"description": "second agent"}})
        # Second agent finishes while the first is still running.
        p.add({"type": "tool_result", "tool_use_id": "a2", "is_error": False})
        rows = p._rows(list(p._entries), p._entries[0].started + 10.0)
        p.stop()
        return rows

    assert asyncio.run(play()) == "<footer>• Agent (2x) first agent · Grep · 10s</footer>"


def test_private_chat_draft_omits_stop_button():
    async def play() -> list:
        p, calls = _progress(chat_id=42)
        p.stop()
        await p._write("<tg-thinking>Thinking…</tg-thinking>")
        return calls

    calls = asyncio.run(play())
    assert len(calls) == 1
    assert isinstance(calls[0], SendRichMessageDraft)
    assert calls[0].can_stop is None
    assert calls[0].keep_on_stop is None


def test_answer_prose_keeps_telegram_tags_and_shows_any_other_angle_brackets_as_written():
    md = tg_format.answer_markdown(
        'set <id_da_automacao> to <b>on</b> for <cost $5>, see <https://t.me/x>, <a href="https://t.me">t</a>,\n'
        '<tg-spoiler>s</tg-spoiler> <span class="tg-spoiler">t</span> <br> <script>x</script> <span> `<kept>`'
    )
    assert md == [
        'set \\<id_da_automacao> to <b>on</b> for \\<cost \\$5>, see <https://t.me/x>, <a href="https://t.me">t</a>,  \n'
        '<tg-spoiler>s</tg-spoiler> <span class="tg-spoiler">t</span> \\<br> \\<script>x\\</script> \\<span> `<kept>`'
    ]


def _finishing(delete_error: Exception | None) -> tuple[Progress, list]:
    calls = []

    async def fake_bot(method):
        calls.append(method)
        if isinstance(method, DeleteMessage) and delete_error is not None:
            raise delete_error
        return types.SimpleNamespace(message_id=len(calls))

    p = Progress(fake_bot, -5, None, load_config(), model="m1", effort="low", session_number=4)
    # The live message the turn showed while it ran.
    p._message_id = 99
    return p, calls


def test_finish_returns_the_ids_of_long_copy_blocks_too():
    async def play() -> tuple[list[int], list]:
        p, calls = _finishing(None)
        sent_ids = await p.finish("draft:\n```text\n" + "x" * 300 + "\n```", interrupted=False)
        return sent_ids, calls

    sent_ids, calls = asyncio.run(play())
    copies = [i + 1 for i, m in enumerate(calls) if isinstance(m, SendMessage)]
    answers = [i + 1 for i, m in enumerate(calls) if isinstance(m, SendRichMessage)]
    assert len(copies) == 1 and calls[copies[0] - 1].text == "x" * 300 and sent_ids == answers + copies
    assert isinstance(calls[-1], DeleteMessage)


def test_finish_skips_a_live_message_the_user_already_deleted():
    async def play() -> list[int]:
        p, _ = _finishing(TelegramBadRequest(method=DeleteMessage(chat_id=-5, message_id=99), message="Bad Request: message to delete not found"))
        return await p.finish("done", interrupted=False)

    assert asyncio.run(play()) == [1]


@pytest.mark.parametrize("error", [
    TelegramBadRequest(method=DeleteMessage(chat_id=-5, message_id=99), message="Bad Request: message can't be deleted"),
    TelegramServerError(method=DeleteMessage(chat_id=-5, message_id=99), message="Internal Server Error"),
])
def test_finish_raises_any_other_failure_to_delete_the_live_message(error):
    async def play() -> None:
        p, _ = _finishing(error)
        await p.finish("done", interrupted=False)

    with pytest.raises(type(error)):
        asyncio.run(play())


@pytest.mark.parametrize("error,head,detail", [
    (
        "API Error: 400 Upstream request failed: [400005] Model does not support disabling thinking. Please use low, high, or max.",
        "**⚠️ Request refused** · 400",
        "> Upstream request failed: [400005] Model does not support disabling thinking. Please use low, high, or max.",
    ),
    (
        "API Error: Request rejected (429) · All credentials for model m are cooling down",
        "**⚠️ Rate limited** · 429",
        "> All credentials for model m are cooling down",
    ),
    (
        "API Error: 503 no credential eligible for m. This is a server-side issue, usually temporary — try again in a moment.",
        "**⚠️ Model unavailable** · 503",
        "> no credential eligible for m.",
    ),
    (
        'API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"effort: medium is not supported"}}',
        "**⚠️ Request refused** · 400",
        "> effort: medium is not supported",
    ),
    ("FileNotFoundError: [Errno 2] No such file", "**⚠️ Failed**", "> FileNotFoundError: [Errno 2] No such file"),
])
def test_an_error_is_a_headline_over_its_detail_as_a_quote(error, head, detail):
    assert tg_format.error_markdown(error) == f"{head}\n\n{detail}"


def test_a_failed_turn_ends_with_its_error_the_trail_and_the_buttons_on_the_last_message():
    button = InlineKeyboardButton(text="Retry", callback_data="cmd:/retry")

    async def play() -> list:
        p, calls = _progress()
        await p.finish("", interrupted=False, error="API Error: 400 nope", error_buttons=(button,))
        return calls

    sent = [m for m in asyncio.run(play()) if isinstance(m, SendRichMessage)]
    assert len(sent) == 1
    markdown = sent[0].rich_message.markdown
    assert markdown.startswith("**⚠️ Request refused** · 400\n\n> nope") and "<details>" in markdown
    assert sent[0].reply_markup.inline_keyboard == [[button]]
