import logging
import os

from mcp.server.mcpserver import MCPServer

from pris.core.config import INTERACTIVE_CHANNELS, load_config
from pris.tools import cron, interaction, sessions, speech, system, telegram


def build_server() -> MCPServer:
    mcp = MCPServer("pris")
    # MCPServer sets root logging to INFO, which makes httpx log every request URL on stderr; Telegram's carries the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    user_name = os.environ["PRIS_USER"]
    conversation_id = os.environ["PRIS_CONVERSATION_ID"]
    channel = os.environ["PRIS_CHANNEL"]
    raw_full = os.environ["PRIS_FULL_ACCESS"]
    if raw_full not in ("0", "1"):
        raise ValueError(f"PRIS_FULL_ACCESS must be '0' or '1', got {raw_full!r}")
    full_access = raw_full == "1"
    cfg = load_config()
    # Restricted turns can only search their own conversations; full-access turns search all.
    sessions.register(mcp, cfg, user_id=None if full_access else user_name)
    # Interactive clarifying questions are available to all users on interactive channels only.
    if channel in INTERACTIVE_CHANNELS:
        interaction.register(mcp, cfg, conversation_id=conversation_id)
    # Optional tool modules: registered only on full-access turns and when their config section is enabled.
    if full_access:
        system.register(mcp, cfg, conversation_id=conversation_id, user_name=user_name)
        if cfg.cron_enabled:
            cron.register(mcp, cfg)
        if cfg.telegram is not None:
            telegram.register(mcp, cfg)
        if cfg.speech is not None and cfg.speech.elevenlabs_api_key is not None:
            speech.register(mcp, cfg)
    return mcp


if __name__ == "__main__":
    build_server().run()
