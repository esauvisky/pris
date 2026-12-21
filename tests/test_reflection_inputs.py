"""What nightly reflection is given to read: the day's transcripts (cron.format_day_transcripts) and the open
topics (cron.topics_to_review). Each test uses its own window in the future, so conversations of other tests
fall outside it."""
import asyncio
import itertools
import time
import uuid

import pytest

from pris.channels import cron
from pris.core import db, users
from pris.core.config import CONFIG_PATH, SKILL_EVAL_CHANNEL, load_config, save_config

_windows = itertools.count(1)


@pytest.fixture
def window():
    """(start, end) of a fresh 24-hour window far in the future."""
    end = time.time() + (100 + 3 * next(_windows)) * 86400
    return end - 86400, end


@pytest.fixture(autouse=True)
def pristine_config():
    before = CONFIG_PATH.read_text(encoding="utf-8")
    yield
    CONFIG_PATH.write_text(before, encoding="utf-8")


def conversation(source: str, user_id: str, title: str, turns: list[tuple[float, list[dict]]]) -> str:
    """A conversation whose turns are (user message time, events after the user message)."""
    cid = str(uuid.uuid4())
    db.create_conversation(cid, source, user_id, title, "m")
    for i, (at, events) in enumerate(turns):
        db.append_event(cid, {"type": "user", "text": f"{title} message {i}", "images": [], "files": [], "at": at})
        for ev in events:
            db.append_event(cid, ev)
    first, last = turns[0][0], turns[-1][0]
    db._conn.execute("UPDATE conversations SET created_at = ?, last_activity_at = ? WHERE id = ?", (first, last, cid))
    return cid


def answer(text: str) -> dict:
    return {"type": "text", "agent": None, "text": text}


def test_only_the_windows_turns_of_household_conversations_are_read(admin, window):
    start, end = window
    old_and_new = conversation("telegram", admin.id, "Mixed", [(start - 3600, [answer("old reply")]), (start + 60, [answer("new reply")])])
    outside = conversation("web", admin.id, "Yesterday only", [(start - 7200, [answer("too old")])])
    reflect = conversation("reflect", "reflect", "reflection", [(start + 120, [answer("reflection summary")])])
    evals = conversation(SKILL_EVAL_CHANNEL, SKILL_EVAL_CHANNEL, "skill eval x", [(start + 180, [answer("test run")])])
    cron_job = conversation("cron", "cron", "Daily job", [(end - 60, [answer("job output")])])

    md, count = cron.format_day_transcripts(load_config(), start, end)
    assert count == 2
    assert old_and_new in md and "new reply" in md and "old reply" not in md and "Mixed message 0" not in md
    assert cron_job in md and "job output" in md
    for cid in (outside, reflect, evals):
        assert cid not in md


def test_headers_name_the_speaker_and_profile(admin, window):
    start, end = window
    person = conversation("telegram", admin.id, "Person chat", [(start + 60, [answer("hi")])])
    system = conversation("cron", "cron", "System job", [(start + 120, [answer("done")])])
    md, _ = cron.format_day_transcripts(load_config(), start, end)
    profile = users.actor_for_id(admin.id).profile_path
    assert f"## [telegram] {admin.name} - Person chat ({person}," in md and f"[profile: {profile}]" in md
    assert f"## [cron] cron - System job ({system}," in md and "[profile: none]" in md


def test_a_deleted_account_is_left_out(window):
    start, end = window
    gone = users.create_user(f"Gone{uuid.uuid4().hex[:4]}", is_admin=False, telegram_id=None)
    cid = conversation("telegram", gone.id, "Gone chat", [(start + 60, [answer("hello")])])
    users.delete_user(gone.id, acting_user_id=None)
    md, count = cron.format_day_transcripts(load_config(), start, end)
    assert cid not in md and count == 0


def test_tools_failures_stops_and_secrets_are_shown_as_reflection_needs_them(admin, window):
    start, end = window
    secret = load_config().llm.api_key
    events = [
        {"type": "tool_use", "agent": None, "name": "Bash", "input": {"command": "ls /tmp", "description": "list"}},
        {"type": "tool_result", "is_error": True, "content": "permission denied"},
        {"type": "tool_use", "agent": "worker", "name": "Read", "input": {"file_path": "/etc/hosts"}},
        answer(f"the key is {secret}"),
        {"type": "result", "interrupted": False, "is_error": True, "subtype": "error_max_turns", "errors": ["too many turns"], "result": None},
    ]
    stopped = [{"type": "result", "interrupted": True, "is_error": True, "subtype": "error_during_execution", "errors": [], "result": None}]
    cid = conversation("telegram", admin.id, "Busy chat", [(start + 60, events), (start + 120, stopped)])
    md, _ = cron.format_day_transcripts(load_config(), start, end)
    section = md.split(cid, 1)[1]
    assert "- Tool: `Bash(command=ls /tmp, description=list)`" in section
    assert "- Tool: `[subagent] Read(file_path=/etc/hosts)`" in section
    assert "- Tool error: permission denied" in section
    assert "- Turn failed: too many turns" in section
    assert section.index("Busy chat message 1") < section.index("- Turn stopped before it finished")
    assert secret not in md


def test_topics_show_the_newest_messages_in_order_with_stops(admin, tmp_path):
    raw = load_config().raw
    raw["channels"]["reflect"]["close_topic_probability"] = None
    save_config(raw)
    chat_id, topic_id = 111, int(uuid.uuid4().int % 1_000_000_000)
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "telegram", admin.id, "Long topic", "m")
    for i in range(25):
        db.append_event(cid, {"type": "user", "text": f"question {i}", "images": [], "files": [], "at": time.time()})
        db.append_event(cid, answer(f"reply {i}"))
    db.append_event(cid, {"type": "user", "text": "do it by the 30th", "images": [], "files": [], "at": time.time()})
    db.append_event(cid, {"type": "result", "interrupted": True, "is_error": True, "subtype": "error_during_execution", "errors": [], "result": None})
    db.upsert_telegram_topic(chat_id, topic_id, name="Long topic")
    db.set_chat_state(f"{chat_id}:{topic_id}", active_conversation_id=cid)

    asyncio.run(cron.topics_to_review(load_config(), tmp_path))
    section = (tmp_path / "topics.md").read_text(encoding="utf-8").split(f"({cid})", 1)[1].split("\n## ", 1)[0]
    lines = [line for line in section.splitlines()[1:] if line]
    assert len(lines) == cron.TOPIC_MESSAGES
    assert lines[-2:] == ["user: do it by the 30th", "harness: turn stopped before it finished"]
    assert "question 24" in section and "question 10" not in section
    db.mark_telegram_topic_deleted(chat_id, topic_id)
