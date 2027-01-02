import asyncio
import dataclasses
import itertools
import json
import time
import types
import uuid
from pathlib import Path

import httpx
import pytest
from aiogram.methods import (
    CreateForumTopic,
    DeleteMessages,
    ForwardMessages,
    SendMessage,
    SendRichMessage,
    SendRichMessageDraft,
    SetMessageReaction,
    SetMySettings,
)

from pris.channels import cron
from pris.channels.telegram import bot as tg_bot
from pris.channels.telegram import format as tg_format
from pris.channels.telegram import topics
from pris.channels.telegram.progress import Progress
from pris.core import db, restart, runtime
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
    assert view["enabled"] is True and view["topics"] is True

    saved = admin_client.put("/api/admin/config", json={"telegram": view | {"topics": False}})
    assert saved.status_code == 200
    assert saved.json()["telegram"]["topics"] is False
    assert load_config().telegram.topics is False

    saved = admin_client.put("/api/admin/config", json={"telegram": view | {"topics": True}})
    assert saved.status_code == 200 and load_config().telegram.topics is True

    assert admin_client.put("/api/admin/config", json={"telegram": view | {"topics": "yes"}}).status_code == 400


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
    assert body["model"] == cfg.models[cfg.channels["telegram"].subagent.role].model
    assert cfg.llm.api_key not in body["messages"][0]["content"]


def _tg_cfg(cfg):
    tg = types.SimpleNamespace(
        bot_token="123456:TESTTOKEN",
        home_channel=cfg.telegram.home_channel,
        topics=cfg.telegram.topics,
    )
    # No decision model, so no channel option asks one.
    channels = {name: dataclasses.replace(ch, efforts=None) for name, ch in cfg.channels.items()}
    return types.SimpleNamespace(**{**cfg.__dict__, "telegram": tg, "decision": None, "channels": channels})


# Topic ids handed out by the fake CreateForumTopic: unique across tests, which share one database.
_topic_ids = itertools.count(9100)
# Ids of the messages the fake ForwardMessages makes.
_forwarded_ids = itertools.count(70000)


def _fakes(monkeypatch, bot, *, titles):
    """Fakes Telegram, the title model and the turn runtime; returns the lists the fakes fill."""
    rec = types.SimpleNamespace(created=[], sent=[], started=[], delivered=[], titled=[], images=[], forwarded=[], deleted=[], order=[])
    title_iter = iter(titles)

    async def fake_send_api(_bot, method):
        rec.order.append(type(method).__name__)
        if isinstance(method, ForwardMessages):
            ids = [next(_forwarded_ids) for _ in method.message_ids]
            rec.forwarded.append((method.message_thread_id, method.message_ids, ids))
            return [types.SimpleNamespace(message_id=i) for i in ids]
        if isinstance(method, DeleteMessages):
            rec.deleted.append(method.message_ids)
            return True
        if isinstance(method, (SetMessageReaction, SendRichMessageDraft)):
            return True
        if isinstance(method, CreateForumTopic):
            tid = next(_topic_ids)
            rec.created.append((method.chat_id, method.name, tid))
            return types.SimpleNamespace(message_thread_id=tid, name=method.name)
        rec.sent.append(method)
        return types.SimpleNamespace(message_id=1000 + len(rec.sent))

    async def fake_start_or_steer(cur_cfg, cid, *, source, actor, own_chat, prompt, images, user_event, model, effort, title=None):
        if db.get_conversation(cid) is None:
            db.create_conversation(cid, source, actor.user_id, (user_event["text"] if title is None else title)[:120], "m")
        else:
            db.touch_conversation(cid, "m")
        db.append_event(cid, user_event)
        rec.started.append((cid, title, model))
        rec.images.append(images)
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
        video=None,
        video_note=None,
        quote=None,
        reply_to_message=None,
        forum_topic_edited=None,
        from_user=types.SimpleNamespace(id=uid),
        chat=types.SimpleNamespace(id=uid, type="private"),
        is_topic_message=False,
        message_thread_id=None,
        media_group_id=None,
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
        # 1. Typed in "All": the bot reacts to it, moves it to a topic named by the model, and runs the turn there.
        await handlers["handle_message"](_tg_msg(uid, message_id=11, text="the pool pump is humming loudly"))
        assert rec.titled == ["the pool pump is humming loudly"]
        tid = rec.created[0][2]
        assert rec.created == [(uid, "Pool Pump Noise", tid)]
        assert rec.order == ["SetMessageReaction", "CreateForumTopic", "ForwardMessages", "DeleteMessages"]
        ((into, originals, (copy,)),) = rec.forwarded
        assert (into, originals) == (tid, [11]) and rec.deleted == [[11]] and not rec.sent
        cid1, title, model = rec.started[0]
        assert title == "Pool Pump Noise" and model == "override-x"
        assert rec.delivered[0][:3] == (uid, tid, cid1)
        topic_state = db.get_chat_state(f"{uid}:{tid}")
        assert topic_state["active_conversation_id"] == cid1 and topic_state["model"] == "override-x"
        assert db.get_chat_state(str(uid))["model"] is None
        assert db.get_telegram_topic(uid, tid)["name"] == "Pool Pump Noise"
        # The forwarded message is the topic's: a reply to it goes to its session.
        assert db.telegram_message_conversation(f"{uid}:{tid}", copy) == cid1
        (ev,) = [ev for ev in db.conversation_events(cid1) if ev["type"] == "user"]
        assert ev["tg_message_id"] == copy

        # 2. Inside the topic, 48 h later: the same session, no new topic, no new title.
        db._conn.execute("UPDATE conversations SET last_activity_at = ? WHERE id = ?", (time.time() - 48 * 3600, cid1))
        await handlers["handle_message"](_tg_msg(uid, message_id=12, text="still noisy", is_topic_message=True, message_thread_id=tid))
        assert rec.started[1][0] == cid1 and len(rec.created) == 1 and len(rec.titled) == 1
        assert rec.started[1][2] == "override-x"

        # 3. Another message in "All" opens a second topic, never the first one's session.
        await handlers["handle_message"](_tg_msg(uid, message_id=13, text="close the garage"))
        assert rec.created[1] == (uid, "Garage Door", tid + 1)
        assert rec.started[2][0] != cid1 and rec.started[2][2] is None

        # 4. A group forum rename (service message) syncs to the topic and its conversation.
        await handlers["handle_topic_edited"](
            _tg_msg(uid, message_id=14, is_topic_message=True, message_thread_id=tid,
                    forum_topic_edited=types.SimpleNamespace(name="Pool Pump Fix"))
        )
        assert db.get_telegram_topic(uid, tid)["name"] == "Pool Pump Fix"
        assert db.get_conversation(cid1)["title"] == "Pool Pump Fix"

    asyncio.run(play())


def test_an_album_opens_one_topic_with_its_caption(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Pool Pump Photos"])
    handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_message")
    uid = int(admin.telegram_id)
    monkeypatch.setattr(tg_bot, "MEDIA_GROUP_DELAY_SECONDS", 0.01)

    async def fake_download(media, destination):
        Path(destination).write_bytes(b"\xff\xd8\xff")

    monkeypatch.setattr(bot, "download", fake_download)

    def item(message_id, caption=None):
        return _tg_msg(
            uid,
            message_id=message_id,
            photo=[types.SimpleNamespace(file_id=f"photo-{message_id}")],
            caption=caption,
            media_group_id="album-1",
        )

    async def play():
        await handler(item(61, caption="look at the pool pump"))
        await handler(item(62))
        await handler(item(63))
        await asyncio.sleep(0.05)
        # One topic, one turn, every photo, and the caption on the one item that carries it.
        assert rec.created == [(uid, "Pool Pump Photos", rec.created[0][2])] and rec.titled == ["look at the pool pump"]
        (cid, title, _), = rec.started
        assert title == "Pool Pump Photos" and len(rec.images[0]) == 3
        (ev,) = [ev for ev in db.conversation_events(cid) if ev["type"] == "user"]
        assert ev["text"] == "look at the pool pump" and len(ev["images"]) == 3
        tid = rec.created[0][2]
        ((into, originals, copies),) = rec.forwarded
        assert (into, originals) == (tid, [61, 62, 63]) and rec.deleted == [[61, 62, 63]]
        assert ev["tg_message_ids"] == copies
        assert rec.delivered[0][:3] == (uid, tid, cid)
        assert db.telegram_message_conversation(f"{uid}:{tid}", copies[1]) == cid

    asyncio.run(play())


def _video(monkeypatch, bot, rec, *, fails=False):
    async def fake_download(media, destination):
        # Lets the draft go out, as the time a download takes does.
        await asyncio.sleep(0)
        rec.order.append("download")
        if fails:
            raise TimeoutError("download")
        Path(destination).write_bytes(b"clip")

    monkeypatch.setattr(bot, "download", fake_download)
    return types.SimpleNamespace(file_id="v", file_size=10, file_name=None)


def test_a_video_shows_in_its_topic_before_it_is_downloaded(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Plate On Stirrer"])
    monkeypatch.setattr("pris.channels.telegram.progress.send_api", tg_bot.send_api)
    handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_message")
    uid = int(admin.telegram_id)

    asyncio.run(handler(_tg_msg(uid, message_id=71, video=_video(monkeypatch, bot, rec))))
    assert rec.order == [
        "SetMessageReaction", "CreateForumTopic", "ForwardMessages", "SendRichMessageDraft", "download", "DeleteMessages",
    ]
    assert len(rec.started) == 1


def test_messages_in_all_do_not_wait_for_each_others_files(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Slow Video", "Garage Door"])
    monkeypatch.setattr("pris.channels.telegram.progress.send_api", tg_bot.send_api)
    handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_message")
    uid = int(admin.telegram_id)
    db.set_chat_state(str(uid), model="override-z")

    async def play():
        downloading, arrived = asyncio.Event(), asyncio.Event()

        async def slow_download(media, destination):
            downloading.set()
            await arrived.wait()
            Path(destination).write_bytes(b"clip")

        monkeypatch.setattr(bot, "download", slow_download)
        video = types.SimpleNamespace(file_id="v", file_size=10, file_name=None)
        first = asyncio.create_task(handler(_tg_msg(uid, message_id=81, video=video)))
        await downloading.wait()
        tid = rec.created[0][2]

        # Another message in All runs at once, on the defaults: the first took the one-shot override.
        await asyncio.wait_for(handler(_tg_msg(uid, message_id=82, text="close the garage")), timeout=2)
        assert [(title, model) for _, title, model in rec.started] == [("Garage Door", None)]

        # One typed in the topic that waits for the video joins its conversation, after it.
        typed = asyncio.create_task(
            handler(_tg_msg(uid, message_id=83, text="what is this?", is_topic_message=True, message_thread_id=tid))
        )
        await asyncio.sleep(0.05)
        assert len(rec.started) == 1
        arrived.set()
        await asyncio.wait_for(asyncio.gather(first, typed), timeout=2)
        (cid, title, model), (joined, _, joined_model) = rec.started[1:]
        assert title == "Slow Video" and joined == cid and model == joined_model == "override-z"

    asyncio.run(play())


def test_a_failed_download_keeps_the_original_message(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Plate On Stirrer"])
    monkeypatch.setattr("pris.channels.telegram.progress.send_api", tg_bot.send_api)
    handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_message")
    uid = int(admin.telegram_id)

    with pytest.raises(TimeoutError):
        asyncio.run(handler(_tg_msg(uid, message_id=72, video=_video(monkeypatch, bot, rec, fails=True))))
    assert not rec.deleted and not rec.started


def test_a_voice_note_names_its_topic_and_its_transcript_goes_there(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    cfg.speech = types.SimpleNamespace(groq_api_key="k")
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Garage Door"])
    handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_message")
    uid = int(admin.telegram_id)
    voice = _video(monkeypatch, bot, rec)

    async def fake_transcribe(cur_cfg, path):
        return "close the garage"

    monkeypatch.setattr(tg_bot, "transcribe_groq", fake_transcribe)
    asyncio.run(handler(_tg_msg(uid, message_id=73, voice=voice)))
    assert rec.titled == ["close the garage"]
    assert rec.order == [
        "SetMessageReaction", "download", "CreateForumTopic", "ForwardMessages", "SendMessage", "DeleteMessages",
    ]
    (echo,) = rec.sent
    ((tid, _, (copy,)),) = rec.forwarded
    assert echo.text == "close the garage"
    assert (echo.message_thread_id, echo.reply_parameters.message_id) == (tid, copy)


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


def test_editing_a_message_in_a_topic_reruns_it_in_the_topic(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Pool Pump Check"])
    handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_message")
    edited = dp.edited_message.handlers[0].callback
    uid = int(admin.telegram_id)
    db.set_chat_state(str(uid), model="override-y")

    async def play():
        await handler(_tg_msg(uid, message_id=41, text="check the pool pump"))
        tid = rec.created[0][2]
        cid = rec.started[0][0]
        all_state = db.get_chat_state(str(uid))
        in_topic = {"message_id": 42, "is_topic_message": True, "message_thread_id": tid}
        await handler(_tg_msg(uid, text="check the pool", **in_topic))

        await edited(_tg_msg(uid, text="check the garage", **in_topic))
        # Rerun in the topic, on the topic's override; All's state is left as it was.
        assert rec.started[2] == (cid, None, "override-y")
        assert rec.delivered[2][:3] == (uid, tid, cid)
        assert db.get_chat_state(str(uid)) == all_state
        assert db.get_chat_state(f"{uid}:{tid}")["active_conversation_id"] == cid
        assert [ev["text"] for ev in db.conversation_events(cid) if ev["type"] == "user"] == ["check the pool pump", "check the garage"]
        assert db.get_conversation(cid)["title"] == "Pool Pump Check"

    asyncio.run(play())


def test_new_command_creates_a_named_topic_and_bare_new_explains(admin, monkeypatch, tmp_path):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = _fakes(monkeypatch, bot, titles=["Router DNS Check", "VPN Check"])
    cmd_handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_command")
    uid = int(admin.telegram_id)

    async def play():
        # 1. Bare /new creates nothing: the user is told how to start a topic.
        await cmd_handler(_tg_msg(uid, message_id=300, text="/new"))
        assert not rec.created and not rec.delivered and "start a topic" in rec.sent[0].text

        # 2. /new <prompt> generates a title, creates the topic, moves the command there, and runs the turn inside it.
        await cmd_handler(_tg_msg(uid, message_id=301, text='/new "why is DNS slow on mikrotik"'))
        tid = rec.created[0][2]
        assert rec.created == [(uid, "Router DNS Check", tid)]
        assert rec.forwarded[0][:2] == (tid, [301]) and rec.deleted == [[301]] and len(rec.sent) == 1
        chat_id, topic_id, cid, _ = rec.delivered[0]
        assert (chat_id, topic_id) == (uid, tid)
        assert db.get_conversation(cid)["title"] == "Router DNS Check"
        # No message of the turn is recorded yet (the fake delivery sends none), as during its first turn: a
        # restart it asks for still continues in its topic.
        req = restart.request_restart(
            requested_by="probe", conversation_id=cid, continue_prompt="go on", path=tmp_path / "restart.json"
        )
        assert req.telegram_chat_key == f"{uid}:{tid}"

        # 3. Typed inside a topic, the command stays there and gets a link to the new one.
        await cmd_handler(_tg_msg(uid, message_id=302, text="/new check the vpn", is_topic_message=True, message_thread_id=tid))
        new_tid = rec.created[1][2]
        link = rec.sent[1]
        assert (link.message_thread_id, link.reply_parameters.message_id) == (tid, 302)
        assert f"https://t.me/pris_test_bot/{new_tid}" in link.text
        assert rec.forwarded[1][:2] == (new_tid, [302]) and rec.deleted == [[301]]

    asyncio.run(play())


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


def _resume_fakes(monkeypatch, bot, picked: str | None):
    """Like _fakes, plus a delivery that plays the search turn: its resume_session tool records `picked`."""
    rec = _fakes(monkeypatch, bot, titles=[])

    async def fake_deliver(b, cur_cfg, chat_id, topic_id, started, *, reply_to, session_number, new_session, switched_session):
        rec.delivered.append((chat_id, topic_id, started.conversation_id, session_number))
        if picked is not None:
            db.set_resume_pick(started.conversation_id, picked)

    monkeypatch.setattr(tg_bot, "deliver_turn_to_chat", fake_deliver)
    return rec


def test_resume_in_a_plain_chat_switches_it_to_the_picked_session(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    cfg.telegram.topics = False
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    uid = int(admin.telegram_id)
    picked = str(uuid.uuid4())
    db.create_conversation(picked, "web", admin.id, "pool pump", "m")
    rec = _resume_fakes(monkeypatch, bot, picked)
    cmd_handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_command")
    db.set_chat_state(str(uid), clear_conversation=True)

    async def play():
        await cmd_handler(_tg_msg(uid, message_id=500, text="/resume pool"))
        search = rec.started[0][0]
        # The search runs in the chat it was typed in, as a throwaway turn that is not a session of it.
        assert rec.delivered == [(uid, None, search, None)] and db.chat_key_for_conversation(search) is None
        assert db.get_chat_state(str(uid))["active_conversation_id"] == picked
        assert db.chat_key_for_conversation(picked) == str(uid)
        assert rec.sent[-1].text.startswith("resumed session ") and rec.sent[-1].text.endswith(": pool pump")

    asyncio.run(play())


def test_resume_in_topics_mode_opens_the_picked_sessions_topic(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    uid = int(admin.telegram_id)
    picked = str(uuid.uuid4())
    db.create_conversation(picked, "telegram", admin.id, "Garage Door Sensor", "m")
    rec = _resume_fakes(monkeypatch, bot, picked)
    cmd_handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_command")
    all_state = db.get_chat_state(str(uid))

    async def play():
        # Typed in All: All is not refused; a session without a live topic gets one, named after it.
        await cmd_handler(_tg_msg(uid, message_id=510, text="/resume garage"))
        tid = rec.created[0][2]
        assert rec.created == [(uid, "Garage Door Sensor", tid)]
        assert db.get_chat_state(f"{uid}:{tid}")["active_conversation_id"] == picked
        assert db.chat_key_for_conversation(picked) == f"{uid}:{tid}"
        assert f"https://t.me/pris_test_bot/{tid}" in rec.sent[-1].text
        assert db.get_chat_state(str(uid)) == all_state

        # Resumed again: its live topic is linked, no second one is opened.
        await cmd_handler(_tg_msg(uid, message_id=511, text="/resume garage"))
        assert len(rec.created) == 1 and f"https://t.me/pris_test_bot/{tid}" in rec.sent[-1].text

    asyncio.run(play())


def test_resume_without_a_pick_changes_nothing(admin, monkeypatch):
    cfg = _tg_cfg(load_config())
    cfg.telegram.topics = False
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    uid = int(admin.telegram_id)
    rec = _resume_fakes(monkeypatch, bot, None)
    cmd_handler = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "handle_command")
    before = db.get_chat_state(str(uid))

    async def play():
        await cmd_handler(_tg_msg(uid, message_id=520, text="/resume nothing like this"))
        assert len(rec.delivered) == 1 and not rec.sent and not rec.created
        assert db.get_chat_state(str(uid)) == before

    asyncio.run(play())
