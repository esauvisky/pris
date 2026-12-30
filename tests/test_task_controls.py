"""Stopping one running task of a turn, or sending it to the background, from the web chat and the admin panel."""
import asyncio
import time
import types
import uuid

import pytest
from claude_agent_sdk import SystemMessage, TaskNotificationMessage, TaskStartedMessage

from pris.core import db, runtime, users
from test_agent_background import FakeClient, _collect, _result, _tasks, _turn, _until


class FakeTurn:
    channel, started_at, interrupting, finished, failed = "web", time.time(), False, False, None
    profile = types.SimpleNamespace(model="m", effort="low")

    def __init__(self, user):
        self.actor = users.Actor(user.id, user.name, True, None)
        self.asked = []
        self.waits = True

    async def stop_task(self, task_id):
        self.asked.append(("stop", task_id))

    async def background_task(self, tool_use_id):
        self.asked.append(("background", tool_use_id))
        return self.waits


@pytest.fixture
def running(admin):
    """A conversation whose turn waits on a shell command the CLI has reported as a task."""
    cid = uuid.uuid4().hex
    db.create_conversation(cid, "web", admin.id, "Tasks", "m1")
    run = types.SimpleNamespace(turn=FakeTurn(admin), stop_requested=False, active_tasks={})
    runtime.RUNS[cid] = run
    runtime._update_active_tasks(run.active_tasks, {
        "type": "tool_use", "agent": None, "id": "t1", "name": "Bash", "input": {"command": "make", "description": "Build it"},
    })
    yield cid, run
    del runtime.RUNS[cid]


def _report(run, phase="started", status="running"):
    runtime._update_active_tasks(run.active_tasks, {
        "type": "task", "phase": phase, "task_id": "b1", "tool_use_id": "t1", "task_type": "local_bash", "description": "Build it",
        "status": status, "last_tool": None, "summary": None, "workflow_name": None, "workflow": None,
    })


def _listed(client, cid):
    turns = client.get("/api/admin/status").json()["running_turns"]
    [task] = next(t for t in turns if t["conversation_id"] == cid)["active_tasks"]
    return task


def test_the_owner_stops_a_task_or_sends_it_to_the_background(running, admin_client, member_client):
    cid, run = running
    _report(run)
    url = f"/api/conversations/{cid}/tasks/b1"
    assert admin_client.post(f"{url}/background").status_code == 204
    assert admin_client.post(f"{url}/stop").status_code == 204
    # The CLI takes the task's id for one and the call's for the other.
    assert run.turn.asked == [("background", "t1"), ("stop", "b1")]
    run.turn.waits = False
    assert admin_client.post(f"{url}/background").status_code == 409
    assert member_client.post(f"{url}/stop").status_code == 404
    assert member_client.post(f"{url}/background").status_code == 404
    _report(run, "done", "completed")
    assert admin_client.post(f"{url}/stop").status_code == 409


def test_the_admin_panel_stops_a_task_once_the_cli_reports_it(running, admin_client, member_client):
    cid, run = running
    assert _listed(admin_client, cid)["stoppable"] is False
    _report(run)
    task = _listed(admin_client, cid)
    assert (task["id"], task["stoppable"]) == ("b1", True)
    url = f"/api/admin/turns/{cid}/tasks/b1/stop"
    assert member_client.post(url).status_code in (401, 403, 404)
    assert admin_client.post(url).json() == {"stopped": True, "task_id": "b1"}
    assert run.turn.asked == [("stop", "b1")]


def _started(task_id, task_type):
    return TaskStartedMessage(
        subtype="task_started", data={"workflow_name": None}, task_id=task_id, description="x", uuid="u", session_id="s", tool_use_id="t", task_type=task_type,
    )


def _ended(task_id, status):
    return TaskNotificationMessage(
        subtype="task_notification", data={}, task_id=task_id, status=status, output_file="", summary="x", uuid="u", session_id="s",
    )


def _play_a_stop(monkeypatch, task_type, status):
    """A turn that answered and waits for one task, which a person stops. Returns whether it ended on its own."""
    async def stop_task(self, task_id):
        for message in (_ended(task_id, status), _tasks()):
            self.stream.put_nowait(message)

    monkeypatch.setattr(FakeClient, "stop_task", stop_task, raising=False)
    turn, clients = _turn(monkeypatch)

    async def run():
        seen = []
        consumer = asyncio.create_task(_collect(turn.events(), seen))
        await turn.ready.wait()
        for message in (_started("b1", task_type), _tasks("b1"), _result("started")):
            clients[0].stream.put_nowait(message)
        await _until(lambda: any(e.get("result") == "started" for e in seen))
        await turn.stop_task("b1")
        await asyncio.wait({consumer}, timeout=0.2)
        alone = turn.finished
        if not alone:
            clients[0].stream.put_nowait(_result("woken"))
        await asyncio.wait_for(consumer, 2)
        return alone, [e["result"] for e in seen if e["type"] == "result"]

    return asyncio.run(run())


@pytest.mark.parametrize("task_type", ["local_bash", "local_workflow"])
def test_a_turn_ends_when_the_last_task_it_waits_for_is_stopped(monkeypatch, task_type):
    assert _play_a_stop(monkeypatch, task_type, "stopped") == (True, ["started"])


def test_a_turn_waits_for_the_answer_the_cli_gives(monkeypatch):
    # To the stop of a subagent, and to a command that ended by itself before the stop reached it.
    assert _play_a_stop(monkeypatch, "local_agent", "stopped") == (False, ["started", "woken"])
    assert _play_a_stop(monkeypatch, "local_bash", "completed") == (False, ["started", "woken"])


def test_a_stop_while_the_model_answers_does_not_cut_the_answer(monkeypatch):
    async def stop_task(self, task_id):
        for message in (_ended(task_id, "stopped"), _tasks(), _result("woken")):
            self.stream.put_nowait(message)

    monkeypatch.setattr(FakeClient, "stop_task", stop_task, raising=False)
    turn, clients = _turn(monkeypatch)
    monkeypatch.setattr(db, "set_conversation_session", lambda *args, **kwargs: None)
    init = SystemMessage(subtype="init", data={"session_id": "s", "mcp_servers": []})

    async def run():
        seen = []
        consumer = asyncio.create_task(_collect(turn.events(), seen))
        await turn.ready.wait()
        for message in (_tasks("b1", "b2"), _result("started"), _tasks("b2"), init):
            clients[0].stream.put_nowait(message)
        await _until(lambda: turn.background == {"b2"} and not turn.waiting and seen)
        await turn.stop_task("b2")
        await asyncio.wait_for(consumer, 2)
        return [e["result"] for e in seen if e["type"] == "result"]

    assert asyncio.run(run()) == ["started", "woken"]
