import json
import logging
import os

from mcp.server.mcpserver import MCPServer

from pris.core import permissions
from pris.core.config import INTERACTIVE_CHANNELS, load_config
from pris.tools import cron, interaction, purchases, sessions, speech, system, telegram


def build_server() -> MCPServer:
    mcp = MCPServer("pris")
    # MCPServer sets root logging to INFO, which makes httpx log every request URL on stderr; Telegram's carries the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    user_id = os.environ["PRIS_USER_ID"]
    user_name = os.environ["PRIS_USER_NAME"]
    conversation_id = os.environ["PRIS_CONVERSATION_ID"]
    channel = os.environ["PRIS_CHANNEL"]
    perms = permissions.validate(json.loads(os.environ["PRIS_PERMISSIONS"]))
    cfg = load_config()
    # search_all sees every conversation, search_own only the caller's; with neither there is no search tool.
    if permissions.allows(perms, "search_all"):
        sessions.register(mcp, cfg, user_id=None)
    elif permissions.allows(perms, "search_own"):
        sessions.register(mcp, cfg, user_id=user_id)
    # Clarifying questions exist on interactive channels only, for everyone.
    if channel in INTERACTIVE_CHANNELS:
        interaction.register(mcp, cfg, conversation_id=conversation_id)
    if permissions.allows(perms, "restart"):
        system.register(mcp, cfg, conversation_id=conversation_id, user_name=user_name)
    # Each tool module below also needs its config section.
    if cfg.cron_enabled and permissions.allows(perms, "reminders_own"):
        cron.register(mcp, cfg, user_id=user_id, perms=perms)
    if cfg.telegram is not None and permissions.allows(perms, "message_people"):
        telegram.register(mcp, cfg)
    if cfg.speech is not None and cfg.speech.elevenlabs_api_key is not None and permissions.allows(perms, "paid_generation"):
        speech.register(mcp, cfg)
    # A person with no limit never needs an approval; approvals are sent over Telegram.
    if cfg.telegram is not None and permissions.allows(perms, "purchases") and perms["purchase_limit"] is not None:
        purchases.register(mcp, cfg, conversation_id=conversation_id, user_id=user_id, user_name=user_name, limit=perms["purchase_limit"])
    return mcp


if __name__ == "__main__":
    build_server().run()
