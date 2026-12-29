"""/btw: a read-only, unsaved question beside a conversation. The CLI is faked; its options are what is tested."""
import asyncio
import base64
import dataclasses
import json
import re
import time
import types
import uuid
from pathlib import Path

import pytest
from claude_agent_sdk import (
    AssistantMessage, PermissionResultAllow, PermissionResultDeny, ResultMessage, StreamEvent, ThinkingBlock,
    ToolResultBlock, ToolUseBlock, UserMessage,
)

from pris.channels.telegram import bot as tg_bot
from pris.core import agent, commands, db, runtime, users
from pris.core.config import SubagentProfile, TurnProfile, load_config

USAGE = {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 11}


@pytest.fixture
def cli(monkeypatch):
    """Stands in for the CLI: records what it was given and answers "Forty two"."""
    seen = types.SimpleNamespace(clients=[], hang=False, total_cost=0.75)

    class FakeClient:
        def __init__(self, options):
            self.options = options
            self.interrupted = asyncio.Event()
            self.closed = False
            seen.clients.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            self.closed = True

        async def query(self, prompt):
            async for message in prompt:
                self.prompt = message["message"]["content"][-1]["text"]

        async def interrupt(self):
            self.interrupted.set()

        async def receive_response(self):
            for text in ("Forty ", "two"):
                yield StreamEvent(
                    uuid="u", session_id="s",
                    event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
                )
            if seen.hang:
                await self.interrupted.wait()
            yield ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s",
                total_cost_usd=seen.total_cost, usage=USAGE, result="Forty two",
            )

    monkeypatch.setattr(agent, "ClaudeSDKClient", FakeClient)
    return seen


def conversation(user, source="web", cost=0.5) -> str:
    """A conversation whose CLI session has a transcript with a saved cost."""
    cid = str(uuid.uuid4())
    db.create_conversation(cid, source, user.id, "asked about", "m-conv")
    db.set_conversation_model(cid, "m-conv")
    db.append_event(cid, {"type": "user", "text": "hi", "images": [], "files": [], "at": time.time()})
    path = agent._transcript(db.get_conversation(cid)["session_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"type": "cost-state", "totalCostUSD": 0.1}) + "\n"
        + json.dumps({"type": "user"}) + "\n"
        + json.dumps({"type": "cost-state", "totalCostUSD": cost}) + "\n",
        encoding="utf-8",
    )
    return cid


def usage_rows(cid):
    return [dict(r) for r in db._conn.execute("SELECT * FROM usage WHERE conversation_id = ?", (cid,))]


def sse(response):
    return [json.loads(frame.removeprefix("data: ")) for frame in response.text.split("\n\n") if frame]


def test_btw_is_a_command_for_every_user(admin_client, member_client):
    for client in (admin_client, member_client):
        assert "btw" in [c["name"] for c in client.get("/api/commands").json()]


def test_the_web_route_streams_an_answer_and_stores_nothing(cli, admin, admin_client):
    cid = conversation(admin)
    before = db.get_conversation(cid)
    response = admin_client.post(f"/api/conversations/{cid}/btw", json={
        "question": "and the second?", "earlier": [{"question": "what first?", "answer": "the hose"}],
    })
    assert response.status_code == 200
    events = sse(response)
    assert [e["text"] for e in events if e["type"] == "delta"] == ["Forty ", "two"]
    assert events[-1] == {"type": "done", "text": "Forty two"}
    client, = cli.clients
    assert "what first?" in client.prompt and "the hose" in client.prompt and "and the second?" in client.prompt
    assert client.closed
    assert db.event_count(cid) == 1 and db.get_conversation(cid) == before
    assert not (runtime.CONVERSATIONS_DIR / cid / "system_prompt.md").exists()
    row, = usage_rows(cid)
    assert (row["source"], row["user_id"], row["model"]) == ("web", admin.id, "m-conv")
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["cache_creation_tokens"]) == (7, 3, 11, 0)
    # The CLI's total starts at what the session had saved.
    assert row["cost_usd"] == pytest.approx(0.25)


def test_the_query_forks_without_saving_and_only_reads(cli, admin, admin_client):
    cid = conversation(admin)
    assert admin_client.post(f"/api/conversations/{cid}/btw", json={"question": "q"}).status_code == 200
    options = cli.clients[0].options
    assert options.resume == db.get_conversation(cid)["session_id"] and options.fork_session
    assert options.extra_args == {"no-session-persistence": None}
    assert options.allowed_tools == [] and options.skills is None and options.permission_mode == "default"
    hook, = options.hooks["PreToolUse"]
    for name in ("Read", "Grep", "Glob", "WebSearch", "WebFetch", "mcp__pris__session_search"):
        assert asyncio.run(hook.hooks[0]({"tool_name": name}, None, None)) == {}
        assert isinstance(asyncio.run(options.can_use_tool(name, {}, None)), PermissionResultAllow)
    for name in ("Bash", "Write", "Edit", "Agent", "Workflow", "Skill", "mcp__pris__cron_add", "mcp__home__turn_on"):
        out = asyncio.run(hook.hooks[0]({"tool_name": name}, None, None))["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny", name
        assert isinstance(asyncio.run(options.can_use_tool(name, {}, None)), PermissionResultDeny), name


def test_the_web_route_serves_only_the_callers_conversation(cli, admin, admin_client, member_client, unlinked_client):
    cid = conversation(admin)
    body = {"question": "q"}
    assert member_client.post(f"/api/conversations/{cid}/btw", json=body).status_code == 404
    assert admin_client.post(f"/api/conversations/{uuid.uuid4()}/btw", json=body).status_code == 404
    assert unlinked_client.post(f"/api/conversations/{cid}/btw", json=body).status_code == 403
    assert admin_client.post(f"/api/conversations/{cid}/btw", json={"question": "  "}).status_code == 400
    empty = str(uuid.uuid4())
    db.create_conversation(empty, "web", admin.id, "no turn yet", "m")
    assert admin_client.post(f"/api/conversations/{empty}/btw", json=body).status_code == 409
    assert cli.clients == []


def test_sent_as_a_message_btw_reaches_no_turn(cli, admin, admin_client):
    cid = conversation(admin)
    response = admin_client.post("/api/chat", json={"conversation_id": cid, "message": "/btw what"})
    assert response.status_code == 400 and db.event_count(cid) == 1 and cid not in runtime.RUNS


def test_closing_interrupts_the_query_and_beside_a_turn_nothing_is_steered(cli, admin):
    cli.hang = True
    cid = conversation(admin)
    profile = TurnProfile("m-running", "high", SubagentProfile("m-sub", "low"), None)
    turn = types.SimpleNamespace(channel="web", finished=False, profile=profile, pending=[])

    async def ask_and_leave():
        runtime.RUNS[cid] = types.SimpleNamespace(turn=turn)
        events = runtime.side_question(
            load_config(), cid, source="web", actor=users.actor_for_user(admin), question="q", earlier=[],
            model=None, effort=None, own_chat=True,
        )
        first = await anext(events)
        await events.aclose()
        await asyncio.wait_for(asyncio.gather(*runtime._SIDE), 2)
        return first

    assert asyncio.run(ask_and_leave())["type"] == "delta"
    client, = cli.clients
    assert client.interrupted.is_set() and client.closed and client.options.model == "m-running"
    assert turn.pending == [] and db.event_count(cid) == 1 and runtime._SIDE == {}
    assert usage_rows(cid)[0]["model"] == "m-running"


def test_shutdown_interrupts_the_side_questions(cli, admin):
    cli.hang = True
    cid = conversation(admin)

    async def ask_then_shut_down():
        events = runtime.side_question(
            load_config(), cid, source="web", actor=users.actor_for_user(admin), question="q", earlier=[],
            model=None, effort=None, own_chat=True,
        )
        await anext(events)
        await asyncio.wait_for(runtime.stop_side_questions(), 2)
        return [event async for event in events][-1]

    assert asyncio.run(ask_then_shut_down())["type"] == "done"
    assert cli.clients[0].interrupted.is_set() and cli.clients[0].closed and runtime._SIDE == {}


def telegram_dispatcher(monkeypatch, topics=False):
    cfg = load_config()
    cfg_with_tg = dataclasses.replace(
        cfg, telegram=dataclasses.replace(cfg.telegram, bot_token="123456:TESTTOKEN", topics=topics)
    )
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg_with_tg)
    sent = []

    async def call(bot, method, request_timeout=None):
        sent.append(method)
        return types.SimpleNamespace(message_id=900 + len(sent))

    async def typing(bot, **kwargs):
        return True

    monkeypatch.setattr(tg_bot.Bot, "__call__", call)
    monkeypatch.setattr(tg_bot.Bot, "send_chat_action", typing)
    _, dp = tg_bot.build_telegram_bot(cfg_with_tg)
    handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
    return handlers, sent


def telegram_message(user, chat_id, **fields):
    return types.SimpleNamespace(**{
        "message_id": 501, "text": None, "caption": None, "from_user": types.SimpleNamespace(id=int(user.telegram_id)),
        "chat": types.SimpleNamespace(id=chat_id, type="private"), "is_topic_message": False, "message_thread_id": None,
        "quote": None, "reply_to_message": None, "media_group_id": None,
        "answer": lambda text, reply_markup=None: types.SimpleNamespace(text=text),
    } | fields)


def test_telegram_btw_replies_without_a_turn(cli, admin, monkeypatch):
    handlers, sent = telegram_dispatcher(monkeypatch)
    cid = conversation(admin, "telegram")
    other = conversation(admin, "telegram")
    db.set_chat_state("7001", active_conversation_id=cid)
    asyncio.run(handlers["handle_command"](telegram_message(admin, 7001, text="/btw why?")))
    reply, = sent
    assert reply.rich_message.markdown == "Forty two" and reply.reply_parameters.message_id == 501
    assert "why?" in cli.clients[0].prompt and db.event_count(cid) == 1 and cid not in runtime.RUNS
    assert usage_rows(cid)[0]["source"] == "telegram"

    # A reply to a message of another session asks about that one; the chat stays where it was.
    db.add_telegram_message("7001", 444, other)
    quoted = types.SimpleNamespace(message_id=444, text="the old answer", caption=None)
    asyncio.run(handlers["handle_command"](telegram_message(admin, 7001, text="/btw and this?", reply_to_message=quoted)))
    assert "the old answer" in cli.clients[1].prompt and usage_rows(other)
    assert db.get_chat_state("7001")["active_conversation_id"] == cid


def test_telegram_btw_refusals(cli, admin, monkeypatch):
    handlers, sent = telegram_dispatcher(monkeypatch)
    asyncio.run(handlers["handle_command"](telegram_message(admin, 7002, text="/btw why?")))
    asyncio.run(handlers["handle_command"](telegram_message(admin, 7002, text="/btw")))
    asyncio.run(handlers["handle_message"](telegram_message(admin, 7002, caption="/btw what is this?")))
    assert [m.text for m in sent] == [
        "nothing to ask about yet: send a message first.", "usage: /btw <question>", "/btw takes text only.",
    ]
    handlers, sent = telegram_dispatcher(monkeypatch, topics=True)
    asyncio.run(handlers["handle_command"](telegram_message(admin, 7002, text="/btw why?")))
    assert [m.text for m in sent] == ["turns run in topics here: send /btw in the topic."]
    assert cli.clients == []


def test_btw_is_listed_among_the_known_commands(member):
    assert "btw" in {name for name, _ in commands.commands_for(users.actor_for_user(member))}


def test_attachments_go_with_the_question_and_are_enough_on_their_own(cli, admin, admin_client, monkeypatch):
    seen = {}

    class Reading(agent.ClaudeSDKClient):
        async def query(self, prompt):
            async for message in prompt:
                content = message["message"]["content"]
                self.prompt = content[-1]["text"]
            seen["images"] = content[:-1]
            seen["path"] = Path(re.search(r"^- (\S+) \(uploaded as notes\.txt\)$", self.prompt, re.M).group(1))
            seen["file"] = seen["path"].read_bytes()

    monkeypatch.setattr(agent, "ClaudeSDKClient", Reading)
    cid = conversation(admin)
    data = base64.b64encode(b"soil is dry").decode()
    response = admin_client.post(f"/api/conversations/{cid}/btw", json={
        "question": "", "images": [{"media_type": "image/png", "data": data}],
        "files": [{"name": "notes.txt", "data": data}],
    })
    assert response.status_code == 200 and sse(response)[-1]["type"] == "done"
    assert seen["images"] == [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}]
    # The file is there for the query to read and gone with it: the conversation keeps none.
    assert seen["file"] == b"soil is dry" and seen["path"].suffix == ".txt" and not seen["path"].exists()
    assert not list((runtime.CONVERSATIONS_DIR / cid / "uploads").iterdir())
    assert db.event_count(cid) == 1


def test_a_numbered_image_is_named_to_the_model(cli, admin, admin_client, monkeypatch):
    seen = {}

    class Reading(agent.ClaudeSDKClient):
        async def query(self, prompt):
            async for message in prompt:
                *seen["images"], text = message["message"]["content"]
                self.prompt = seen["text"] = text["text"]

    monkeypatch.setattr(agent, "ClaudeSDKClient", Reading)
    data = base64.b64encode(b"soil").decode()
    response = admin_client.post(f"/api/conversations/{conversation(admin)}/btw", json={
        "question": "[Image #2] what is it?", "images": [{"media_type": "image/png", "data": data, "number": 2}],
    })
    assert response.status_code == 200 and sse(response)[-1]["type"] == "done"
    assert "Attached images, in order: [Image #2]" in seen["text"]
    assert seen["images"][0]["source"] == {"type": "base64", "media_type": "image/png", "data": data}


def test_the_web_side_question_reports_its_steps_and_shows_images(cli, admin, admin_client, monkeypatch):
    png = base64.b64encode(b"png").decode()

    class Calling(agent.ClaudeSDKClient):
        async def receive_response(self):
            (Path(self.options.env["PRIS_OUT_DIR"]) / "chart.png").write_bytes(b"png")
            yield AssistantMessage(model="m", content=[
                ThinkingBlock(thinking="Look first.", signature="s"),
                ToolUseBlock(id="t1", name="Bash", input={"command": "rm x"}),
                ToolUseBlock(id="t2", name="Read", input={"file_path": "/x.png"}),
                ToolUseBlock(id="t3", name="mcp__pris__show_image", input={"path": "/chart.png"}),
            ])
            yield UserMessage(content=[
                ToolResultBlock(tool_use_id="t1", content="Refused", is_error=True),
                ToolResultBlock(tool_use_id="t2", content=[
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png}},
                ]),
                ToolResultBlock(tool_use_id="t3", content=json.dumps({"filename": "chart.png", "caption": "Rain"})),
                # A result of the history the query resumes, not of a call made here.
                ToolResultBlock(tool_use_id="earlier", content="x"),
            ])
            async for message in super().receive_response():
                yield message

    monkeypatch.setattr(agent, "ClaudeSDKClient", Calling)
    cid = conversation(admin)
    events = sse(admin_client.post(f"/api/conversations/{cid}/btw", json={"question": "chart?"}))
    assert [e["type"] for e in events[:7]] == ["thinking", "tool_use", "tool_use", "tool_use", "tool_result",
                                               "tool_result", "tool_result"]
    refused, read, shown = events[4:7]
    assert refused["is_error"] and refused["images"] == []
    assert read["images"] == [f"data:image/png;base64,{png}"]
    assert shown["shown"] == {"filename": "chart.png", "caption": "Rain", "url": f"data:image/png;base64,{png}"}
    assert "earlier" not in [e.get("tool_use_id") for e in events]
    assert db.event_count(cid) == 1 and not list((runtime.CONVERSATIONS_DIR / cid / "out").iterdir())


@pytest.mark.parametrize("source, allowed", [("web", True), ("telegram", False)])
def test_show_image_works_in_a_side_question_on_the_web_alone(cli, admin, source, allowed):
    cid = conversation(admin, source)

    async def ask():
        return [event async for event in runtime.side_question(
            load_config(), cid, source=source, actor=users.actor_for_user(admin), question="q", earlier=[],
            model=None, effort=None, own_chat=True,
        )]

    asyncio.run(ask())
    client, = cli.clients
    result = asyncio.run(client.options.can_use_tool("mcp__pris__show_image", {}, None))
    assert isinstance(result, PermissionResultAllow if allowed else PermissionResultDeny)
    assert ("mcp__pris__show_image" in client.prompt) is allowed
