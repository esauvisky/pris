import json

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db
from pris.core.config import Config, load_prompt

# Telegram error substrings meaning the topic was already removed by hand.
_GONE_TOPIC_MARKERS = ("message thread not found", "topic_id_invalid", "topic_deleted")


def register(mcp: MCPServer, cfg: Config) -> None:
    if cfg.telegram is None or not cfg.telegram.topics:
        raise RuntimeError("telegram topics are not enabled")
    token = cfg.telegram.bot_token

    @mcp.tool(description=load_prompt("tool-close_topic"))
    async def close_topic(conversation_id: str) -> str:
        topic = db.live_dm_topic_of_conversation(conversation_id)
        if topic is None:
            raise ToolError(f"{conversation_id} is not an open Telegram topic")
        if db.is_turn_active(conversation_id):
            raise ToolError(f"{conversation_id} has a running turn")
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.post(
                    f"https://api.telegram.org/bot{token}/deleteForumTopic",
                    json={"chat_id": topic["chat_id"], "message_thread_id": topic["topic_id"]},
                )
        except httpx.RequestError as e:
            # httpx attaches the request (whose URL contains the bot token) to RequestError; strip it.
            raise ToolError(
                f"Telegram request failed ({type(e).__name__}): {str(e).replace(token, '<redacted>')}"
            ) from None
        gone = r.status_code == 400 and any(m in r.text.lower() for m in _GONE_TOPIC_MARKERS)
        if not r.is_success and not gone:
            # Never raise httpx's HTTPStatusError: its message includes the request URL containing the bot token.
            raise ToolError(f"HTTP {r.status_code}: {r.text[:500]}")
        db.mark_telegram_topic_deleted(topic["chat_id"], topic["topic_id"])
        return json.dumps(
            {"closed": topic["name"], "already_gone": gone},
            ensure_ascii=False,
        )
