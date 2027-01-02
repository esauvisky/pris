import json
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import users
from pris.core.config import Config, load_config, load_prompt


def register(mcp: MCPServer, cfg: Config) -> None:
    if cfg.telegram is None:
        raise RuntimeError("telegram is not configured")
    names = ", ".join(u.name for u in users.list_users() if u.telegram_id is not None)

    @mcp.tool(description=load_prompt("tool-send_telegram", names=names))
    async def send_telegram(target: str, text: str = "", file_path: str | None = None) -> str:
        current = load_config()
        if current.telegram is None:
            raise RuntimeError("telegram is not configured")
        try:
            chat_id, topic_id = users.resolve_telegram_target(current, target)
        except ValueError as e:
            raise ToolError(f"invalid target: {e}") from e
        payload: dict[str, int | str] = {"chat_id": chat_id}
        # topic_id is optional by design: omitted for DMs and non-forum chats.
        if topic_id is not None:
            payload["message_thread_id"] = topic_id
        token = current.telegram.bot_token
        base = f"{current.telegram_api_url}/bot{token}"
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                # file_path is optional by design: None sends a text message, a path sends a document.
                if file_path is None:
                    r = await client.post(f"{base}/sendMessage", json=payload | {"text": text})
                else:
                    p = Path(file_path)
                    try:
                        f = p.open("rb")
                    except OSError as e:
                        # A wrong path is the model's to correct, so it has to read the reason.
                        raise ToolError(f"cannot read file_path: {e}") from e
                    with f:
                        # The caption is sent whole: over 1024 characters Telegram answers 400, which is a tool error.
                        r = await client.post(
                            f"{base}/sendDocument",
                            data=payload | {"caption": text},
                            files={"document": (p.name, f)},
                        )
        except httpx.RequestError as e:
            # httpx attaches the request (whose URL contains the bot token) to RequestError; strip it before MCP logs the failure.
            raise ToolError(
                f"Telegram request failed ({type(e).__name__}): {str(e).replace(token, '<redacted>')}"
            ) from None
        if not r.is_success:
            # Never raise httpx's HTTPStatusError: its message includes the request URL containing the bot token.
            raise ToolError(f"HTTP {r.status_code}: {r.text[:500]}")
        return json.dumps(r.json(), ensure_ascii=False)
