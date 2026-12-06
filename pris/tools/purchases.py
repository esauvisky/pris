import asyncio
import json
import math
import time

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db, users
from pris.core.config import Config, load_config, load_prompt

POLL_INTERVAL_SECONDS = 0.15
APPROVAL_TIMEOUT_SECONDS = 600.0


def register(mcp: MCPServer, cfg: Config, *, conversation_id: str, user_id: str, user_name: str, limit: float) -> None:
    if cfg.telegram is None:
        raise RuntimeError("telegram is not configured")

    @mcp.tool(description=load_prompt("tool-request_purchase_approval", limit=f"{limit:.2f}"))
    async def request_purchase_approval(summary: str, amount: float) -> str:
        text = summary.strip()
        if not text:
            raise ToolError("summary must not be empty")
        if not math.isfinite(amount) or amount <= 0:
            raise ToolError("amount must be a number above 0")
        # At or under the limit the person may buy without asking anybody.
        if amount <= limit:
            return json.dumps({"status": "approved", "decided_by": None})
        try:
            approver_ids = users.admin_telegram_ids()
        except RuntimeError as e:
            # No admin has Telegram: the model has to read why nobody can approve.
            raise ToolError(str(e)) from e
        current = load_config()
        if current.telegram is None:
            raise RuntimeError("telegram is not configured")
        token = current.telegram.bot_token

        approval_id = db.create_purchase_approval(conversation_id, user_id, text, amount)["id"]
        message = {
            "text": f"Purchase approval\n{user_name}: {text}\nR$ {amount:.2f}",
            "reply_markup": {"inline_keyboard": [[
                {"text": "Approve", "callback_data": f"pa:{approval_id}:a"},
                {"text": "Deny", "callback_data": f"pa:{approval_id}:d"},
            ]]},
        }
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                for chat_id in approver_ids:
                    r = await client.post(
                        f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat_id} | message)
                    if not r.is_success:
                        # Never raise httpx's HTTPStatusError: its message includes the request URL containing the bot token.
                        raise ToolError(f"Telegram HTTP {r.status_code} for approver {chat_id}: {r.text[:500]}")
        except httpx.RequestError as e:
            # Nobody should decide a request the model is told has failed: it is closed first.
            db.timeout_purchase_approval(approval_id)
            # httpx attaches the request (whose URL contains the bot token) to RequestError; strip it before MCP logs the failure.
            raise ToolError(
                f"Telegram request failed ({type(e).__name__}): {str(e).replace(token, '<redacted>')}"
            ) from None
        except ToolError:
            db.timeout_purchase_approval(approval_id)
            raise

        deadline = time.monotonic() + APPROVAL_TIMEOUT_SECONDS
        while True:
            row = db.get_purchase_approval(approval_id)
            if row["status"] != "pending":
                break
            if not db.is_turn_active(conversation_id):
                db.timeout_purchase_approval(approval_id)
                raise ToolError("turn ended before a decision")
            if time.monotonic() >= deadline:
                # The next read sees 'timeout', or the decision that won the race against it.
                db.timeout_purchase_approval(approval_id)
                continue
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
        # decided_by is NULL on a timeout.
        decided_by = None if row["decided_by"] is None else users.display_name(row["decided_by"])
        return json.dumps({"status": row["status"], "decided_by": decided_by}, ensure_ascii=False)
