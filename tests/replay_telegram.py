"""Plays a sample turn through the real Progress class into one account's Telegram DM, to look at the
live view and at the final message on a real client. Not a pytest test: it sends real messages.

    $PRIS_ROOT/.venv/bin/python tests/replay_telegram.py <live root> <account> [--edited] [--stopped] [--split] [--workflow]

The bot token and the account's Telegram id are read from the live root; pris itself is imported against
a throwaway root, so the live database is only read. The running service is not involved.

--edited   show the live view the way a group gets it (a silent message that is edited, then deleted)
--stopped  end the turn in the middle, the way /stop does
--split    answer the way a message split off into a session of its own is answered: as a reply to a
           sample message, marked New session
--workflow start a workflow and answer while it runs: the answer comes at once, the live view of the
           workflow's agents follows under it, and a second answer ends the turn
"""
import argparse
import asyncio
import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("live_root", type=Path)
parser.add_argument("account")
parser.add_argument("--edited", action="store_true")
parser.add_argument("--stopped", action="store_true")
parser.add_argument("--split", action="store_true")
parser.add_argument("--workflow", action="store_true")
args = parser.parse_args()

ROOT = Path(tempfile.mkdtemp(prefix="pris-replay-"))
os.environ["PRIS_ROOT"] = str(ROOT)
atexit.register(shutil.rmtree, ROOT)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import types  # noqa: E402

from aiogram import Bot  # noqa: E402
from aiogram.methods import SendMessage  # noqa: E402

from pris.init import init_root  # noqa: E402

init_root(ROOT)

from pris.channels.telegram import progress  # noqa: E402

LIVE_CONFIG = json.loads((args.live_root / "config.json").read_text())
TOKEN = LIVE_CONFIG["telegram"]["bot_token"]
# One uncommitted change in the throwaway brain, so the trail ends with the inbox link of the live web URL.
with (ROOT / "brain" / "MEMORY.md").open("a", encoding="utf-8") as f:
    f.write("layout test\n")
db = sqlite3.connect(f"file:{args.live_root}/data/pris.db?mode=ro", uri=True)
CHAT_ID = int(db.execute("select telegram_id from users where name = ?", (args.account,)).fetchone()[0])

ANSWER = """Layout test, sample data: nothing was run.
The hallway sensor lost its route when the coordinator restarted at **03:12**. I re-paired it with `zha.permit` and it is reporting again.

## State
| Sensor | State | Battery |
|:--|:--|--:|
| hallway | online | 87% |
| kitchen | online | 64% |

- hallway sensor re-paired
- kitchen battery still to replace (R$12 at the corner shop, R$15 online)

```yaml
permit_join: false
```
Pairing guide: https://www.zigbee2mqtt.io/guide/usage/pairing_devices.html. The coordinator is at 192.168.88.41, see [the map](https://www.zigbee2mqtt.io/guide/usage/frontend.html)."""


STARTED = "Layout test, sample data: the audit runs in the background, 6 reviewers and 2 verifiers. I will send the report when it ends."

WORKFLOW_AGENTS = (
    "review:harness", "review:voice", "review:reflect", "review:worker", "review:skills/spotify",
    "review:skills/pool-and-spa-water-care", "verify:harness", "verify:voice",
)


class LoggingBot:
    """The bot, printing one line per call."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def __call__(self, method):
        name = type(method).__name__
        try:
            result = await self.bot(method)
        except Exception as e:
            print(f"FAIL {name}: {type(e).__name__}: {e}", flush=True)
            raise
        print(f"ok   {name}", flush=True)
        return result


class Cfg:
    web = types.SimpleNamespace(url=LIVE_CONFIG["web"]["url"])

    def secret_values(self) -> tuple[str, ...]:
        return (TOKEN,)


async def main() -> None:
    real = Bot(token=TOKEN)
    reply_to = None
    if args.split:
        # Stands for the person's message that started a session of its own.
        sent = await real(SendMessage(chat_id=CHAT_ID, text="Layout test: a message on a new topic."))
        reply_to = sent.message_id
    chat = LIVE_CONFIG["channels"]["telegram"]["main"]
    p = progress.Progress(
        LoggingBot(real),
        CHAT_ID,
        None,
        Cfg(),
        model=LIVE_CONFIG["models"][chat["role"]]["model"],
        effort=chat["effort"],
        session_number=13 if args.split else 4,
        new_session=args.split,
    )
    if args.edited:
        # Progress picks the draft for a private chat. The writer task has not run yet: this makes it
        # take the path of a group, in a chat where only the account sees it.
        p._draft = False
        p._interval = progress.MESSAGE_INTERVAL
        p._tick = progress.MESSAGE_TICK
    A = None

    async def ev(delay: float, event: dict) -> None:
        await asyncio.sleep(delay)
        p.add(event)

    def task(phase: str, status: str, last_tool: str | None = None) -> dict:
        return {
            "type": "task", "phase": phase, "task_id": "k1", "task_type": "local_agent", "tool_use_id": "t5",
            "description": "inspect the mesh routes", "status": status, "last_tool": last_tool, "summary": None,
            "workflow_name": None, "workflow": None,
        }

    def workflow(phase: str, status: str = "running", *, name: str | None = None, agents: dict[int, tuple] | None = None) -> dict:
        """An event of the workflow's task. `agents`: number in the workflow -> (state, newest tool)."""
        return {
            "type": "task", "phase": phase, "task_id": "k2", "task_type": "local_workflow" if phase == "started" else None,
            "tool_use_id": "w1", "description": "Review every prompt", "status": status, "last_tool": None, "summary": None,
            "workflow_name": name,
            "workflow": None if agents is None else [
                {"index": i, "label": WORKFLOW_AGENTS[i - 1], "state": state, "tool": tool} for i, (state, tool) in agents.items()
            ],
        }

    def use(tool_id: str, name: str, tool_input: dict) -> dict:
        return {"type": "tool_use", "agent": A, "id": tool_id, "name": name, "input": tool_input}

    def result(tool_id: str, *, is_error: bool = False) -> dict:
        return {"type": "tool_result", "agent": A, "tool_use_id": tool_id, "is_error": is_error, "content": ""}

    try:
        await ev(0, {"type": "user", "text": "layout test"})
        await ev(2.5, {"type": "thinking", "agent": A, "text": "Layout test with sample data. The sensor dropped at 03:12, right after the coordinator restart, so the route is probably stale."})
        await ev(1.5, use("t1", "Read", {"file_path": "/root/zigbee2mqtt/data/configuration.yaml"}))
        await ev(1.5, result("t1"))
        if args.workflow:
            await ev(0.5, use("w1", "Workflow", {"script": "export const meta = { name: 'prompt-doctor' }"}))
            await ev(0.3, workflow("started", name="prompt-doctor"))
            await ev(0.2, result("w1"))
            await ev(0.5, workflow("progress", agents={
                1: ("running", None), 2: ("running", None), 3: ("running", None),
                4: ("queued", None), 5: ("queued", None), 6: ("queued", None),
            }))
            await ev(1.5, {"type": "text", "agent": A, "text": STARTED})
            p.answer(STARTED, reply_to=reply_to, sent=lambda message_id: print(f"sent {message_id}", flush=True))
            await ev(3.0, workflow("progress", agents={1: ("running", "Read"), 2: ("running", "Grep")}))
            await ev(3.0, workflow("progress", agents={3: ("running", "Read"), 2: ("running", "Read")}))
            await ev(4.0, workflow("progress", agents={1: ("done", "Read"), 3: ("failed", "Read"), 4: ("running", None), 5: ("running", None)}))
            await ev(3.0, workflow("progress", agents={2: ("done", "Read"), 4: ("running", "Grep"), 6: ("running", None), 7: ("running", None)}))
            await ev(4.0, workflow("progress", agents={4: ("done", "Grep"), 5: ("done", None), 7: ("running", "Read"), 8: ("running", None)}))
            await ev(4.0, workflow("progress", agents={6: ("done", None), 7: ("done", "Read"), 8: ("running", "Bash")}))
            await ev(3.0, workflow("progress", agents={8: ("done", "Bash")}))
            await ev(0.5, workflow("done", "completed"))
            await ev(1.5, {"type": "thinking", "agent": A, "text": "The audit ended: seven agents returned findings and one reviewer failed. Writing the report."})
            await ev(2.5, {"type": "text", "agent": A, "text": ANSWER})
            await p.finish(ANSWER, interrupted=False, reply_to=reply_to)
            return
        await ev(0.5, {"type": "text", "agent": A, "text": "Config looks fine.\nChecking the container log next."})
        await ev(0.5, use("t2", "Bash", {"command": "docker logs zigbee2mqtt --tail 50 | grep -i interview"}))
        await ev(2.0, result("t2"))
        await ev(0.3, use("t3", "Bash", {"command": "ping -c1 192.168.88.41"}))
        await ev(1.5, result("t3", is_error=True))
        await ev(1.0, use("t4", "mcp__homeassistant__ha_call_service", {"domain": "zha", "service": "permit", "duration": 60}))
        await ev(1.5, result("t4"))
        await ev(0.5, {"type": "thinking", "agent": A, "text": "Pairing window is open. Sending a subagent over the mesh routes while it re-joins."})
        await ev(0.5, use("t5", "Agent", {"description": "inspect the mesh routes", "prompt": "..."}))
        await ev(0.2, task("started", "running"))
        await ev(2.0, {"type": "tool_use", "agent": "t5", "id": "s1", "name": "Grep", "input": {"pattern": "route"}})
        await ev(7.0, task("progress", "running", "Read"))
        if args.stopped:
            await p.finish("", interrupted=True, reply_to=reply_to)
            return
        await ev(2.0, task("done", "completed"))
        await ev(0.1, result("t5"))
        for i in range(3):
            await ev(0.6, use(f"g{i}", "Grep", {"pattern": f"lqi.*{i}"}))
            await ev(0.6, result(f"g{i}"))
        # A run of shell calls that all start with the same setting: one row, the setting left out.
        for i, command in enumerate(("sqlite3 data.db 'select 1'", "git log --oneline -3", "ls data/conversations", "du -sh data")):
            await ev(0.6, use(f"b{i}", "Bash", {"command": f"cd /root/pris && PRIS_ROOT=/root/pris {command}"}))
            await ev(0.8, result(f"b{i}", is_error=i == 2))
        await ev(2.0, {"type": "text", "agent": A, "text": ANSWER})
        await p.finish(ANSWER, interrupted=False, reply_to=reply_to)
    finally:
        p.stop()
        await real.session.close()


asyncio.run(main())
