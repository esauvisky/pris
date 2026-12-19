"""Turn.events with a fake CLI client: a turn stays open while a background task (a Workflow) runs."""
import asyncio

from claude_agent_sdk import ResultMessage, SystemMessage, TaskProgressMessage

from pris.core import agent
from pris.core.config import CONVERSATIONS_DIR, SubagentProfile, TurnProfile, load_config
from pris.core.users import Actor


class FakeClient:
    def __init__(self, options):
        self.stream: asyncio.Queue = asyncio.Queue()
        self.queries = 0

    async def connect(self):
        pass

    async def query(self, prompt):
        self.queries += 1

    async def receive_messages(self):
        while True:
            yield await self.stream.get()

    async def interrupt(self):
        pass

    async def disconnect(self):
        pass


def _tasks(*ids):
    return SystemMessage(subtype="background_tasks_changed", data={"tasks": [{"task_id": i} for i in ids]})


def _result(text):
    return ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s", result=text,
    )


def _turn(monkeypatch):
    clients = []

    def make(options):
        clients.append(FakeClient(options))
        return clients[0]

    monkeypatch.setattr(agent, "_options", lambda *args: None)
    monkeypatch.setattr(agent, "WARM_CHANNELS", frozenset())
    monkeypatch.setattr(agent, "ClaudeSDKClient", make)
    cfg = load_config()
    conversation = CONVERSATIONS_DIR / "bg-test"
    conversation.mkdir(parents=True, exist_ok=True)
    turn = agent.Turn(
        cfg, "bg-test", "s", None, Actor("u", "Ana", True, None), "telegram",
        TurnProfile(model="m", effort="high", subagent=SubagentProfile(model="s", effort="low"), sampling=None),
        "go", [], conversation,
    )
    return turn, clients


def test_turn_waits_for_background_task(monkeypatch):
    turn, clients = _turn(monkeypatch)

    async def run():
        seen = []
        consumer = asyncio.create_task(_collect(turn.events(), seen))
        await turn.ready.wait()
        client = clients[0]
        for message in (_tasks("w1"), _result("launched")):
            client.stream.put_nowait(message)
        await _until(lambda: any(e.get("result") == "launched" for e in seen))
        assert not turn.finished
        client.stream.put_nowait(_tasks())
        client.stream.put_nowait(_result("done"))
        await consumer
        return seen, client

    seen, client = asyncio.run(run())
    assert [e["result"] for e in seen if e["type"] == "result"] == ["launched", "done"]
    assert turn.finished and client.queries == 1


def test_turn_without_background_task_ends_at_first_result(monkeypatch):
    turn, clients = _turn(monkeypatch)

    async def run():
        seen = []
        consumer = asyncio.create_task(_collect(turn.events(), seen))
        await turn.ready.wait()
        clients[0].stream.put_nowait(_result("only"))
        await consumer
        return seen

    seen = asyncio.run(run())
    assert [e["result"] for e in seen if e["type"] == "result"] == ["only"]
    assert turn.finished


def test_steer_while_waiting_is_sent_at_once(monkeypatch):
    turn, clients = _turn(monkeypatch)
    user_event = {"type": "user", "text": "more"}

    async def run():
        seen = []
        consumer = asyncio.create_task(_collect(turn.events(), seen))
        await turn.ready.wait()
        client = clients[0]
        client.stream.put_nowait(_tasks("w1"))
        client.stream.put_nowait(_result("launched"))
        await _until(lambda: any(e.get("result") == "launched" for e in seen))
        await turn.steer("more", [], user_event)
        assert client.queries == 2
        client.stream.put_nowait(_result("answer"))
        await _until(lambda: any(e.get("result") == "answer" for e in seen))
        assert not turn.finished
        client.stream.put_nowait(_tasks())
        client.stream.put_nowait(_result("done"))
        await consumer
        return seen

    seen = asyncio.run(run())
    assert [e.get("result", e["type"]) for e in seen if e["type"] in ("result", "user")] == [
        "launched", "user", "answer", "done",
    ]


async def _collect(events, seen):
    async for event in events:
        seen.append(event)


async def _until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.01)


def test_a_result_says_whether_the_turn_waits_for_a_background_task(monkeypatch):
    turn, clients = _turn(monkeypatch)

    async def run():
        seen = []
        consumer = asyncio.create_task(_collect(turn.events(), seen))
        await turn.ready.wait()
        client = clients[0]
        for message in (_tasks("w1"), _result("launched")):
            client.stream.put_nowait(message)
        await _until(lambda: any(e.get("result") == "launched" for e in seen))
        client.stream.put_nowait(_tasks())
        client.stream.put_nowait(_result("done"))
        await consumer
        return seen

    seen = asyncio.run(run())
    assert [(e["result"], e["waiting"]) for e in seen if e["type"] == "result"] == [("launched", True), ("done", False)]


def _workflow_progress(*agents):
    """A workflow's progress message as the CLI sends it: every phase and agent so far, each time."""
    rows = [{"type": "workflow_phase", "index": 1, "title": "Look"}]
    rows += [{"type": "workflow_agent", "index": i, "label": f"look:{i}"} | agent for i, agent in enumerate(agents, 1)]
    return TaskProgressMessage(
        subtype="task_progress", data={"workflow_progress": rows}, task_id="w1", description="Look",
        usage={"total_tokens": 0, "tool_uses": 0, "duration_ms": 1}, uuid="u", session_id="s", tool_use_id="t1",
    )


def test_a_workflow_progress_event_keeps_only_the_agents_that_changed(monkeypatch):
    turn, clients = _turn(monkeypatch)
    running = {"state": "progress", "startedAt": 1, "lastToolName": "Bash"}

    async def run():
        seen = []
        consumer = asyncio.create_task(_collect(turn.events(), seen))
        await turn.ready.wait()
        for message in (
            _tasks("w1"),
            # The second agent waits for a free slot: listed, not started.
            _workflow_progress({"state": "start", "startedAt": 1}, {"state": "start"}),
            _workflow_progress(running, {"state": "start"}),
            _workflow_progress(running | {"state": "done"}, {"state": "error", "error": "stalled"}),
            _tasks(),
            _result("done"),
        ):
            clients[0].stream.put_nowait(message)
        await consumer
        return seen

    seen = asyncio.run(run())
    assert [e["workflow"] for e in seen if e["type"] == "task"] == [
        [
            {"index": 1, "label": "look:1", "state": "running", "tool": None},
            {"index": 2, "label": "look:2", "state": "queued", "tool": None},
        ],
        [{"index": 1, "label": "look:1", "state": "running", "tool": "Bash"}],
        [
            {"index": 1, "label": "look:1", "state": "done", "tool": "Bash"},
            {"index": 2, "label": "look:2", "state": "failed", "tool": None},
        ],
    ]
