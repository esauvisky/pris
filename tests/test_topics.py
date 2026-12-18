import asyncio
import json
import time
import types
import uuid

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import CreateForumTopic, DeleteForumTopic, SendMessage, SendRichMessage, SetMySettings

from pris.channels import cron
from pris.channels.telegram import bot as tg_bot
from pris.channels.telegram import format as tg_format
from pris.channels.telegram import topics
from pris.channels.telegram.progress import Progress
from pris.core import db, runtime
from pris.core.config import CONFIG_PATH, load_config


@pytest.fixture(autouse=True)
def pristine_config():
    before = CONFIG_PATH.read_text(encoding="utf-8")
    yield
    CONFIG_PATH.write_text(before, encoding="utf-8")


def _serve(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_telegram_topics_config_roundtrip_and_validation(admin_client):
    view = admin_client.get("/api/admin/config").json()["telegram"]
    assert view["enabled"] is True and view["topics"] is True and view["stale_topic_days"] == 7

    saved = admin_client.put("/api/admin/config", json={"telegram": view | {"topics": False, "stale_topic_days": None}})
    assert saved.status_code == 200
    assert saved.json()["telegram"]["topics"] is False and saved.json()["telegram"]["stale_topic_days"] is None
    assert load_config().telegram.topics is False and load_config().telegram.stale_topic_days is None

    saved = admin_client.put("/api/admin/config", json={"telegram": view | {"topics": True, "stale_topic_days": 14}})
    assert saved.status_code == 200 and load_config().telegram.stale_topic_days == 14

    for bad in (
        view | {"topics": "yes"},
        view | {"stale_topic_days": 0},
        view | {"stale_topic_days": -3},
        view | {"stale_topic_days": True},
        view | {"stale_topic_days": 2.5},
    ):
        assert admin_client.put("/api/admin/config", json={"telegram": bad}).status_code == 400, bad


def test_setup_bot_commands_syncs_topics_setting():
    calls = []

    class FakeBot:
        async def set_my_commands(self, cmds):
            calls.append(("commands", cmds))

        async def __call__(self, method):
            calls.append(method)
            return True

    asyncio.run(tg_bot.setup_bot_commands(FakeBot(), load_config()))
    settings = [c for c in calls if isinstance(c, SetMySettings)]
    assert len(settings) == 1
    assert settings[0].has_topics_enabled is True and settings[0].allows_users_to_create_topics is False


def test_progress_hides_session_number_when_none():
    calls = []

    async def fake_bot(method):
        calls.append(method)
        return types.SimpleNamespace(message_id=len(calls))

    async def play():
        p = Progress(fake_bot, 111, 77, load_config(), model="m1", effort="high", session_number=None, new_session=True)
        live = p._live(p._started)
        p.add({"type": "tool_use", "agent": None, "id": "t1", "name": "Read", "input": {"file_path": "/a/b.md"}})
        p.add({"type": "tool_result", "tool_use_id": "t1", "is_error": False})
        await p.finish("done", interrupted=False)
        return live

    live = asyncio.run(play())
    assert "<footer>m1 high · 1s</footer>" in live and "Session" not in live
    answers = [m for m in calls if isinstance(m, SendRichMessage) and m.rich_message.markdown is not None]
    assert len(answers) == 1
    assert answers[0].message_thread_id == 77
    assert "<summary><sup>m1 high<br>1 step · " in answers[0].rich_message.markdown
    assert "Session" not in answers[0].rich_message.markdown


def test_generate_topic_title_calls_subagent_model_and_scrubs_secrets(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "thinking", "thinking": "short title"},
                    {"type": "text", "text": '"Pool Chlorine Schedule."\nextra line'},
                ]
            },
        )

    _serve(monkeypatch, handler)
    cfg = load_config()
    title = asyncio.run(topics.generate_topic_title(cfg, f"check pool chlorine with key {cfg.llm.api_key}"))
    assert title == "Pool Chlorine Schedule"
    assert len(seen) == 1 and str(seen[0].url) == f"{cfg.llm.base_url}/v1/messages"
    body = json.loads(seen[0].content)
    assert body["model"] == cfg.agents["chat"].subagent.model
    assert cfg.llm.api_key not in body["messages"][0]["content"]


def _tg_cfg(cfg):
    tg = types.SimpleNamespace(
        bot_token="123456:TESTTOKEN",
        home_channel=cfg.telegram.home_channel,
        topics=cfg.telegram.topics,
        stale_topic_days=cfg.telegram.stale_topic_days,
    )
    return types.SimpleNamespace(**{**cfg.__dict__, "telegram": tg, "decision": None})


def _fakes(monkeypatch, bot, *, titles):
    """Fakes Telegram, the title model and the turn runtime; returns the lists the fakes fill."""
    rec = types.SimpleNamespace(created=[], sent=[], started=[], delivered=[], titled=[])
    next_tid = iter(range(9100, 9200))
    title_iter = iter(titles)

    async def fake_send_api(_bot, method):
        if isinstance(method, CreateForumTopic):
            tid = next(next_tid)
            rec.created.append((method.chat_id, method.name, tid))
            return types.SimpleNamespace(message_thread_id=tid, name=method.name)
        rec.sent.append(method)
        return types.SimpleNamespace(message_id=1000 + len(rec.sent))

    async def fake_start_or_steer(cur_cfg, cid, *, source, actor, prompt, images, user_event, model, effort, title=None, abliterated=False):
        if db.get_conversation(cid) is None:
            db.create_conversation(cid, source, actor.user_id, (user_event["text"] if title is None else title)[:120], "m")
        else:
            db.touch_conversation(cid, "m")
        db.append_event(cid, user_event)
        rec.started.append((cid, title, model))
        return runtime.Started(cid, 0, False, {}, "m", "high")

    async def fake_deliver(b, cur_cfg, chat_id, topic_id, started, *, reply_to, session_number, new_session, switched_session):
        rec.delivered.append((chat_id, topic_id, started.conversation_id, session_number))

    async def fake_gen_title(cur_cfg, message):
        rec.titled.append(message)
        return next(title_iter)

    monkeypatch.setattr(bot, "me", lambda: asyncio.sleep(0, result=types.SimpleNamespace(username="pris_test_bot")))
    monkeypatch.setattr(tg_bot, "send_api", fake_send_api)
    monkeypatch.setattr(tg_format, "send_api", fake_send_api)
    monkeypatch.setattr(tg_bot, "generate_topic_title", fake_gen_title)
    monkeypatch.setattr(tg_bot, "start_or_steer", fake_start_or_steer)
    monkeypatch.setattr(tg_bot, "deliver_turn_to_chat", fake_deliver)
    return rec


def _tg_msg(uid: int, **kw):
    defaults = dict(
        message_id=100,
        text=None,
        caption=None,
        photo=None,
        voice=None,
        audio=None,
        document=None,
        quote=None,
        reply_to_message=None,
        forum_topic_edited=None,
        from_user=types.SimpleNamespace(id=uid),
        chat=types.SimpleNamespace(id=uid, type="private"),
        is_topic_message=False,
        message_thread_id=None,
    )
    defaults.update(kw)
    m = types.SimpleNamespace(**defaults)
    m.answer = lambda text, **k: SendMessage(chat_id=uid, text=text)
    return m


def test_a_message_in_all_opens_a_named_topic_and_topics_keep_their_session(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Pool Pump Noise", "Garage Door"])
    handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
    uid = int(admin.telegram_id)
    # The "All" view's /model override is one-shot: the next topic takes it for good, then All is back on defaults.
    db.set_chat_state(str(uid), model="override-x")

    async def play():
        # 1. Typed in "All": the bot creates a topic named by the model, links it there, and runs the turn in it.
        await handlers["handle_message"](_tg_msg(uid, message_id=11, text="the pool pump is humming loudly"))
        assert rec.titled == ["the pool pump is humming loudly"]
        assert rec.created == [(uid, "Pool Pump Noise", 9100)]
        link = rec.sent[0]
        assert link.message_thread_id is None and link.reply_parameters.message_id == 11
        assert "https://t.me/pris_test_bot/9100" in link.text and "Pool Pump Noise" in link.text
        cid1, title, model = rec.started[0]
        assert title == "Pool Pump Noise" and model == "override-x"
        assert rec.delivered[0][:3] == (uid, 9100, cid1)
        topic_state = db.get_chat_state(f"{uid}:9100")
        assert topic_state["active_conversation_id"] == cid1 and topic_state["model"] == "override-x"
        assert db.get_chat_state(str(uid))["model"] is None
        assert db.get_telegram_topic(uid, 9100)["name"] == "Pool Pump Noise"
        # The opening message is recorded under the topic, so a restart or an edit of it goes there.
        assert db.telegram_message_conversation(f"{uid}:9100", 11) == cid1
        assert db.telegram_message_conversation(str(uid), 11) is None
        assert db.telegram_message_owner(uid, 11) == (f"{uid}:9100", cid1)

        # 2. Inside the topic, 48 h later: the same session, no new topic, no new title.
        db._conn.execute("UPDATE conversations SET last_activity_at = ? WHERE id = ?", (time.time() - 48 * 3600, cid1))
        await handlers["handle_message"](_tg_msg(uid, message_id=12, text="still noisy", is_topic_message=True, message_thread_id=9100))
        assert rec.started[1][0] == cid1 and len(rec.created) == 1 and len(rec.titled) == 1
        assert rec.started[1][2] == "override-x"

        # 3. Another message in "All" opens a second topic, never the first one's session.
        await handlers["handle_message"](_tg_msg(uid, message_id=13, text="close the garage"))
        assert rec.created[1] == (uid, "Garage Door", 9101)
        assert rec.started[2][0] != cid1 and rec.started[2][2] is None

        # 4. A group forum rename (service message) syncs to the topic and its conversation.
        await handlers["handle_topic_edited"](
            _tg_msg(uid, message_id=14, is_topic_message=True, message_thread_id=9100,
                    forum_topic_edited=types.SimpleNamespace(name="Pool Pump Fix"))
        )
        assert db.get_telegram_topic(uid, 9100)["name"] == "Pool Pump Fix"
        assert db.get_conversation(cid1)["title"] == "Pool Pump Fix"

    asyncio.run(play())


def test_non_topic_chats_keep_the_idle_reset(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    cfg.telegram.topics = False
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=[])
    handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_message")
    uid = int(admin.telegram_id)
    db.set_chat_state(str(uid), clear_conversation=True)

    async def play():
        await handler(_tg_msg(uid, message_id=20, text="hello"))
        first = rec.started[0][0]
        db._conn.execute("UPDATE conversations SET last_activity_at = ? WHERE id = ?", (time.time() - 48 * 3600, first))
        await handler(_tg_msg(uid, message_id=21, text="next day"))
        assert rec.started[1][0] != first and not rec.created

    asyncio.run(play())


def test_new_command_creates_a_named_topic_and_bare_new_explains(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Router DNS Check"])
    cmd_handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_command")
    uid = int(admin.telegram_id)

    async def play():
        # 1. Bare /new creates nothing: the user is told how to start a topic.
        await cmd_handler(_tg_msg(uid, message_id=300, text="/new"))
        assert not rec.created and not rec.delivered and "start a topic" in rec.sent[0].text

        # 2. /new <prompt> generates a title, creates the topic, links it, and runs the turn inside it.
        await cmd_handler(_tg_msg(uid, message_id=301, text='/new "why is DNS slow on mikrotik"'))
        assert rec.created == [(uid, "Router DNS Check", 9100)]
        assert "https://t.me/pris_test_bot/9100" in rec.sent[1].text
        chat_id, topic_id, cid, _ = rec.delivered[0]
        assert (chat_id, topic_id) == (uid, 9100)
        assert db.get_conversation(cid)["title"] == "Router DNS Check"

    asyncio.run(play())


def test_cleanup_stale_topics_deletes_only_old_idle_and_keeps_transcripts(admin, fake_run, monkeypatch):
    cfg = load_config()
    uid = int(admin.telegram_id)
    old_ts = time.time() - 10 * 86400

    # Stale idle topic -> should be deleted.
    db.upsert_telegram_topic(uid, 601, name="Old Topic")
    cid_old = str(uuid.uuid4())
    db.create_conversation(cid_old, "telegram", admin.id, "Old Topic", "m")
    db.append_event(cid_old, {"type": "user", "text": "remember this fact", "images": [], "files": [], "at": old_ts})
    db.set_chat_state(f"{uid}:601", active_conversation_id=cid_old)
    db._conn.execute("UPDATE telegram_topics SET last_activity_at = ? WHERE chat_id = ? AND topic_id = ?", (old_ts, uid, 601))

    # Recent topic -> stays.
    db.upsert_telegram_topic(uid, 602, name="Fresh Topic")

    # Stale topic with running turn -> skipped.
    db.upsert_telegram_topic(uid, 603, name="Running Topic")
    cid_run, run_obj = fake_run("telegram")
    run_obj.turn.failed = None
    db.set_chat_state(f"{uid}:603", active_conversation_id=cid_run)
    db._conn.execute("UPDATE telegram_topics SET last_activity_at = ? WHERE chat_id = ? AND topic_id = ?", (old_ts, uid, 603))

    # Stale topic already manually deleted on Telegram -> marked deleted in DB.
    db.upsert_telegram_topic(uid, 604, name="Gone Topic")
    db._conn.execute("UPDATE telegram_topics SET last_activity_at = ? WHERE chat_id = ? AND topic_id = ?", (old_ts, uid, 604))

    # Stale group forum topic -> left alone: the sweep is for the bot's DM topics.
    db.upsert_telegram_topic(-1001234567890, 605, name="Group Topic")
    db._conn.execute("UPDATE telegram_topics SET last_activity_at = ? WHERE chat_id = ? AND topic_id = ?", (old_ts, -1001234567890, 605))

    deleted_calls = []

    async def fake_send_api(_bot, method):
        assert isinstance(method, DeleteForumTopic)
        deleted_calls.append((method.chat_id, method.message_thread_id))
        if method.message_thread_id == 604:
            raise TelegramBadRequest(method=method, message="Bad Request: message thread not found")
        return True

    monkeypatch.setattr(topics, "send_api", fake_send_api)
    count = asyncio.run(topics.cleanup_stale_topics(None, cfg))
    assert count == 1
    assert deleted_calls == [(uid, 601), (uid, 604)]
    assert db.get_telegram_topic(uid, 601)["deleted_at"] is not None
    assert db.get_telegram_topic(-1001234567890, 605)["deleted_at"] is None
    assert db.get_chat_state(f"{uid}:601")["active_conversation_id"] is None
    assert db.get_telegram_topic(uid, 602)["deleted_at"] is None
    assert db.get_telegram_topic(uid, 603)["deleted_at"] is None
    assert db.get_telegram_topic(uid, 604)["deleted_at"] is not None
    # Transcripts stay in SQLite for history and search.
    assert db.get_conversation(cid_old) is not None and len(db.conversation_events(cid_old)) == 1


def test_long_lived_topic_conversation_still_feeds_nightly_reflection(admin):
    cfg = load_config()
    # Isolated future window so earlier tests' synthetic events without "at" are excluded.
    day_end = time.time() + 10 * 86400
    three_days_earlier = day_end - 3 * 86400
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "telegram", admin.id, "Persistent Topic", "m")
    db.append_event(
        cid,
        {"type": "user", "text": "old turn from 3 days ago", "images": [], "files": [], "at": three_days_earlier},
    )
    db.append_event(cid, {"type": "text", "agent": None, "text": "old reply"})
    db.append_event(
        cid,
        {"type": "user", "text": "new lesson learned today", "images": [], "files": [], "at": day_end - 60},
    )
    db.append_event(cid, {"type": "text", "agent": None, "text": "got it"})
    db._conn.execute(
        "UPDATE conversations SET created_at = ?, last_activity_at = ? WHERE id = ?",
        (three_days_earlier, day_end - 60, cid),
    )

    md, count = cron.format_day_transcripts(cfg, day_end - 86400, day_end)
    assert count == 1
    assert "Persistent Topic" in md
    assert "new lesson learned today" in md
    assert "old turn from 3 days ago" not in md
