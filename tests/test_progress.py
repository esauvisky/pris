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


def _task(phase: str, *, name: str | None = None, agents: list[dict] | None = None, status: str = "running") -> dict:
    """An event of the task behind the Workflow call w1."""
    return {
        "type": "task", "phase": phase, "task_id": "k1", "task_type": "local_workflow" if phase == "started" else None,
        "tool_use_id": "w1", "description": "Review every prompt", "status": status, "last_tool": None, "summary": None,
        "workflow_name": name, "workflow": agents,
    }


def _agent(index: int, state: str, tool: str | None = None) -> dict:
    return {"index": index, "label": f"review:{index}", "state": state, "tool": tool}


def _workflow(p: Progress, agents: list[dict]) -> None:
    """A Workflow call given a script, whose task then names it and reports `agents`."""
    p.add({"type": "tool_use", "agent": None, "id": "w1", "name": "Workflow", "input": {"script": "export const meta = {}"}})
    p.add(_task("started", name="prompt-doctor"))
    p.add({"type": "tool_result", "tool_use_id": "w1", "is_error": False})
    p.add(_task("progress", agents=agents))


def test_a_workflow_is_known_by_the_name_its_task_reports_not_by_its_script():
    async def play() -> tuple[str, str]:
        p, _ = _progress()
        p.add({"type": "tool_use", "agent": None, "id": "w1", "name": "Workflow", "input": {"script": "export const meta = {}"}})
        before = p._rows(list(p._entries), 0.0)
        p.add(_task("started", name="prompt-doctor"))
        after = p._rows(list(p._entries), 0.0)
        p.stop()
        return before, after

    assert asyncio.run(play()) == ("<footer>• Workflow</footer>", "<footer>• Workflow prompt-doctor</footer>")


def test_a_running_workflow_is_a_block_of_its_agents_under_its_name():
    async def play() -> str:
        p, _ = _progress()
        _workflow(p, [_agent(1, "done", "Read"), _agent(2, "running", "Grep"), _agent(3, "failed"), _agent(4, "queued")])
        p.add(_task("progress", agents=[_agent(4, "running")]))
        view = p._live(progress.time.monotonic() + 42)
        p.stop()
        return view

    assert asyncio.run(play()) == (
        "<p><i>Workflow prompt-doctor</i></p>"
        "<footer>4 agents · 2 running · 1 done · 1 failed<br>"
        "• review:2 · Grep · 42s<br>• review:4 · 42s<br><s>• review:3</s></footer>"
        "<footer>Session 4 · m1 low · 42s</footer>"
    )


def test_a_workflow_block_names_itself_under_a_thought_and_lists_eight_agents():
    async def play() -> str:
        p, _ = _progress()
        _workflow(p, [_agent(i, "running") for i in range(1, 12)])
        p.add({"type": "thinking", "agent": None, "text": "Waiting for the reviewers."})
        view = p._live(0.0)
        p.stop()
        return view

    view = asyncio.run(play())
    assert "<p><i>Waiting for the reviewers.</i></p><footer>Workflow prompt-doctor · 11 agents · 11 running<br>" in view
    assert view.count("• review:") == 8 and "• review:8<br>+3 more</footer>" in view


def test_an_answer_given_while_a_workflow_runs_is_sent_at_once_and_the_view_starts_over(monkeypatch):
    monkeypatch.setattr(progress, "MESSAGE_INTERVAL", 0.01)
    early: list[int] = []

    async def play() -> tuple[list, list[int]]:
        p, calls = _progress()
        _use(p, "r1", "Read", {"file_path": "/x/notes.md"})
        _workflow(p, [_agent(1, "running", "Read")])
        p.add({"type": "text", "agent": None, "text": "Started."})
        await asyncio.sleep(0.05)
        p.answer("Started.", reply_to=7, sent=early.append)
        await asyncio.sleep(0.05)
        p.add(_task("done", status="completed"))
        p.add({"type": "text", "agent": None, "text": "All good."})
        return calls, await p.finish("All good.", interrupted=False)

    calls, final = asyncio.run(play())
    kinds = [type(m) for m in calls]
    assert kinds == [SendRichMessage, SendRichMessage, DeleteMessage, SendRichMessage, SendRichMessage, DeleteMessage]
    first_view, answer, _, second_view, last, _ = calls
    assert "• Read notes.md" in first_view.rich_message.html
    # The answer replies as asked and carries the trail up to it: the file read and the workflow still running.
    assert answer.rich_message.markdown.startswith("Started.\n\n<details>") and answer.reply_parameters.message_id == 7
    assert "• Read notes.md" in answer.rich_message.markdown and "• Workflow prompt-doctor · 1 agent" in answer.rich_message.markdown
    assert early == [2] and calls[2].message_id == 1
    # The view under the answer is a new message, and shows only what still runs.
    assert second_view.rich_message.html.startswith("<p><i>Workflow prompt-doctor</i></p><footer>1 agent · 1 running<br>• review:1 · Read")
    assert "notes.md" not in second_view.rich_message.html
    # The last answer has the trail of what came after the first.
    assert last.rich_message.markdown.startswith("All good.\n\n<details>") and last.reply_parameters is None
    assert "notes.md" not in last.rich_message.markdown and "• Workflow prompt-doctor · 1 agent" in last.rich_message.markdown
    assert final == [5] and calls[5].message_id == 4


def test_an_answer_the_writer_did_not_send_goes_out_before_the_last_one():
    async def play() -> tuple[list, list[int], list[int]]:
        p, calls = _progress()
        early: list[int] = []
        _workflow(p, [_agent(1, "running")])
        # The turn ends before the writer has run once.
        p.answer("Started.", reply_to=None, sent=early.append)
        p.add(_task("done", status="completed"))
        return calls, early, await p.finish("All good.", interrupted=False)

    calls, early, final = asyncio.run(play())
    assert [m.rich_message.markdown.split("\n")[0] for m in calls] == ["Started.", "All good."]
    assert (early, final) == ([1], [2])


def test_bash_prefers_description_over_command():
    async def play() -> tuple[list[str], list[str]]:
        p1, _ = _progress()
        _use(p1, "b1", "Bash", {"command": "git status -s && git diff", "description": "Check git status"})
        _use(p1, "b2", "Bash", {"command": "uname -a"})
        rows1 = p1._rows(list(p1._entries), 0.0).removeprefix("<footer>").removesuffix("</footer>").split("<br>")
        p1.stop()

        p2, _ = _progress()
        _use(p2, "b1", "Bash", {"command": "git status -s && git diff", "description": "Check git status"})
        rows2 = p2._rows(list(p2._entries), 0.0).removeprefix("<footer>").removesuffix("</footer>").split("<br>")
        p2.stop()
        return rows1, rows2

    rows1, rows2 = asyncio.run(play())
    assert rows1 == ["• Bash (2x) uname -a"]
    assert rows2 == ["• Bash Check git status"]
