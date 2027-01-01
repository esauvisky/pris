import asyncio
import json
import sys
import time
import uuid

import pytest

from pris.core import agent, db, runtime, tool_pins, users
from pris.core.config import SubagentProfile, TurnProfile, load_config

ECHO_SERVER = '''
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "tools/list":
        tools = [{"name": n, "description": n, "inputSchema": {"type": "object"}} for n in ("one", "two")]
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"tools": tools}}), flush=True)
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"echo": m["params"]}}), flush=True)
'''


def test_the_relay_marks_pinned_tools_and_passes_the_rest_on(tmp_path):
    job = {"server": {"command": sys.executable, "args": ["-c", ECHO_SERVER]}, "pinned": ["two"], "door": None, "catalog": str(tmp_path / "c" / "x.json")}
    sent = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"a": "ç"}}]

    async def play():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(agent.RELAY), json.dumps(job), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate("".join(json.dumps(m) + "\n" for m in sent).encode()), 20)
        return [json.loads(line) for line in out.splitlines()], proc.returncode

    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "x.json").write_text('{"elsewhere": {"description": "", "chars": 1}, "one": {"description": "old", "chars": 1}}')
    (listed, called), code = asyncio.run(play())
    assert [t["_meta"]["anthropic/alwaysLoad"] for t in listed["result"]["tools"]] == [False, True]
    assert called["result"] == {"echo": {"a": "ç"}} and code == 0
    catalog = json.loads((tmp_path / "c" / "x.json").read_text())
    assert set(catalog) == {"elsewhere", "one", "two"} and catalog["one"]["description"] == "one"


def options(admin, conversation_id, on_demand: bool):
    profile = TurnProfile(
        model="m", effort="low", subagent=SubagentProfile(model="m", effort="low"), sampling=None, tools_on_demand=on_demand,
    )
    return agent._options(
        load_config(), conversation_id, conversation_id, None, users.actor_for_user(admin), "telegram", profile,
        runtime.ensure_conv_dirs(conversation_id), None, True,
    )


def test_the_choice_is_frozen_when_a_conversation_starts(admin, monkeypatch):
    monkeypatch.setattr(tool_pins, "pinned", lambda channel: ["mcp__pris__session_search"])
    cid, old = str(uuid.uuid4()), str(uuid.uuid4())
    first = options(admin, cid, True)
    job = json.loads(first.mcp_servers["pris"]["args"][-1])
    assert job["pinned"] == ["session_search"] and first.mcp_servers["pris"]["alwaysLoad"] is True
    assert first.mcp_servers["example-stdio"]["alwaysLoad"] is False
    assert "ToolSearch" in first.tools and "ToolSearch" in first.agents["worker"].tools and first.env["ENABLE_TOOL_SEARCH"] == "true"

    assert options(admin, old, False).tools == agent.TOOLS
    monkeypatch.setattr(agent, "cli_session_exists", lambda session_id: True)
    monkeypatch.setattr(tool_pins, "pinned", lambda channel: [])
    assert options(admin, cid, False).mcp_servers == first.mcp_servers
    assert options(admin, old, True).tools == agent.TOOLS


def test_evidence_counts_conversations_and_skills_loaded_first(admin):
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "webhook", admin.id, "t", "m")
    for name in ("Skill", "mcp__s__used", "mcp__s__used"):
        db.audit(cid, admin.id, None, name, {}, None, None, 1)
        time.sleep(0.002)
    db.audit(cid, admin.id, "sub", "mcp__s__idle", {}, None, None, 1)
    catalog = {n: {"description": "", "chars": 260} for n in ("mcp__s__used", "mcp__s__idle")}
    text = tool_pins._evidence("webhook", catalog, time.time())
    assert "mcp__s__used: 100 tokens; used in 1/1/1 conversations, 2 calls" in text and "loaded first in 1 of 1" in text
    assert "never used in 90 days: mcp__s__idle" in text


def test_an_answer_with_unknown_tools_or_channels_is_refused():
    catalog = {"mcp__s__a": {}}
    assert tool_pins._parse('ok {"voice": {"mcp__s__a": "why"}}', ["voice"], catalog) == {"voice": {"mcp__s__a": "why"}}
    for bad in ('{"voice": {"mcp__s__b": "x"}}', '{"web": {}}', "no"):
        with pytest.raises(ValueError):
            tool_pins._parse(bad, ["voice"], catalog)


def test_a_closed_server_offers_one_tool_until_it_is_opened_and_stays_open(tmp_path):
    started, marker = tmp_path / "started", tmp_path / "open-x"
    server = f"open({str(started)!r}, 'w').close()\n" + ECHO_SERVER
    job = {
        "server": {"command": sys.executable, "args": ["-c", server.replace('"echo": m["params"]', '"instructions": "HOW", "echo": 1')]},
        "pinned": [], "catalog": str(tmp_path / "x.json"), "door": {"description": "D", "opened": "OPENED", "marker": str(marker)},
    }
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1"}}
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}

    async def play(*steps):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(agent.RELAY), json.dumps(job), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        replies = []
        for step in steps:
            proc.stdin.write(json.dumps(step).encode() + b"\n")
            while True:
                reply = json.loads(await asyncio.wait_for(proc.stdout.readline(), 20))
                replies.append(reply)
                if "id" in reply:
                    break
        was_started = started.exists()
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 20)
        return replies, was_started

    replies, was_started = asyncio.run(play(hello, listing))
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["open"] and not was_started and not marker.exists()
    call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "open", "arguments": {}}}
    replies, _ = asyncio.run(play(hello, call, listing))
    assert replies[1]["method"] == "notifications/tools/list_changed"
    assert replies[2]["result"]["content"][0]["text"] == "OPENED\n\nHOW"
    assert [t["name"] for t in replies[3]["result"]["tools"]] == ["one", "two"] and marker.exists()
    replies, _ = asyncio.run(play(hello, listing))
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["one", "two"]


def test_a_closed_server_that_does_not_answer_says_so_and_can_be_tried_again(tmp_path):
    job = {
        "server": {"type": "http", "url": "http://127.0.0.1:9/mcp"}, "pinned": [], "catalog": str(tmp_path / "x.json"),
        "door": {"description": "D", "opened": "O", "marker": str(tmp_path / "open-x")},
    }
    sent = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1"}}] + [
        {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "open"}} for i in (2, 3)
    ]

    async def play():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(agent.RELAY), json.dumps(job),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate("".join(json.dumps(m) + "\n" for m in sent).encode()), 30)
        return [json.loads(line) for line in out.splitlines()]

    _, first, second = asyncio.run(play())
    assert first["result"]["isError"] and second["result"]["isError"] and not (tmp_path / "open-x").exists()
