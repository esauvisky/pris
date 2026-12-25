"""The subagents and workflow runs the rail shows under a conversation."""

import asyncio
import json
import uuid

from pris.core import db, runtime, workflows
from pris.core.config import CLAUDE_CONFIG_DIR


def _conversation(user) -> str:
    cid = uuid.uuid4().hex
    db.create_conversation(cid, "web", user.id, "Agents", "m1")
    return cid


def _task(phase, task_id, call, **changed) -> dict:
    return {
        "type": "task", "phase": phase, "task_id": task_id, "tool_use_id": call, "task_type": None, "description": None,
        "status": "running", "last_tool": None, "summary": None, "workflow_name": None, "workflow": None,
    } | changed


def _play(cid, *events) -> runtime.Run:
    run = runtime.Run(turn=None)

    async def play():
        for event in events:
            await runtime._record_agents(cid, run, event)

    asyncio.run(play())
    return run


def _subagent_files(agent_id: str, model: str) -> None:
    folder = CLAUDE_CONFIG_DIR / "projects" / "-w" / uuid.uuid4().hex / "subagents"
    folder.mkdir(parents=True)
    (folder / f"agent-{agent_id}.meta.json").write_text(json.dumps({"agentType": "worker", "model": model}), encoding="utf-8")
    rows = [
        {"type": "user", "message": {"content": "Look at the beds"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "The north bed is dry."}]}},
    ]
    (folder / f"agent-{agent_id}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _listed(client, cid) -> list[dict]:
    return next(row for row in client.get("/api/conversations").json() if row["id"] == cid)["agents"]


def test_a_subagent_runs_and_ends(admin, admin_client, member_client):
    cid, task = _conversation(admin), uuid.uuid4().hex
    call = {"type": "tool_use", "agent": None, "id": "t1", "name": "Agent", "input": {"subagent_type": "worker", "prompt": "Look"}}
    started = _task("started", task, "t1", task_type="local_agent", description="Check the beds")
    _play(cid, call, started)
    [agent] = _listed(admin_client, cid)
    assert (agent["label"], agent["agent_type"], agent["state"], agent["model"]) == ("Check the beds", "worker", "running", None)
    assert admin_client.get(f"/api/conversations/{cid}/agents/{task}").json() == {"state": "running", "events": [], "result": None}

    _subagent_files(task, "claude-x")
    _play(cid, call, started, _task("progress", task, "t1", description="Check the beds"), _task("done", task, "t1", status="completed"))
    [agent] = _listed(admin_client, cid)
    assert agent["state"] == "done" and agent["model"] == "claude-x" and agent["ended_at"] >= agent["started_at"]
    shown = admin_client.get(f"/api/conversations/{cid}/agents/{task}").json()
    assert [(e["type"], e["text"]) for e in shown["events"]] == [("user", "Look at the beds"), ("text", "The north bed is dry.")]
    # Somebody else's conversation, and a subagent of another one.
    assert member_client.get(f"/api/conversations/{cid}/agents/{task}").status_code == 404
    assert admin_client.get(f"/api/conversations/{_conversation(admin)}/agents/{task}").status_code == 404


def test_a_workflow_keeps_the_newest_state_of_its_agents(admin, admin_client):
    cid = _conversation(admin)
    one = {"index": 1, "label": "scan", "state": "running", "tool": None}
    _play(
        cid,
        _task("started", "w1", "t2", task_type="local_workflow", description="Scan it", workflow_name="audit"),
        {"type": "tool_result", "agent": None, "tool_use_id": "t2", "is_error": False, "content": "Task ID: w1\nRun ID: wf_ab-1\n", "images": []},
        _task("progress", "w1", "t2", workflow=[one, {"index": 10, "label": "check", "state": "queued", "tool": None}, one | {"index": 2}]),
        _task("progress", "w1", "t2", workflow=[one | {"state": "done", "tool": "Read"}]),
    )
    [run] = _listed(admin_client, cid)
    assert (run["kind"], run["label"], run["run_id"], run["state"]) == ("workflow", "audit", "wf_ab-1", "running")
    assert [(a["index"], a["state"]) for a in run["agents"]] == [(1, "done"), (2, "running"), (10, "queued")]


def test_background_commands_are_no_agents(admin):
    cid = _conversation(admin)
    _play(cid, _task("started", "b1", "t3", task_type="local_bash", description="Sleep"), _task("done", "b1", "t3", status="completed"))
    assert db.list_agents([cid]) == {}


def test_what_a_turn_leaves_is_stopped_and_the_next_turn_starts_empty(admin):
    cid = _conversation(admin)
    for task in ("a1", "a2"):
        db.start_agent(cid, task, "subagent", task, None)
    db.end_agent(cid, "a1", "done")
    db.stop_agents(cid)
    assert [a["state"] for a in db.list_agents([cid])[cid]] == ["done", "stopped"]
    # A subagent sent another message runs on.
    db.start_agent(cid, "a1", "subagent", "a1", None)
    assert db.get_agent(cid, "a1")["state"] == "running"
    db.clear_active_turns()
    assert db.get_agent(cid, "a1")["state"] == "stopped"
    db.clear_agents(cid)
    assert db.list_agents([cid]) == {}


def test_an_agent_id_names_no_path():
    for bad in ("../x", "a/b", "*"):
        try:
            workflows.read_subagent(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
