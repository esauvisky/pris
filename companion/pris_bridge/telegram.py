"""The helper's own Telegram bot. Its token exists only on this computer, so Pris cannot answer for the owner."""
import asyncio
import logging
from collections.abc import Callable
from typing import Any

import httpx

from pris_bridge.approval import Refused

log = logging.getLogger("pris_bridge.telegram")
POLL_SECONDS = 25


class TelegramError(Exception):
    pass


class Bot:
    def __init__(self, token: str, http: httpx.AsyncClient) -> None:
        self._base = f"https://api.telegram.org/bot{token}"
        self._http = http

    async def call(self, method: str, **params: Any) -> Any:
        try:
            response = await self._http.post(f"{self._base}/{method}", json=params, timeout=POLL_SECONDS + 15)
        except httpx.TransportError as e:
            # Not chained: httpx errors hold the request, whose address has the token.
            raise ConnectionError(f"Telegram {method}: {type(e).__name__}") from None
        body = response.json()
        if not body["ok"]:
            raise TelegramError(f"Telegram {method}: {body['description']}")
        return body["result"]

    async def ask(self, chat_id: int, text: str, token: str) -> int:
        buttons = [[{"text": "Approve once", "callback_data": f"y:{token}"}, {"text": "Deny", "callback_data": f"n:{token}"}]]
        sent = await self.call("sendMessage", chat_id=chat_id, text=text, reply_markup={"inline_keyboard": buttons},
                               link_preview_options={"is_disabled": True})
        return sent["message_id"]

    async def close(self, chat_id: int, message_id: int, text: str) -> None:
        """Replaces the text. The buttons go, since the edit names none."""
        await self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                        link_preview_options={"is_disabled": True})

    async def listen(self, answer: Callable[[str, int, bool], None]) -> None:
        """Passes every pressed button to answer(token, telegram_id, approve), which raises Refused when it does not count."""
        offset = 0
        while True:
            try:
                updates = await self.call("getUpdates", offset=offset, timeout=POLL_SECONDS, allowed_updates=["callback_query"])
            except ConnectionError as e:
                log.error("%s, trying again in 5 s", e)
                await asyncio.sleep(5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                query = update["callback_query"]
                verdict, _, token = query["data"].partition(":")
                reply = {}
                try:
                    if verdict not in ("y", "n"):
                        raise Refused("unknown button")
                    answer(token, query["from"]["id"], verdict == "y")
                except Refused as e:
                    reply = {"text": str(e), "show_alert": True}
                try:
                    await self.call("answerCallbackQuery", callback_query_id=query["id"], **reply)
                except (ConnectionError, TelegramError) as e:
                    # It only stops the button's spinner, and Telegram refuses it for a press older than some seconds.
                    log.error("%s", e)
