import json
import sqlite3

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db
from pris.core.config import Config, load_prompt


def register(mcp: MCPServer, cfg: Config, *, user_id: str | None = None) -> None:
    @mcp.tool(description=load_prompt("tool-session_search"))
    def session_search(query: str, limit: int = 15) -> str:
        try:
            rows = db.search_sessions(query, limit=limit, user_id=user_id)
        except sqlite3.OperationalError as e:
            raise ToolError(f"invalid search query: {e}") from e
        return json.dumps(rows, ensure_ascii=False)
