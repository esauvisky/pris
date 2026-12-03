import logging

from mcp.server.mcpserver import MCPServer

from pris.core.config import load_config
from pris.tools import cron, sessions, speech, telegram


def build_server() -> MCPServer:
    mcp = MCPServer("pris")
    # MCPServer sets root logging to INFO, which makes httpx log every request URL on stderr; Telegram's carries the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = load_config()
    sessions.register(mcp, cfg)
    # Optional tool modules: registered only when their config section is enabled.
    if cfg.cron_enabled:
        cron.register(mcp, cfg)
    if cfg.telegram is not None:
        telegram.register(mcp, cfg)
    if cfg.speech is not None and cfg.speech.elevenlabs_api_key is not None:
        speech.register(mcp, cfg)
    return mcp


if __name__ == "__main__":
    build_server().run()
