import asyncio
import copy
import json
import types
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from aiogram.methods import SendRichMessage

from pris.channels.telegram import bot as telegram_bot
from pris.channels.telegram.progress import Progress
from pris.core import db, decision
from pris.core.config import CONFIG_PATH, SECRET_MASK, load_config, save_config


@pytest.fixture(autouse=True)
def pristine_config():
    before = CONFIG_PATH.read_text(encoding="utf-8")
    yield
    CONFIG_PATH.write_text(before, encoding="utf-8")


def _serve(monkeypatch, handler):
    """Every httpx.AsyncClient made during the test answers from `handler` instead of the network."""
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_config_view_masks_both_tokens(admin_client):
    body = admin_client.get("/api/admin/config").json()
    view = body["decision"]
    assert view["enabled"] and view["access_token"] == SECRET_MASK and view["refresh"]["refresh_token"] == SECRET_MASK
    assert set(view) == {"enabled", "url", "model", "access_token", "refresh"}
    voice = admin_client.get("/api/admin/roles").json()["channels"]["voice"]
    assert voice["new_probability"] == 0.5 and voice["efforts"] == ["low", "medium", "high"]
    assert voice["opener"]["wait_up_to_seconds"] == 30 and voice["opener"]["long_openers"][-1]["up_to_seconds"] is None


def test_config_patch_keeps_masked_tokens_and_validates(admin_client):
    before = load_config().decision
    view = admin_client.get("/api/admin/config").json()["decision"]
    saved = admin_client.put("/api/admin/config", json={"decision": view | {"model": "other"}})
    assert saved.status_code == 200 and saved.json()["decision"]["model"] == "other"
    after = load_config().decision
    assert after.access_token == before.access_token and after.refresh.refresh_token == before.refresh.refresh_token

    for bad in (
        view | {"refresh": view["refresh"] | {"expires_at": "2030-01-01T00:00:00"}},
        {k: v for k, v in view.items() if k != "model"},
    ):
        assert admin_client.put("/api/admin/config", json={"decision": bad}).status_code == 400, bad

    no_refresh = admin_client.put("/api/admin/config", json={"decision": view | {"refresh": None}}).json()["decision"]
    assert no_refresh["refresh"] is None and load_config().decision.refresh is None

    # A channel that still uses the decision model keeps it on.
    assert admin_client.put("/api/admin/config", json={"decision": {"enabled": False}}).status_code == 400
    channels = admin_client.get("/api/admin/roles").json()["channels"]
    plain = {name: {"main": ch["main"], "subagent": ch["subagent"]} for name, ch in channels.items()}
    assert admin_client.put("/api/admin/channels", json={"channels": plain}).status_code == 200
    assert admin_client.put("/api/admin/config", json={"decision": {"enabled": False}}).json()["decision"] == {"enabled": False}
    assert load_config().decision is None
    # Nothing is left for a mask to stand for.
    assert admin_client.put("/api/admin/config", json={"decision": view}).status_code == 400
    # Without the decision section no channel option can be switched on.
    assert admin_client.put("/api/admin/channels", json={"channels": channels}).status_code == 400


def test_channel_options_validate(admin_client):
    channels = admin_client.get("/api/admin/roles").json()["channels"]
    voice = channels["voice"]
    opener = voice["opener"]

    def put(**changed: dict):
        return admin_client.put("/api/admin/channels", json={"channels": channels | changed})

    for bad in (
        {"voice": voice | {"new_probability": 0}},
        {"voice": voice | {"new_probability": 1.5}},
        {"voice": voice | {"efforts": ["low"]}},
        {"voice": voice | {"efforts": ["low", "huge"]}},
        {"voice": voice | {"opener": opener | {"delay_message": "no minutes here"}}},
        {"voice": voice | {"opener": opener | {"silent_below_seconds": 40}}},
        {"voice": voice | {"opener": opener | {"wait_up_to_seconds": 2.5}}},
        {"voice": voice | {"opener": opener | {"long_openers": []}}},
        {"voice": voice | {"opener": opener | {"long_openers": [{"up_to_seconds": 90, "text": "x"}]}}},
        {"voice": voice | {"opener": opener | {"long_openers": [{"up_to_seconds": 20, "text": "x"}, {"up_to_seconds": None, "text": "y"}]}}},
        {"voice": voice | {"opener": opener | {"long_openers": [{"up_to_seconds": 90, "text": "x"}, {"up_to_seconds": 60, "text": "y"}, {"up_to_seconds": None, "text": "z"}]}}},
        {"voice": voice | {"main": {"role": "nobody", "effort": "high"}}},
        {"voice": voice | {"main": {"role": "main", "effort": "huge"}}},
        {"voice": voice | {"abliterate": {"role": "main", "probability": 0.5}}},
        {"web": channels["web"] | {"new_probability": 0.5}},
        {"web": {"main": channels["web"]["main"]}},
    ):
        assert put(**bad).status_code == 400, bad
    assert admin_client.put("/api/admin/channels", json={"channels": {k: v for k, v in channels.items() if k != "web"}}).status_code == 400

    # Every option switches off on its own; the efforts come back lowest first.
    off = {"new_probability": None, "opener": None, "follow_up_probability": None}
    saved = put(voice=voice | off | {"efforts": ["high", "low"]}).json()["channels"]["voice"]
    assert all(saved[k] is None for k in off) and saved["efforts"] == ["low", "high"]
    ch = load_config().channels["voice"]
    assert ch.new_probability is None and ch.opener is None and ch.efforts == ("low", "high")


def test_models_by_role_validate(admin_client):
    view = admin_client.get("/api/admin/roles").json()
    models = view["models"]
    assert view["required_roles"] == ["main", "fast"]
    saved = admin_client.put("/api/admin/roles", json={"models": models | {"background": {"model": "bg-1", "sampling": {"top_k": 40}}}})
    assert saved.status_code == 200 and load_config().models["background"].model == "bg-1"
    # An integer top_k stays one.
    assert json.loads(CONFIG_PATH.read_text())["models"]["background"]["sampling"] == {"top_k": 40}
    for bad in (
        {k: v for k, v in models.items() if k != "fast"},
        models | {"bad name": {"model": "x"}},
        models | {"x": {"model": ""}},
        models | {"x": {"model": "m", "sampling": {"temperature": "hot"}}},
        # A role a channel uses cannot go.
        {k: v for k, v in models.items() if k != "deep"},
    ):
        assert admin_client.put("/api/admin/roles", json={"models": bad}).status_code == 400, bad


def test_choose_returns_the_probabilities(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"answers": {"choice": {"choice": "B", "probabilities": {"A": 0.2, "B": 0.8}}}})

    _serve(monkeypatch, handler)
    dec = load_config().decision
    assert asyncio.run(decision.choose("state", {"A": "first", "B": "second"})) == {"A": 0.2, "B": 0.8}
    assert [str(r.url) for r in seen] == [dec.url]
    assert seen[0].headers["authorization"] == f"Bearer {dec.access_token}"
    assert json.loads(seen[0].content) == {
        "model": dec.model,
        "state": "state",
        "questions": {"choice": {"type": "choice", "criteria": {"A": "first", "B": "second"}}},
    }


def test_choose_refreshes_a_token_that_is_about_to_expire(monkeypatch):
    raw = copy.deepcopy(load_config().raw)
    raw["decision"]["refresh"]["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    old = save_config(raw).decision
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if str(request.url) == old.refresh.url:
            return httpx.Response(200, json={"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 3600})
        return httpx.Response(200, json={"answers": {"choice": {"probabilities": {"A": 1.0}}}})

    _serve(monkeypatch, handler)
    asyncio.run(decision.choose("state", {"A": "only"}))
    assert [str(r.url) for r in seen] == [old.refresh.url, old.url]
    assert json.loads(seen[0].content) == {
        "grant_type": "refresh_token",
        "refresh_token": old.refresh.refresh_token,
        "client_id": old.refresh.client_id,
    }
    assert seen[1].headers["authorization"] == "Bearer access-2"
    new = load_config().decision
    assert new.access_token == "access-2" and new.refresh.refresh_token == "refresh-2"
    assert timedelta(minutes=59) < new.refresh.expires_at - datetime.now(timezone.utc) <= timedelta(hours=1)

    # The stored pair is not due: the next call goes straight to the model.
    asyncio.run(decision.choose("state", {"A": "only"}))
    assert [str(r.url) for r in seen[2:]] == [old.url]


def test_a_failed_refresh_or_decision_raises(monkeypatch):
    # A refused decision call is Unavailable, not a sign-out; a failed refresh raises as it is.
    _serve(monkeypatch, lambda request: httpx.Response(503))
    with pytest.raises(decision.Unavailable) as refused:
        asyncio.run(decision.choose("state", {"A": "only"}))
    assert not isinstance(refused.value, decision.SignedOut)
    raw = copy.deepcopy(load_config().raw)
    raw["decision"]["refresh"]["expires_at"] = "2020-01-01T00:00:00+00:00"
    old = save_config(raw).decision
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(decision.choose("state", {"A": "only"}))
    assert load_config().decision == old


def _without_decision(raw: dict) -> dict:
    """`raw` without the decision section and every channel option that needs it."""
    del raw["decision"]
    raw["channels"] = {name: {"main": ch["main"], "subagent": ch["subagent"]} for name, ch in raw["channels"].items()}
    return raw


def test_choose_without_the_section_raises():
    save_config(_without_decision(copy.deepcopy(load_config().raw)))
    with pytest.raises(RuntimeError):
        asyncio.run(decision.choose("state", {"A": "only"}))


def test_telegram_messages_name_their_session():
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    for conversation_id in (first, second):
        db.create_conversation(conversation_id, "telegram", "x", "probe", "m")
    chat_key = f"-{uuid.uuid4().int % 10**9}:7"
    db.add_telegram_message(chat_key, 10, first)
    db.add_telegram_message(chat_key, 11, second)
    db.add_telegram_message(chat_key, 12, first)
    assert db.telegram_message_conversation(chat_key, 11) == second
    assert db.telegram_message_conversation(chat_key, 99) is None
    assert db.telegram_message_conversation("1", 11) is None
    # Both sessions run in the chat; neither needs to be its active one.
    db.ensure_chat_session(chat_key, first)
    db.ensure_chat_session(chat_key, second)
    assert db.chat_key_for_conversation(first) == chat_key and db.chat_key_for_conversation(second) == chat_key
    assert db.chat_key_for_conversation(str(uuid.uuid4())) is None


def test_recent_messages_are_the_newest_in_order():
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "telegram", "x", "probe", "m")
    for i in range(4):
        db.append_event(conversation_id, {"type": "user", "text": f"q{i}"})
        db.append_event(conversation_id, {"type": "text", "agent": None, "text": f"a{i}"})
    assert db.recent_messages(conversation_id, 3) == [("assistant", "a2"), ("user", "q3"), ("assistant", "a3")]


def _answering(monkeypatch, probabilities: dict[str, float]) -> list[tuple[str, dict[str, str]]]:
    """Makes decision.choose answer `probabilities` and returns the list of what it was asked."""
    asked = []

    async def choose(state: str, criteria: dict[str, str]) -> dict[str, float]:
        asked.append((state, criteria))
        return probabilities

    monkeypatch.setattr(decision, "choose", choose)
    return asked


@pytest.mark.parametrize("new,splits", [(0.9, True), (0.8, True), (0.79, False)])
def test_session_route_splits_at_the_given_probability(monkeypatch, new, splits):
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "voice", "voice", "probe", "m")
    db.append_event(conversation_id, {"type": "user", "text": "how is the tide tonight"})
    cfg = load_config()
    asked = _answering(monkeypatch, {"NEW": new, "CONTINUE": 1 - new})
    message = f"fix the sink, token {cfg.decision.access_token}"
    assert asyncio.run(decision.starts_new_session(cfg, conversation_id, message, 0.8)) is splits
    state, criteria = asked[0]
    assert "user: how is the tide tonight" in state and "fix the sink" in state
    assert cfg.decision.access_token not in state
    assert set(criteria) == {"NEW", "CONTINUE"}


def test_effort_is_the_likeliest_of_the_configured_ones(monkeypatch):
    cfg = load_config()
    monkeypatch.setattr(decision, "model_efforts", lambda c: asyncio.sleep(0, result={}))
    asked = _answering(monkeypatch, {"low": 0.2, "medium": 0.3, "high": 0.5})
    assert asyncio.run(decision.pick_effort(cfg, None, "compare three flights to Lisbon", "m", ("low", "medium", "high"))) == "high"
    state, criteria = asked[0]
    assert set(criteria) == {"low", "medium", "high"} and "compare three flights" in state


def test_a_split_answer_replies_and_marks_new_session_in_live_view_and_summary():
    calls = []

    async def fake_bot(method):
        calls.append(method)
        return types.SimpleNamespace(message_id=100 + len(calls))

    async def play() -> tuple[str, list[int]]:
        progress = Progress(fake_bot, -5, None, load_config(), model="m1", effort="high", session_number=13, new_session=True)
        # Shown from the beginning, before any step runs.
        initial_live = progress._live(progress._started)
        progress.add({"type": "tool_use", "agent": None, "id": "t1", "name": "Read", "input": {"file_path": "/x/notes.md"}})
        progress.add({"type": "tool_result", "tool_use_id": "t1", "is_error": False})
        sent = await progress.finish("the answer", interrupted=False, reply_to=42)
        return initial_live, sent

    initial_live, sent_ids = asyncio.run(play())
    assert "<footer>Session 13 (New) · m1 high · 1s</footer>" in initial_live
    answers = [m for m in calls if isinstance(m, SendRichMessage) and m.rich_message.markdown is not None]
    assert sent_ids == [100 + calls.index(m) + 1 for m in answers] and len(answers) == 1
    markdown = answers[0].rich_message.markdown
    assert markdown.startswith("the answer\n\n<details>")
    assert "**New session**" not in markdown
    assert "<summary><sup>Session 13 (New) · m1 high<br>1 step · " in markdown
    assert answers[0].reply_parameters.message_id == 42


def test_a_split_answer_with_no_steps_still_has_the_new_session_summary():
    calls = []

    async def fake_bot(method):
        calls.append(method)
        return types.SimpleNamespace(message_id=len(calls))

    async def play() -> None:
        progress = Progress(fake_bot, -5, None, load_config(), model="m1", effort="high", session_number=13, new_session=True)
        await progress.finish("the answer", interrupted=False, reply_to=42)

    asyncio.run(play())
    answers = [m for m in calls if isinstance(m, SendRichMessage) and m.rich_message.markdown is not None]
    assert len(answers) == 1
    markdown = answers[0].rich_message.markdown
    assert markdown.startswith("the answer\n\n<details><summary><sup>Session 13 (New) · m1 high<br>")
    assert "No steps." in markdown
    assert answers[0].reply_parameters.message_id == 42


def test_a_plain_answer_neither_replies_nor_says_new_session_but_names_the_model():
    calls = []

    async def fake_bot(method):
        calls.append(method)
        return types.SimpleNamespace(message_id=len(calls))

    async def play() -> str:
        progress = Progress(fake_bot, -5, None, load_config(), model="m1", effort="low", session_number=4)
        initial_live = progress._live(progress._started)
        await progress.finish("the answer", interrupted=False)
        return initial_live

    initial_live = asyncio.run(play())
    assert "<footer>Session 4 · m1 low · 1s</footer>" in initial_live
    assert len(calls) == 1 and calls[0].reply_parameters is None
    markdown = calls[0].rich_message.markdown
    assert markdown.startswith("the answer\n\n<details><summary><sup>Session 4 · m1 low<br>") and "(New)" not in markdown


def test_voice_reopens_the_mic_by_the_model_or_by_the_question_mark(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    _answering(monkeypatch, {"YES": 0.7, "NO": 0.3})
    assert asyncio.run(voice._expects_reply(cfg, "Turned it off. Want the bedroom too")) is True
    _answering(monkeypatch, {"YES": 0.2, "NO": 0.8})
    assert asyncio.run(voice._expects_reply(cfg, "Done?")) is False

    raw = copy.deepcopy(cfg.raw)
    raw["channels"]["voice"]["follow_up_probability"] = None
    cfg = save_config(raw)
    assert asyncio.run(voice._expects_reply(cfg, "Done?")) is True
    assert asyncio.run(voice._expects_reply(cfg, "Done.")) is False


def test_a_late_quick_voice_answer_says_the_estimated_delay(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "voice", "voice", "probe", "m")
    db.append_event(conversation_id, {"type": "user", "text": "what is on tv"})
    db.append_event(conversation_id, {"type": "tool_use", "agent": None, "id": "t1", "name": "WebSearch", "input": {}})
    asked = _answering(monkeypatch, {"2": 0.1, "5": 0.7, "10": 0.15, "20": 0.05})
    slot = voice._Slot(
        conversation_id=conversation_id, text="what is on tv", opener=None, wait_seconds=0.05, delay_on_timeout=True,
        answered_at=None, superseded=False,
    )
    deltas: asyncio.Queue = asyncio.Queue()

    async def play() -> list[str]:
        collecting = asyncio.get_running_loop().create_future()
        monkeypatch.setattr(voice, "_announce_when_done", lambda *a: asyncio.sleep(0))
        pieces = [piece async for piece in voice._reply_text(cfg, slot, deltas, collecting)]
        collecting.cancel()
        return pieces

    pieces = asyncio.run(play())
    assert len(pieces) == 1 and pieces[0].startswith("[fast] Sorry for the wait, this will probably take 5 more minutes.")
    assert slot.acked
    state, criteria = asked[0]
    assert "what is on tv" in state and "WebSearch" in state and set(criteria) == {"2", "5", "10", "20"}


def test_a_quick_voice_answer_is_spoken_without_the_opener(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    slot = voice._Slot(
        conversation_id=str(uuid.uuid4()), text="what time is it", opener=None, wait_seconds=30, delay_on_timeout=True,
        answered_at=None, superseded=False,
    )

    async def play() -> list[str]:
        deltas: asyncio.Queue = asyncio.Queue()
        for text in ("It is noon. ", "Lunch time."):
            deltas.put_nowait({"type": "delta", "text": text, "new_block": False})
        deltas.put_nowait(None)
        collecting = asyncio.get_running_loop().create_future()
        collecting.set_result(types.SimpleNamespace(error=None, text="It is noon. Lunch time.", interrupted=False))
        return [piece async for piece in voice._reply_text(cfg, slot, deltas, collecting)]

    pieces = asyncio.run(play())
    assert pieces[0].startswith("It is noon.") and pieces[0].endswith(" " * voice._STREAM_START_PADDING)
    assert pieces[1:] == ["Lunch time."] and not slot.acked


def test_the_voice_estimate_is_the_likeliest_duration(monkeypatch):
    from pris.channels import voice

    asked = _answering(monkeypatch, {str(s): 0.05 for s in voice.DURATION_SECONDS} | {"90": 0.55})
    assert asyncio.run(voice._estimate_seconds(load_config(), "find flights to Lisbon")) == 90
    state, criteria = asked[0]
    assert "find flights to Lisbon" in state
    assert criteria["5"] == "Ready in about 5 seconds." and criteria["600"] == "Ready in about 10 minutes."


@pytest.mark.parametrize("estimate,opener,wait,delay", [
    (5, None, 30, True),
    (10, "voice", 30, True),
    (30, "voice", 30, True),
    (60, "[fast] Sure, but this will probably take me a minute or so.", 0, False),
    (90, "[fast] Sure, but this will probably take me a minute or so.", 0, False),
    (180, "[fast] Sure, this will take about three minutes, so hold tight.", 0, False),
    (600, "[fast] Sure, this will take a while. I'll tell you when it's done.", 0, False),
])
def test_the_estimate_picks_the_opener_and_the_wait(estimate, opener, wait, delay):
    from pris.channels import voice

    cfg = load_config()
    got_opener, got_wait, got_delay = voice._opening(cfg, estimate)
    if opener == "voice":
        assert got_opener in cfg.voice.openers
    else:
        assert got_opener == opener
    assert (got_wait, got_delay) == (wait, delay)


def test_without_the_opener_use_every_request_gets_an_opener_and_the_voice_wait():
    from pris.channels import voice

    cfg = load_config()
    opener, wait, delay = voice._opening(cfg, None)
    assert opener in cfg.voice.openers and wait == cfg.voice.wait_seconds and delay is False


def test_a_long_estimate_says_its_opener_and_hands_off_at_once(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    handed = []
    monkeypatch.setattr(voice, "_announce_when_done", lambda *a: handed.append(a) or asyncio.sleep(0))
    slot = voice._Slot(
        conversation_id=str(uuid.uuid4()), text="plan my week", opener="[fast] Sure, about three minutes.",
        wait_seconds=0.0, delay_on_timeout=False, answered_at=None, superseded=False,
    )

    async def play() -> list[str]:
        collecting = asyncio.get_running_loop().create_future()
        pieces = [piece async for piece in voice._reply_text(cfg, slot, asyncio.Queue(), collecting)]
        collecting.cancel()
        return pieces

    pieces = asyncio.run(play())
    assert len(pieces) == 1 and pieces[0].startswith("[fast] Sure, about three minutes.") and slot.acked and handed


def _telegram(monkeypatch) -> None:
    raw = copy.deepcopy(load_config().raw)
    raw["telegram"] = {"bot_token": "123456:telegram-test-token", "home_channel": "111"}
    raw["web"]["url"] = "https://pris.example.com"
    save_config(raw)
    monkeypatch.setattr(decision, "_alerted_token", None)


def test_a_refused_token_alerts_the_admins_once_and_raises(monkeypatch):
    _telegram(monkeypatch)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(401, json={"error": {"type": "authentication_error"}})

    _serve(monkeypatch, handler)
    for _ in range(2):
        with pytest.raises(decision.SignedOut):
            asyncio.run(decision.choose("state", {"A": "only"}))
    # One alert, to the one admin with a Telegram id, linking the config page of the public URL.
    assert len(sent) == 1 and sent[0]["chat_id"] == 111
    assert "access token refused" in sent[0]["text"] and sent[0]["text"].endswith("https://pris.example.com/admin#models")


def test_a_refused_refresh_token_is_a_sign_out(monkeypatch):
    _telegram(monkeypatch)
    raw = copy.deepcopy(load_config().raw)
    raw["decision"]["refresh"]["expires_at"] = "2020-01-01T00:00:00+00:00"
    save_config(raw)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(400, json={"error": "invalid_grant"})

    _serve(monkeypatch, handler)
    with pytest.raises(decision.SignedOut):
        asyncio.run(decision.choose("state", {"A": "only"}))
    assert len(sent) == 1 and "refresh token refused" in sent[0]["text"]


def test_admin_sign_in_stores_the_new_tokens(admin_client, monkeypatch):
    monkeypatch.setattr(decision, "_alerted_token", "old")
    dec = load_config().decision
    polls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if str(request.url) == dec.refresh.device_url:
            assert body == {"client_id": dec.refresh.client_id, "supports_org_scope": True}
            return httpx.Response(200, json={
                "device_code": "dev-1", "user_code": "ABCD-EFGH", "expires_in": 600, "interval": 5,
                "verification_uri_complete": "/device?user_code=ABCD-EFGH",
            })
        polls.append(body)
        if len(polls) == 1:
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(200, json={"access_token": "access-new", "refresh_token": "refresh-new", "expires_in": 3600})

    _serve(monkeypatch, handler)
    login = admin_client.post("/api/admin/decision/login").json()
    assert login["url"] == "https://decision.example.com/device?user_code=ABCD-EFGH" and login["user_code"] == "ABCD-EFGH"
    assert login["interval"] == 5 and "device_code" not in login
    poll = f"/api/admin/decision/login/{login['id']}/poll"
    assert admin_client.post(poll).json() == {"approved": False, "slow_down": False}
    assert admin_client.post(poll).json() == {"approved": True, "slow_down": False}
    assert polls[0] == {"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": "dev-1", "client_id": dec.refresh.client_id}
    new = load_config().decision
    assert new.access_token == "access-new" and new.refresh.refresh_token == "refresh-new" and decision._alerted_token is None
    # The sign-in is over: its id is gone.
    assert admin_client.post(poll).status_code == 404


def test_admin_sign_in_reports_a_refused_login(admin_client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/code"):
            return httpx.Response(200, json={"device_code": "d", "user_code": "u", "expires_in": 600, "interval": 5, "verification_uri_complete": "/x"})
        return httpx.Response(400, json={"error": "access_denied"})

    _serve(monkeypatch, handler)
    login = admin_client.post("/api/admin/decision/login").json()
    refused = admin_client.post(f"/api/admin/decision/login/{login['id']}/poll")
    assert refused.status_code == 400 and "access_denied" in refused.json()["detail"]


def test_config_patch_preserves_newer_expires_at_when_tokens_are_masked(admin_client):
    view = admin_client.get("/api/admin/config").json()["decision"]
    newer = datetime(2035, 1, 1, tzinfo=timezone.utc)
    from pris.core.config import store_decision_tokens
    store_decision_tokens("access-rotated", "refresh-rotated", newer)
    # Admin saves the form that was loaded before the background refresh.
    saved = admin_client.put("/api/admin/config", json={"decision": view})
    assert saved.status_code == 200
    after = load_config().decision
    assert after.access_token == "access-rotated" and after.refresh.refresh_token == "refresh-rotated"
    assert after.refresh.expires_at == newer


def test_malformed_voice_opener_and_disabled_poll_return_400(admin_client, monkeypatch):
    view = admin_client.get("/api/admin/config").json()["decision"]
    channels = admin_client.get("/api/admin/roles").json()["channels"]
    for bad_opener in (
        {"silent_below_seconds": 10},
        channels["voice"]["opener"] | {"long_openers": [{"up_to_seconds": None}]},
    ):
        voice = channels["voice"] | {"opener": bad_opener}
        assert admin_client.put("/api/admin/channels", json={"channels": channels | {"voice": voice}}).status_code == 400

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"device_code": "d", "user_code": "u", "expires_in": 600, "interval": 5, "verification_uri_complete": "/x"})

    _serve(monkeypatch, handler)
    login = admin_client.post("/api/admin/decision/login").json()
    assert admin_client.put("/api/admin/config", json={"decision": view | {"refresh": None}}).status_code == 200
    assert admin_client.post(f"/api/admin/decision/login/{login['id']}/poll").status_code == 400
    assert admin_client.post(f"/api/admin/decision/login/{login['id']}/poll").status_code == 404


def test_admin_sign_in_reports_slow_down(admin_client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/code"):
            return httpx.Response(200, json={"device_code": "d", "user_code": "u", "expires_in": 600, "interval": 7, "verification_uri_complete": "/x"})
        return httpx.Response(400, json={"error": "slow_down"})

    _serve(monkeypatch, handler)
    login = admin_client.post("/api/admin/decision/login").json()
    assert login["interval"] == 7
    assert admin_client.post(f"/api/admin/decision/login/{login['id']}/poll").json() == {"approved": False, "slow_down": True}


def test_transient_telegram_error_still_raises_signed_out_and_retries_alert(monkeypatch):
    _telegram(monkeypatch)
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            attempts.append(1)
            return httpx.Response(502 if len(attempts) == 1 else 200, json={"ok": len(attempts) > 1})
        return httpx.Response(401, json={"error": {"type": "authentication_error"}})

    _serve(monkeypatch, handler)
    for _ in range(3):
        with pytest.raises(decision.SignedOut):
            asyncio.run(decision.choose("state", {"A": "only"}))
    # First alert failed (502), second succeeded, third was deduplicated.
    assert len(attempts) == 2


def test_a_token_replaced_during_the_refused_request_is_not_alerted(monkeypatch):
    from pris.core.config import store_decision_tokens

    _telegram(monkeypatch)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        # A sign-in stores a new token while the request with the old one is in flight.
        store_decision_tokens("access-new", "refresh-new", datetime.now(timezone.utc) + timedelta(hours=1))
        return httpx.Response(401, json={"error": {"type": "authentication_error"}})

    _serve(monkeypatch, handler)
    with pytest.raises(decision.SignedOut):
        asyncio.run(decision.choose("state", {"A": "only"}))
    assert sent == []


def test_an_unreachable_admin_does_not_repeat_the_alert_to_the_others(monkeypatch):
    _telegram(monkeypatch)
    monkeypatch.setattr(decision.users, "admin_telegram_ids", lambda: [111, 222, 333])
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            chat_id = json.loads(request.content)["chat_id"]
            sent.append(chat_id)
            if chat_id == 111:
                raise httpx.ConnectError("unreachable")
            if chat_id == 222:
                return httpx.Response(403, json={"ok": False})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(401, json={"error": {"type": "authentication_error"}})

    _serve(monkeypatch, handler)
    for _ in range(2):
        with pytest.raises(decision.SignedOut):
            asyncio.run(decision.choose("state", {"A": "only"}))
    assert sent == [111, 222, 333]


def test_recent_messages_skips_subagent_text():
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "telegram", "x", "probe", "m")
    db.append_event(conversation_id, {"type": "user", "text": "real question"})
    db.append_event(conversation_id, {"type": "text", "agent": "sub-1", "text": "subagent chatter"})
    db.append_event(conversation_id, {"type": "text", "agent": None, "text": "real answer"})
    assert db.recent_messages(conversation_id, 5) == [("user", "real question"), ("assistant", "real answer")]


def test_pre_tool_heads_up_does_not_cancel_voice_timeout_and_schedules_announce_before_yield(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, "voice", "voice", "probe", "m")
    db.append_event(conversation_id, {"type": "user", "text": "check the lights"})
    _answering(monkeypatch, {"2": 0.9, "5": 0.1, "10": 0.0, "20": 0.0})
    handed = []
    monkeypatch.setattr(voice, "_announce_when_done", lambda *a: handed.append(a) or asyncio.sleep(0))
    slot = voice._Slot(
        conversation_id=conversation_id, text="check the lights", opener=None, wait_seconds=0.05, delay_on_timeout=True,
        answered_at=None, superseded=False,
    )

    async def play() -> list[str]:
        deltas: asyncio.Queue = asyncio.Queue()
        # Agent speaks a short pre-tool heads-up, then stalls on a slow tool.
        deltas.put_nowait({"type": "delta", "text": "Let me check that.", "new_block": False})
        deltas.put_nowait({"type": "delta", "text": "", "new_block": True})
        collecting = asyncio.get_running_loop().create_future()
        gen = voice._reply_text(cfg, slot, deltas, collecting)
        got = []
        async for piece in gen:
            got.append(piece)
            if "Sorry for the wait" in piece:
                # Disconnect right after receiving the delay chunk: late announce must already be scheduled.
                assert slot.acked and len(handed) == 1
                break
        await gen.aclose()
        collecting.cancel()
        return got

    pieces = asyncio.run(play())
    assert len(pieces) == 2 and pieces[0].startswith("Let me check that.") and "2 more minutes" in pieces[1]


def test_a_failing_delay_message_still_hands_off_the_running_turn(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    slot = voice._Slot(
        conversation_id=str(uuid.uuid4()), text="check something", opener=None, wait_seconds=0.02, delay_on_timeout=True,
        answered_at=None, superseded=False,
    )
    handed = []
    monkeypatch.setattr(voice, "_announce_when_done", lambda *a: handed.append(a) or asyncio.sleep(0))

    async def failing_delay(c, s, started_at):
        raise RuntimeError("decision model down")

    monkeypatch.setattr(voice, "_delay_message", failing_delay)

    async def play() -> None:
        collecting = asyncio.get_running_loop().create_future()
        with pytest.raises(RuntimeError, match="decision model down"):
            [piece async for piece in voice._reply_text(cfg, slot, asyncio.Queue(), collecting)]
        collecting.cancel()

    asyncio.run(play())
    assert slot.acked and len(handed) == 1 and slot.answered_at is not None


def test_an_answer_being_spoken_at_the_deadline_is_not_handed_off(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    handed = []
    monkeypatch.setattr(voice, "_announce_when_done", lambda *a: handed.append(a) or asyncio.sleep(0))
    slot = voice._Slot(
        conversation_id=str(uuid.uuid4()), text="what is on tv", opener=None, wait_seconds=0.05, delay_on_timeout=True,
        answered_at=None, superseded=False,
    )

    async def play() -> list[str]:
        deltas: asyncio.Queue = asyncio.Queue()
        deltas.put_nowait({"type": "delta", "text": "", "new_block": True})
        deltas.put_nowait({"type": "delta", "text": "The news is on. Then a", "new_block": False})
        collecting = asyncio.get_running_loop().create_future()
        collecting.set_result(types.SimpleNamespace(error=None, text="The news is on. Then a movie.", interrupted=False))

        async def rest_after_the_deadline() -> None:
            await asyncio.sleep(0.15)
            deltas.put_nowait({"type": "delta", "text": " movie.", "new_block": False})
            deltas.put_nowait(None)

        feeder = asyncio.create_task(rest_after_the_deadline())
        pieces = [piece async for piece in voice._reply_text(cfg, slot, deltas, collecting)]
        await feeder
        return pieces

    pieces = asyncio.run(play())
    assert pieces == ["The news is on.\n\n" + " " * voice._STREAM_START_PADDING, "Then a movie."]
    assert not slot.acked and not handed and slot.answered_at is not None


def test_overlapping_late_voice_answers_turn_working_off_after_the_last(monkeypatch):
    from pris.channels import voice

    posted = []

    async def post(hook, message):
        posted.append((hook, message))

    monkeypatch.setattr(voice, "_post_voice_hook", post)
    monkeypatch.setattr(voice, "_working_count", 0)
    voice_cfg = types.SimpleNamespace(working="working", follow_up=None, announce="announce")
    out = types.SimpleNamespace(error=None, text="Done.", interrupted=False)

    async def play() -> None:
        loop = asyncio.get_running_loop()
        first, second = loop.create_future(), loop.create_future()
        late_first = asyncio.create_task(voice._announce_when_done(None, first, voice_cfg))
        late_second = asyncio.create_task(voice._announce_when_done(None, second, voice_cfg))
        await asyncio.sleep(0)
        second.set_result(out)
        await late_second
        assert posted == [("working", "on"), ("announce", "Done.")]
        first.set_result(out)
        await late_first

    asyncio.run(play())
    assert posted == [("working", "on"), ("announce", "Done."), ("working", "off"), ("announce", "Done.")]


def test_a_failing_decision_call_during_a_merge_still_stops_the_superseded_turn(monkeypatch):
    from pris.channels import voice

    cfg = load_config()
    old_id = str(uuid.uuid4())
    db.create_conversation(old_id, "voice", "voice", "old", "m")
    db.set_chat_state("voice", active_conversation_id=old_id)
    old_slot = voice._Slot(
        conversation_id=old_id, text="turn on", opener=None, wait_seconds=30, delay_on_timeout=True,
        answered_at=None, superseded=False,
    )
    monkeypatch.setattr(voice, "_slots", {old_id: old_slot})
    monkeypatch.setattr(voice, "_last_conv_id", old_id)
    stopped = []

    async def failing_pick_effort(c, cid, prompt, model, efforts):
        raise RuntimeError("decision model down")

    monkeypatch.setattr(decision, "pick_effort", failing_pick_effort)
    monkeypatch.setattr(voice, "_estimate_seconds", lambda *a: asyncio.sleep(0, result=5))
    monkeypatch.setattr(voice, "stop_turn", lambda cid: stopped.append(cid) or asyncio.sleep(0, result=True))

    with pytest.raises(RuntimeError, match="decision model down"):
        asyncio.run(voice._begin_turn(cfg, "the lights", stream_mode=False))
    assert old_slot.superseded and stopped == [old_id]


def test_voice_merge_marks_superseded_before_decision_and_busy_effort_has_no_history(monkeypatch):
    from pris.channels import voice
    from pris.core import runtime, speculation

    cfg = load_config()
    old_id = str(uuid.uuid4())
    db.create_conversation(old_id, "voice", "voice", "old", "m")
    db.set_chat_state("voice", active_conversation_id=old_id)
    old_slot = voice._Slot(
        conversation_id=old_id, text="turn on", opener=None, wait_seconds=30, delay_on_timeout=True,
        answered_at=None, superseded=False,
    )
    monkeypatch.setattr(voice, "_slots", {old_id: old_slot})
    monkeypatch.setattr(voice, "_last_conv_id", old_id)
    speculation.note_request(old_id)
    count_before = speculation._marks[old_id][1]

    seen_during_decision = {}

    async def fake_pick_effort(c, cid, prompt, model, efforts):
        seen_during_decision["superseded"] = old_slot.superseded
        seen_during_decision["mark_bumped"] = speculation._marks[old_id][1] > count_before
        seen_during_decision["effort_conv_id"] = cid
        return "low"

    async def fake_estimate(c, prompt):
        return 5

    async def fake_stop(cid):
        return True

    async def fake_start(c, cid, **kw):
        if db.get_conversation(cid) is None:
            db.create_conversation(cid, "voice", "voice", "probe", "m")
        return runtime.Started(cid, 0, False, {}, "m", "low")

    monkeypatch.setattr(decision, "pick_effort", fake_pick_effort)
    monkeypatch.setattr(voice, "_estimate_seconds", fake_estimate)
    monkeypatch.setattr(voice, "stop_turn", fake_stop)
    monkeypatch.setattr(voice, "start_or_steer", fake_start)
    monkeypatch.setattr(voice, "_collect_and_notify", lambda c, s: asyncio.sleep(0))

    async def run_merge_then_busy():
        await voice._begin_turn(cfg, "the lights", stream_mode=False)
        assert seen_during_decision == {"superseded": True, "mark_bumped": True, "effort_conv_id": old_id}
        # Now mark that slot acked and running (busy): a new request must pass None to pick_effort.
        voice._slots[old_id].acked = True
        monkeypatch.setattr(voice, "is_running", lambda cid: cid == old_id)
        await voice._begin_turn(cfg, "what time is it", stream_mode=False)
        assert seen_during_decision["effort_conv_id"] is None

    asyncio.run(run_merge_then_busy())


def test_chat_sessions_numbering_and_moving():
    chat_key = f"tg-{uuid.uuid4().hex[:8]}"
    other_chat = f"tg-{uuid.uuid4().hex[:8]}"
    cids = [str(uuid.uuid4()) for _ in range(4)]
    for i, cid in enumerate(cids):
        db.create_conversation(cid, "telegram", "x", f"topic {i}", "m")
    # First three belong to chat_key, fourth to other_chat.
    assert [db.ensure_chat_session(chat_key, c) for c in cids[:3]] == [1, 2, 3]
    # Idempotent on repeat calls.
    assert db.ensure_chat_session(chat_key, cids[1]) == 2
    assert db.ensure_chat_session(other_chat, cids[3]) == 1
    assert db.chat_session_number(cids[1]) == 2
    # /resume moves a session into the chat it continues in, numbered next there; moving it again in place keeps it.
    assert db.move_chat_session(other_chat, cids[1]) == 2
    assert db.chat_key_for_conversation(cids[1]) == other_chat
    assert db.move_chat_session(other_chat, cids[1]) == 2
    assert db.ensure_chat_session(chat_key, cids[2]) == 3


def test_new_and_resume_commands_keep_running_turns_and_launch_or_switch(admin, fake_run, monkeypatch):
    from pris.core import commands, users

    actor = users.actor_for_user(admin)
    cfg = load_config()
    chat_key = f"tg-{uuid.uuid4().hex[:8]}"
    c1, run1 = fake_run("telegram")
    run1.turn.failed = None
    c2 = str(uuid.uuid4())
    db.create_conversation(c2, "telegram", admin.id, "second topic", "m")
    s1 = db.ensure_chat_session(chat_key, c1)
    s2 = db.ensure_chat_session(chat_key, c2)
    db.set_chat_state(chat_key, active_conversation_id=c1)

    stopped = []
    monkeypatch.setattr(commands, "stop_turn", lambda cid: stopped.append(cid) or asyncio.sleep(0))

    # /new without prompt clears active session WITHOUT stopping running c1.
    res = asyncio.run(commands.execute_command(cfg, "new", "", source="telegram", chat_key=chat_key, active_conversation_id=c1, actor=actor))
    assert res.ok and res.reset_conversation and res.turn is None and not stopped
    assert db.get_chat_state(chat_key)["active_conversation_id"] is None

    # /new "prompt" returns a new-session turn, strips outer quotes, and does not stop c1.
    res = asyncio.run(commands.execute_command(cfg, "new", '"fresh prompt"', source="telegram", chat_key=chat_key, active_conversation_id=c1, actor=actor))
    assert res.ok and res.turn is not None and res.turn.new_session and res.turn.prompt == "fresh prompt"
    assert res.turn.conversation_id not in (c1, c2) and not stopped

    # /resume starts a throwaway search turn, not a turn of any session: its prompt carries the query and the
    # person's recent sessions as candidates, and the chat's active session is left alone.
    res = asyncio.run(commands.execute_command(cfg, "resume", '"pool pump"', source="telegram", chat_key=chat_key, active_conversation_id=c2, actor=actor))
    assert res.ok and res.turn is not None and res.turn.resume_search and not res.turn.new_session
    assert res.turn.conversation_id not in (c1, c2) and not stopped
    assert "Query: pool pump" in res.turn.prompt and c2 in res.turn.prompt and "resume-session" in res.turn.prompt
    assert res.turn.user_event["text"] == "/resume pool pump"
    assert db.get_chat_state(chat_key)["active_conversation_id"] is None
    res = asyncio.run(commands.execute_command(cfg, "resume", "", source="telegram", chat_key=chat_key, active_conversation_id=c2, actor=actor))
    assert res.turn.resume_search and "Query: (none" in res.turn.prompt and res.turn.user_event["text"] == "/resume"


def test_web_resume_search_switches_to_the_picked_session(admin_client, admin, monkeypatch):
    from pris.channels.web import app as web_app_mod
    from pris.core import runtime

    chat_key = f"web:{admin.id}"
    picked = str(uuid.uuid4())
    db.create_conversation(picked, "telegram", admin.id, "pool pump", "m")
    searches = []

    async def fake_start_or_steer(cfg, conversation_id, *, source, actor, own_chat, prompt, images, user_event, model, effort, title=None):
        db.create_conversation(conversation_id, source, actor.user_id, user_event["text"], "m")
        db.append_event(conversation_id, user_event)
        db.append_event(conversation_id, {"type": "text", "agent": None, "text": "resumed pool pump", "msg_id": "m1"})
        searches.append((conversation_id, effort))
        return runtime.Started(conversation_id, 0, False, {}, "m", effort)

    async def fake_follow(conversation_id, after, heartbeat=None):
        # The search turn's resume_session tool records the pick while the turn runs.
        db.set_resume_pick(conversation_id, picked)
        for seq, event in db.conversation_events_with_seq(conversation_id, after):
            yield event | {"seq": seq}

    monkeypatch.setattr(web_app_mod, "start_or_steer", fake_start_or_steer)
    monkeypatch.setattr(web_app_mod, "follow", fake_follow)
    r = admin_client.post("/api/chat", json={"message": "/resume pool"})
    assert r.status_code == 200
    frames = [json.loads(line.removeprefix("data: ")) for line in r.text.splitlines() if line.startswith("data: ")]
    search_id, effort = searches[0]
    assert effort == "low"
    # The search's own user event is left out, and the stream ends by switching to the picked session.
    assert [f["type"] for f in frames] == ["text", "conversation"] and frames[-1]["id"] == picked
    assert db.get_chat_state(chat_key)["active_conversation_id"] == picked
    assert db.chat_key_for_conversation(picked) == chat_key and db.chat_key_for_conversation(search_id) is None
    # The throwaway search stays out of the conversation lists and of session search.
    assert search_id not in [c["id"] for c in db.list_conversations(user_id=admin.id)]
    assert db.search_sessions("resumed", limit=5, user_id=None, exclude_conversation_id=picked) == []


def test_voice_checks_new_session_on_idle_and_skips_when_busy(monkeypatch):
    from pris.channels import voice
    from pris.core import runtime

    cfg = load_config()
    c1 = str(uuid.uuid4())
    db.create_conversation(c1, "voice", "voice", "lights", "m")
    db.append_event(c1, {"type": "user", "text": "liga a luz da sala"})
    db.set_chat_state("voice", active_conversation_id=c1)
    # Mark c1 as answered long enough ago so it does not merge.
    monkeypatch.setattr(voice, "_slots", {
        c1: voice._Slot(c1, "liga a luz da sala", None, 30, True, answered_at=1.0, superseded=False),
    })
    monkeypatch.setattr(voice, "_last_conv_id", c1)

    checked: list[tuple[str, str]] = []
    verdicts = iter([False, True])

    async def fake_starts_new(c, cid, message, threshold):
        checked.append((cid, message))
        return next(verdicts)

    started_ids: list[str] = []

    async def fake_start(c, cid, **kw):
        started_ids.append(cid)
        return runtime.Started(cid, 0, False, {}, "m", "low")

    monkeypatch.setattr(decision, "starts_new_session", fake_starts_new)
    monkeypatch.setattr(decision, "pick_effort", lambda *a: asyncio.sleep(0, result="low"))
    monkeypatch.setattr(voice, "_estimate_seconds", lambda *a: asyncio.sleep(0, result=5))
    monkeypatch.setattr(voice, "start_or_steer", fake_start)
    monkeypatch.setattr(voice, "_collect_and_notify", lambda c, s: asyncio.sleep(0))

    async def play():
        # 1. Idle, verdict False -> continues c1.
        await voice._begin_turn(cfg, "desliga também", stream_mode=False)
        assert checked == [(c1, "desliga também")] and started_ids[-1] == c1

        # 2. Idle, verdict True -> starts a new conversation and updates the pointer.
        voice._slots[c1].answered_at = 1.0
        await voice._begin_turn(cfg, "como está o tempo amanhã?", stream_mode=False)
        c2 = started_ids[-1]
        assert len(checked) == 2 and c2 != c1 and db.get_chat_state("voice")["active_conversation_id"] == c2

        # 3. Busy (acked late answer running) -> does not judge, starts a fresh conversation, keeps pointer on c2.
        voice._slots[c2].acked = True
        monkeypatch.setattr(voice, "is_running", lambda cid: cid == c2)
        await voice._begin_turn(cfg, "que horas são?", stream_mode=False)
        assert len(checked) == 2 and started_ids[-1] not in (c1, c2)
        assert db.get_chat_state("voice")["active_conversation_id"] == c2

    asyncio.run(play())


def _models_api(monkeypatch, pages: list[list[dict]]) -> list[httpx.Request]:
    """Serves `pages` as the paginated Anthropic /v1/models and returns the requests it got."""
    from pris.core import config

    monkeypatch.setattr(config, "_published_efforts", {})
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        i = 0 if "after_id" not in request.url.params else int(request.url.params["after_id"])
        return httpx.Response(200, json={
            "data": pages[i], "has_more": i + 1 < len(pages), "first_id": str(i), "last_id": str(i + 1),
        })

    _serve(monkeypatch, handler)
    return requests


def _caps(*levels: str) -> dict:
    return {"effort": {"supported": True} | {e: {"supported": e in levels} for e in ("low", "medium", "high", "xhigh", "max")}}


def test_model_efforts_read_every_page_and_the_config_map_wins(monkeypatch):
    from pris.core.config import model_efforts

    requests = _models_api(monkeypatch, [
        [{"id": "a", "capabilities": _caps("low", "high", "max")}, {"id": "b"}],
        [{"id": "c", "capabilities": _caps("low", "medium")}],
    ])
    raw = copy.deepcopy(load_config().raw)
    raw["llm"]["efforts"] = {"c": ["high", "low"], "d": ["max"]}
    cfg = save_config(raw)
    efforts = asyncio.run(model_efforts(cfg))
    assert efforts == {"a": ("low", "high", "max"), "c": ("low", "high"), "d": ("max",)}
    assert requests[0].headers["anthropic-version"] and requests[0].headers["x-api-key"] == cfg.llm.api_key
    # Read again only after MODEL_EFFORTS_TTL.
    asyncio.run(model_efforts(cfg))
    assert len(requests) == 2


@pytest.mark.parametrize("effort,accepted,runs", [
    ("medium", ("low", "high", "max"), "high"),
    ("high", ("low", "high", "max"), "high"),
    ("max", ("low", "medium", "high", "xhigh"), "xhigh"),
    ("low", ("high",), "high"),
])
def test_an_effort_snaps_to_the_nearest_accepted_one_above(effort, accepted, runs):
    from pris.core.config import snap_effort

    assert snap_effort(effort, accepted) == runs


@pytest.mark.parametrize("bad", [{"m": []}, {"m": ["medium", "medium"]}, {"m": ["huge"]}, {"m": "high"}, []])
def test_hand_kept_model_efforts_are_validated(bad):
    raw = copy.deepcopy(load_config().raw)
    raw["llm"]["efforts"] = bad
    with pytest.raises(ValueError, match="llm.efforts"):
        save_config(raw)


def test_admin_saves_the_model_efforts_with_the_llm_section(admin_client):
    view = admin_client.get("/api/admin/config").json()
    assert view["llm"]["efforts"] == {}
    saved = admin_client.put("/api/admin/config", json={"llm": view["llm"] | {"efforts": {"glm": ["max", "low"]}}})
    assert saved.status_code == 200 and saved.json()["llm"]["efforts"] == {"glm": ["low", "max"]}
    assert load_config().llm.efforts == {"glm": ("low", "max")}
    refused = admin_client.put("/api/admin/config", json={"llm": view["llm"] | {"efforts": {"glm": ["huge"]}}})
    assert refused.status_code == 400


def test_the_decision_model_picks_only_among_the_efforts_the_model_accepts(monkeypatch):
    cfg = load_config()
    accepted = {"glm": ("low", "high", "max"), "one": ("high", "max"), "none": ("max",)}
    monkeypatch.setattr(decision, "model_efforts", lambda c: asyncio.sleep(0, result=accepted))
    asked = _answering(monkeypatch, {"low": 0.4, "high": 0.6})
    efforts = ("low", "medium", "high")
    assert asyncio.run(decision.pick_effort(cfg, None, "hi", "glm", efforts)) == "high"
    assert set(asked[0][1]) == {"low", "high"}
    # One accepted option is taken without asking; none leaves the profile's effort.
    assert asyncio.run(decision.pick_effort(cfg, None, "hi", "one", efforts)) == "high"
    assert asyncio.run(decision.pick_effort(cfg, None, "hi", "none", efforts)) is None
    assert len(asked) == 1


def test_a_turn_runs_each_effort_as_its_model_accepts(admin, monkeypatch):
    from pris.core import runtime, users

    raw = copy.deepcopy(load_config().raw)
    raw["models"] |= {"main": {"model": "glm"}, "fast": {"model": "sub"}}
    raw["channels"]["telegram"] |= {"main": {"role": "main", "effort": "medium"}, "subagent": {"role": "fast", "effort": "max"}}
    cfg = save_config(raw)
    seen = []

    class FakeTurn:
        def __init__(self, **kw):
            seen.append(kw["profile"])
            self.profile = kw["profile"]

    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    monkeypatch.setattr(runtime, "_drive", lambda cid, run: asyncio.sleep(0))
    monkeypatch.setattr(runtime.db, "mark_turn_running", lambda cid: None)
    efforts = {"glm": ("low", "high", "max"), "sub": ("low", "medium", "high", "xhigh")}
    monkeypatch.setattr(runtime, "model_efforts", lambda c: asyncio.sleep(0, result=efforts))

    async def play():
        cid = str(uuid.uuid4())
        started = await runtime.start_or_steer(
            cfg, cid, source="telegram", actor=users.actor_for_user(admin), prompt="x", images=[],
            user_event={"type": "user", "text": "x", "images": [], "files": [], "at": 0.0},
            model=None, effort=None,
        )
        runtime.RUNS.pop(cid)
        return started

    started = asyncio.run(play())
    assert started.effort == "high"
    assert seen[0].effort == "high" and seen[0].subagent.effort == "xhigh"


def test_turn_effort_asks_only_when_configured_and_honors_overrides(monkeypatch):
    raw = copy.deepcopy(load_config().raw)
    raw["models"] |= {"main": {"model": "glm"}}
    raw["channels"]["cron"] |= {"efforts": ["low", "medium", "high"]}
    cfg = save_config(raw)
    accepted = {"glm": ("low", "high"), "other": ("medium", "high")}
    monkeypatch.setattr(decision, "model_efforts", lambda c: asyncio.sleep(0, result=accepted))
    asked = []

    async def choose(state: str, criteria: dict[str, str]) -> dict[str, float]:
        asked.append(set(criteria))
        return {option: 1 / len(criteria) for option in criteria}

    monkeypatch.setattr(decision, "choose", choose)
    assert asyncio.run(decision.turn_effort(cfg, "cron", None, "x", model=None, effort=None)) in ("low", "high")
    assert asked == [{"low", "high"}]
    asked.clear()
    assert asyncio.run(decision.turn_effort(cfg, "cron", None, "x", model="other", effort=None)) in ("medium", "high")
    assert asked == [{"medium", "high"}]
    # An /effort override skips the effort pick.
    asked.clear()
    assert asyncio.run(decision.turn_effort(cfg, "cron", None, "x", model="glm", effort="max")) == "max"
    assert asked == []
    # A channel without efforts asks nothing.
    assert asyncio.run(decision.turn_effort(cfg, "web", None, "x", model=None, effort=None)) is None
    assert asked == []


def test_effort_is_frozen_after_turn_one_and_cleared_on_turn_one_rewind(admin, monkeypatch):
    from pris.core import runtime, users

    raw = copy.deepcopy(load_config().raw)
    raw["channels"]["telegram"]["efforts"] = ["low", "medium", "high"]
    raw["channels"]["telegram"]["main"]["effort"] = "high"
    cfg = save_config(raw)
    monkeypatch.setattr(decision, "model_efforts", lambda c: asyncio.sleep(0, result={}))
    monkeypatch.setattr(runtime, "model_efforts", lambda c: asyncio.sleep(0, result={}))

    seen_profiles = []

    class FakeTurn:
        def __init__(self, **kw):
            seen_profiles.append(kw["profile"])
            self.profile = kw["profile"]

    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    monkeypatch.setattr(runtime, "_drive", lambda cid, run: asyncio.sleep(0))
    monkeypatch.setattr(runtime.db, "mark_turn_running", lambda cid: None)

    asked = _answering(monkeypatch, {"low": 0.8, "medium": 0.1, "high": 0.1})
    actor = users.actor_for_user(admin)
    cid = str(uuid.uuid4())

    async def start_turn(text: str, effort: str | None) -> runtime.Started:
        started = await runtime.start_or_steer(
            cfg, cid, source="telegram", actor=actor, prompt=text, images=[],
            user_event={"type": "user", "text": text, "images": [], "files": [], "at": 0.0},
            model=None, effort=effort,
        )
        runtime.RUNS.pop(cid)
        return started

    async def play():
        # Turn 1 asks the decision model and freezes its effort.
        e1 = await decision.turn_effort(cfg, "telegram", None, "hi", model=None, effort=None)
        assert e1 == "low" and len(asked) == 1
        s1 = await start_turn("hi", e1)
        assert s1.effort == "low" and db.conversation_effort(cid) == "low"
        db.append_event(cid, {"type": "text", "agent": None, "text": "hello", "msg_id": "m1"})

        # Turn 2 reuses the frozen effort without calling the decision model again.
        e2 = await decision.turn_effort(cfg, "telegram", cid, "deep dive", model=None, effort=None)
        assert e2 == "low" and len(asked) == 1
        s2 = await start_turn("deep dive", e2)
        assert s2.effort == "low"
        db.append_event(cid, {"type": "text", "agent": None, "text": "done", "msg_id": "m2"})

        # Explicit /effort override still wins without calling the decision model or changing the frozen value.
        e_ov = await decision.turn_effort(cfg, "telegram", cid, "more", model=None, effort="high")
        assert e_ov == "high" and len(asked) == 1
        s_ov = await start_turn("more", e_ov)
        assert s_ov.effort == "high" and db.conversation_effort(cid) == "low"

        # Paths that skip turn_effort (plain /retry, post-restart continuation) still reuse the frozen effort.
        s_retry = await start_turn("retry", None)
        assert s_retry.effort == "low"

        # Rewinding turn 2 keeps the frozen effort; rewinding turn 1 clears it so turn 1 picks fresh.
        runtime.rewind_conversation(cid)
        assert db.conversation_effort(cid) == "low"
        first_user_seq = next(seq for seq, ev in db.conversation_events_with_seq(cid) if ev["type"] == "user")
        assert runtime.check_rewind(cid, first_user_seq) is True
        runtime.rewind_conversation(cid, first_user_seq)
        assert db.conversation_effort(cid) is None
        e_new = await decision.turn_effort(cfg, "telegram", cid, "fresh start", model=None, effort=None)
        assert e_new == "low" and len(asked) == 2

    asyncio.run(play())


def test_voice_reuses_frozen_effort_on_continue_and_picks_fresh_on_split(monkeypatch):
    from pris.channels import voice
    from pris.core import runtime

    cfg = load_config()
    c1 = str(uuid.uuid4())
    db.create_conversation(c1, "voice", "voice", "lights", "m")
    db.set_conversation_effort(c1, "low")
    db.append_event(c1, {"type": "user", "text": "turn on lights"})
    db.set_chat_state("voice", active_conversation_id=c1)
    monkeypatch.setattr(voice, "_slots", {
        c1: voice._Slot(c1, "turn on lights", None, 30, True, answered_at=1.0, superseded=False),
    })
    monkeypatch.setattr(voice, "_last_conv_id", c1)

    picked = []

    async def fake_pick_effort(c, cid, prompt, model, efforts):
        picked.append((cid, prompt))
        return "high"

    started = []

    async def fake_start(c, cid, **kw):
        started.append((cid, kw["effort"]))
        return runtime.Started(cid, 0, False, {}, "m", kw["effort"])

    verdicts = iter([False, True])
    monkeypatch.setattr(decision, "starts_new_session", lambda *a: asyncio.sleep(0, result=next(verdicts)))
    monkeypatch.setattr(decision, "pick_effort", fake_pick_effort)
    monkeypatch.setattr(voice, "_estimate_seconds", lambda *a: asyncio.sleep(0, result=5))
    monkeypatch.setattr(voice, "start_or_steer", fake_start)
    monkeypatch.setattr(voice, "_collect_and_notify", lambda c, s: asyncio.sleep(0))

    async def play():
        # Continuing c1 reuses frozen "low" without calling pick_effort.
        await voice._begin_turn(cfg, "turn them off", stream_mode=False)
        assert started[-1] == (c1, "low") and picked == []

        # Splitting into a new conversation picks a fresh effort ("high") instead of inheriting c1's "low".
        voice._slots[c1].answered_at = 1.0
        await voice._begin_turn(cfg, "compare five laptops", stream_mode=False)
        assert started[-1][0] != c1 and started[-1][1] == "high"
        assert picked == [(None, "compare five laptops")]

    asyncio.run(play())


def test_a_rate_limited_decision_alerts_once_and_resets_after_recovery(monkeypatch):
    _telegram(monkeypatch)
    monkeypatch.setattr(decision, "_outage_alerted_token", None)
    sent = []
    status = {"code": 429}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        if status["code"] == 429:
            return httpx.Response(429, json={"error": {"type": "GoUsageLimitError", "message": "weekly limit reached"}})
        return httpx.Response(200, json={"answers": {"choice": {"probabilities": {"A": 1.0}}}})

    _serve(monkeypatch, handler)
    for _ in range(2):
        with pytest.raises(decision.RateLimited, match="weekly limit reached"):
            asyncio.run(decision.choose("state", {"A": "only"}))
    assert len(sent) == 1 and "weekly limit reached" in sent[0]["text"]
    assert sent[0]["text"].endswith("https://pris.example.com/admin#models")

    # A successful call clears the alert guard so a later 429 alerts again.
    status["code"] = 200
    assert asyncio.run(decision.choose("state", {"A": "only"})) == {"A": 1.0}
    status["code"] = 429
    with pytest.raises(decision.RateLimited):
        asyncio.run(decision.choose("state", {"A": "only"}))
    assert len(sent) == 2


def test_rate_limited_decision_falls_back_across_voice_effort_cron_naming_and_classify(admin, tmp_path, monkeypatch):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from pris.channels import cron, voice
    from pris.core import naming, runtime
    from pris.tools import classify

    cfg = load_config()
    monkeypatch.setattr(decision, "model_efforts", lambda c: asyncio.sleep(0, result={}))

    async def rate_limited(state: str, criteria: dict[str, str]) -> dict[str, float]:
        raise decision.RateLimited("decision model rate-limited: weekly limit")

    monkeypatch.setattr(decision, "choose", rate_limited)

    # Effort falls back to None (channel default).
    assert asyncio.run(decision.turn_effort(cfg, "voice", None, "hello", model=None, effort=None)) is None

    # Voice follow-up falls back to question-mark check.
    assert asyncio.run(voice._expects_reply(cfg, "Want more?")) is True
    assert asyncio.run(voice._expects_reply(cfg, "Done.")) is False

    # Voice opener estimate falls back to None -> random opener + voice.wait_seconds.
    assert asyncio.run(voice._estimate_seconds(cfg, "what time is it")) is None

    # Voice delay message falls back to first delay option.
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "voice", "voice", "probe", "m")
    db.append_event(cid, {"type": "user", "text": "check status"})
    slot = voice._Slot(cid, "check status", None, 30, True, answered_at=None, superseded=False)
    delay = asyncio.run(voice._delay_message(cfg, slot, 0.0))
    assert f"{voice.DELAY_MINUTES[0]} more minutes" in delay

    # Voice _begin_turn falls back to IDLE_SECONDS cutoff, channel effort (None), and fixed opener.
    db.set_chat_state("voice", active_conversation_id=cid)
    monkeypatch.setattr(voice, "_slots", {cid: voice._Slot(cid, "check status", None, 30, True, answered_at=1.0, superseded=False)})
    monkeypatch.setattr(voice, "_last_conv_id", cid)
    started = []

    async def fake_start(c, conv_id, **kw):
        started.append((conv_id, kw["effort"]))
        return runtime.Started(conv_id, 0, False, {}, "m", kw["effort"])

    monkeypatch.setattr(voice, "start_or_steer", fake_start)
    monkeypatch.setattr(voice, "_collect_and_notify", lambda c, s: asyncio.sleep(0))
    # Recent conversation -> continues same cid.
    new_slot, _, _ = asyncio.run(voice._begin_turn(cfg, "still checking", stream_mode=False))
    assert started[-1] == (cid, None) and new_slot.opener in cfg.voice.openers and new_slot.wait_seconds == cfg.voice.wait_seconds
    # Stale conversation (> IDLE_SECONDS) -> opens a fresh cid.
    db._conn.execute("UPDATE conversations SET last_activity_at = ? WHERE id = ?", (1.0, cid))
    voice._slots[cid].answered_at = 1.0
    asyncio.run(voice._begin_turn(cfg, "new question", stream_mode=False))
    assert started[-1][0] != cid and started[-1][1] is None

    # Cron topics_to_review falls back to offering every live DM topic without scores.
    raw = copy.deepcopy(load_config().raw)
    raw["telegram"] = {"bot_token": "123456:tok", "home_channel": "111", "topics": True}
    cfg_tg = save_config(raw)
    t_cid = str(uuid.uuid4())
    db.create_conversation(t_cid, "telegram", admin.id, "Rate limited topic", "m")
    db.append_event(t_cid, {"type": "user", "text": "hello"})
    db.upsert_telegram_topic(111, 77777, name="Rate limited topic")
    db.set_chat_state("111:77777", active_conversation_id=t_cid)
    block = asyncio.run(cron.topics_to_review(cfg_tg, tmp_path))
    assert "Rate limited topic" in (tmp_path / "topics.md").read_text(encoding="utf-8") and "CLOSE " not in block

    # Naming falls back to asking the title model directly.
    raw = copy.deepcopy(load_config().raw)
    raw["titles"] = {"role": "fast", "keep_probability": 0.8}
    cfg_titles = save_config(raw)
    n_cid = str(uuid.uuid4())
    db.create_conversation(n_cid, "web", admin.id, "Old title", "m")
    db.append_event(n_cid, {"type": "user", "text": "switch topic to bikes"})
    _serve(monkeypatch, lambda req: httpx.Response(200, json={"content": [{"type": "text", "text": "Bikes discussion"}]}))
    asyncio.run(naming._retitle(cfg_titles, n_cid, first=False))
    assert db.get_conversation(n_cid)["title"] == "Bikes discussion"

    # classify MCP tool translates RateLimited into ToolError.
    mcp = MCPServer("test")
    classify.register(mcp, cfg)
    tool_fn = mcp._tool_manager._tools["classify"].fn
    with pytest.raises(ToolError, match="weekly limit"):
        asyncio.run(tool_fn("state", {"A": "a", "B": "b"}))


def test_a_forbidden_or_unreachable_decision_is_unavailable_and_voice_falls_back(monkeypatch):
    from pris.channels import voice

    _telegram(monkeypatch)
    monkeypatch.setattr(decision, "_outage_alerted_token", None)
    sent = []
    mode = {"fail": "403"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        if mode["fail"] == "connect":
            raise httpx.ConnectError("down")
        return httpx.Response(403, json={"type": "error", "error": {"type": "permission_error", "message": "Workspace selection is required"}})

    _serve(monkeypatch, handler)
    with pytest.raises(decision.Unavailable, match="Workspace selection is required"):
        asyncio.run(decision.choose("state", {"A": "only"}))
    mode["fail"] = "connect"
    with pytest.raises(decision.Unavailable, match="unreachable"):
        asyncio.run(decision.choose("state", {"A": "only"}))
    # One alert for the token, whatever the failure.
    assert len(sent) == 1 and "Workspace selection is required" in sent[0]["text"]
    assert asyncio.run(voice._estimate_seconds(load_config(), "lights")) is None


def test_device_sign_in_asks_for_an_org_scoped_token(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"device_code": "d", "user_code": "u", "expires_in": 600, "interval": 5, "verification_uri_complete": "/x"})

    _serve(monkeypatch, handler)
    dec = load_config().decision
    asyncio.run(decision.start_login(dec))
    assert seen == [{"client_id": dec.refresh.client_id, "supports_org_scope": True}]


def test_a_voice_request_carries_the_latest_conversations(monkeypatch, admin, member):
    from pris.channels import voice
    from pris.core import runtime

    raw = json.loads(CONFIG_PATH.read_text())
    before = copy.deepcopy(raw)
    raw["voice"]["admin"] = True
    raw["channels"]["voice"]["new_probability"] = None
    save_config(raw)
    cfg = load_config()

    def conversation(user_id: str, source: str, answer: str) -> str:
        cid = str(uuid.uuid4())
        db.create_conversation(cid, source, user_id, "probe", "m")
        db.append_event(cid, {"type": "user", "text": "how do I sing here?"})
        db.append_event(cid, {"type": "text", "agent": None, "text": answer})
        return cid

    conversation(admin.id, "web", "x" * voice.RECENT_CHARS_EACH + " pair the TV with the V9")
    conversation(member.id, "web", "BIA-ONLY")
    conversation(admin.id, "cron", "CRON-ONLY")

    started: list[tuple[str, dict]] = []

    async def fake_start(c, cid, **kw):
        if db.get_conversation(cid) is None:
            db.create_conversation(cid, "voice", "voice", "probe", "m")
        else:
            db.touch_conversation(cid, "m")
        started.append((cid, kw))
        return runtime.Started(cid, 0, False, {}, "m", "low")

    db.set_chat_state("voice", clear_conversation=True)
    monkeypatch.setattr(voice, "_slots", {})
    monkeypatch.setattr(voice, "_last_conv_id", None)
    monkeypatch.setattr(decision, "pick_effort", lambda *a: asyncio.sleep(0, result="low"))
    monkeypatch.setattr(voice, "_estimate_seconds", lambda *a: asyncio.sleep(0, result=5))
    monkeypatch.setattr(voice, "stop_turn", lambda cid: asyncio.sleep(0, result=True))
    monkeypatch.setattr(voice, "start_or_steer", fake_start)
    monkeypatch.setattr(voice, "_collect_and_notify", lambda c, s: asyncio.sleep(0))

    async def play():
        await voice._begin_turn(cfg, "how do I connect that V9?", stream_mode=False)
        cid, kw = started[-1]
        assert "pair the TV with the V9" in kw["prompt"] and kw["prompt"].endswith("how do I connect that V9?")
        assert "BIA-ONLY" not in kw["prompt"] and "CRON-ONLY" not in kw["prompt"]
        assert kw["user_event"]["text"] == kw["title"] == "how do I connect that V9?"

        # Restarted at once: the merged request has the same conversations, given once.
        await voice._begin_turn(cfg, "over bluetooth", stream_mode=False)
        merged = started[-1][1]["prompt"]
        assert started[-1][0] == cid and merged.count("pair the TV with the V9") == 1
        assert merged.endswith("how do I connect that V9? over bluetooth")

        # The conversation goes on: only what happened elsewhere since then is new to it.
        voice._slots[cid].answered_at = 1.0
        await voice._begin_turn(cfg, "and now?", stream_mode=False)
        assert started[-1][0] == cid and started[-1][1]["prompt"] == "and now?"
        voice._slots[cid].answered_at = 1.0
        conversation(admin.id, "telegram", "the cable is in the lab")
        await voice._begin_turn(cfg, "where is it?", stream_mode=False)
        assert "the cable is in the lab" in started[-1][1]["prompt"] and "V9" not in started[-1][1]["prompt"]

    try:
        asyncio.run(play())
        # Without voice.admin the speaker has only what was said by voice.
        raw["voice"]["admin"] = False
        save_config(raw)
        assert "V9" not in voice._recent_conversations(load_config(), str(uuid.uuid4()))
    finally:
        save_config(before)
