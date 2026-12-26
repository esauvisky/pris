import asyncio
import json
import time
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import bridge, db
from pris.core.config import Config, load_prompt

POLL_INTERVAL_SECONDS = 0.15


def register(mcp: MCPServer, cfg: Config, *, conversation_id: str, user_id: str) -> None:
    # Nobody's actions: a person no helper accepts gets no tools.
    if not bridge.actions_for(cfg, user_id):
        return

    @mcp.tool(description=load_prompt("tool-bridge_actions"))
    async def bridge_actions() -> str:
        return json.dumps(
            [
                {"action": name, "title": action["title"], "description": action["description"],
                 "parameters": action["parameters"], "online": bridge.is_online(helper)}
                for name, (helper, action) in bridge.actions_for(cfg, user_id).items()
            ],
            ensure_ascii=False,
        )

    @mcp.tool(description=load_prompt("tool-bridge_run"))
    async def bridge_run(action: str, parameters: dict[str, Any], reason: str) -> str:
        try:
            request_id = bridge.create(
                cfg, conversation_id=conversation_id, user_id=user_id, action=action, parameters=parameters, reason=reason)
        except bridge.Unavailable as e:
            raise ToolError(str(e)) from e
        try:
            while True:
                row = db.get_bridge_request(request_id)
                if row["status"] == "completed":
                    return json.dumps({"summary": row["summary"], "data": row["data"]}, ensure_ascii=False)
                if row["status"] in bridge.CLOSED:
                    raise ToolError(row["status"] if row["summary"] is None else f"{row['status']}: {row['summary']}")
                if not db.is_turn_active(conversation_id):
                    raise ToolError("the turn ended before the action did")
                [helper] = [h for h in db.list_bridge_helpers() if h["name"] == row["helper"]]
                if time.time() - helper["last_seen_at"] >= bridge.ONLINE_SECONDS:
                    raise ToolError("the computer that runs this went offline")
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
        finally:
            # Does nothing to a request that is over. One this call gives up on must not run later.
            bridge.cancel(request_id, "nobody waits for the result any more")
