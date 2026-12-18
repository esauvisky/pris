import json
import sqlite3

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db
from pris.core.config import Config, load_prompt


def register(mcp: MCPServer, cfg: Config, *, own_conversation_id: str, user_id: str | None = None) -> None:
    @mcp.tool(description=load_prompt("tool-session_search"))
    def session_search(query: str, limit: int = 15) -> str:
        try:
            rows = db.search_sessions(query, limit=limit, user_id=user_id, exclude_conversation_id=own_conversation_id)
        except sqlite3.OperationalError as e:
            raise ToolError(f"invalid search query: {e}") from e
        return json.dumps(rows, ensure_ascii=False)


def register_resume(mcp: MCPServer, cfg: Config, *, own_conversation_id: str, user_id: str | None = None) -> None:
    @mcp.tool(description=load_prompt("tool-resume_session"))
    def resume_session(conversation_id: str) -> str:
        target = db.get_conversation(conversation_id)
        # Somebody else's conversation answers like an unknown one, as in session_search.
        if target is None or (user_id is not None and target["user_id"] != user_id):
            raise ToolError(f"no such conversation: {conversation_id}")
        if db.is_resume_search(conversation_id):
            raise ToolError("a /resume search turn cannot be resumed")
        db.set_resume_pick(own_conversation_id, conversation_id)
        return json.dumps({"resumed": target["title"]}, ensure_ascii=False)
