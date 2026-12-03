import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import restart
from pris.core.config import Config, load_prompt


def register(mcp: MCPServer, cfg: Config, *, conversation_id: str, user_name: str) -> None:
    @mcp.tool(description=load_prompt("tool-restart_when_idle"))
    def restart_when_idle(continue_prompt: str) -> str:
        try:
            req = restart.request_restart(
                requested_by=user_name,
                conversation_id=conversation_id,
                continue_prompt=continue_prompt.strip(),
                reject_other_turns=True,
            )
        except (ValueError, FileExistsError, KeyError, RuntimeError) as e:
            raise ToolError(str(e)) from e
        return json.dumps(
            {
                "status": req.status,
                "conversation_id": conversation_id,
                "message": "Restart scheduled once idle; end this turn now.",
            },
            ensure_ascii=False,
        )
