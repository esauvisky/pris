import logging
import os

from mcp.server.mcpserver import MCPServer

from pris.core import db
from pris.core.config import INTERACTIVE_CHANNELS, SKILL_EVAL_CHANNEL, load_config
from pris.tools import (
    bridge, classify, cron, interaction, reflection_evals, sessions, skill_evals, speech, system, telegram, topics, video,
)


def build_server() -> MCPServer:
    mcp = MCPServer("pris")
    # MCPServer sets root logging to INFO, which makes httpx log every request URL on stderr; Telegram's carries the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    user_id = os.environ["PRIS_USER_ID"]
    user_name = os.environ["PRIS_USER_NAME"]
    conversation_id = os.environ["PRIS_CONVERSATION_ID"]
    channel = os.environ["PRIS_CHANNEL"]
    is_admin = {"1": True, "0": False}[os.environ["PRIS_IS_ADMIN"]]
    cfg = load_config()
    # A skill eval turn is a test run: only tools without side effects (session search, the classifier).
    if channel == SKILL_EVAL_CHANNEL:
        sessions.register(mcp, cfg, own_conversation_id=conversation_id, user_id=None if is_admin else user_id)
        if cfg.decision is not None:
            classify.register(mcp, cfg)
        # A reflection eval's turn gets close_topic as reflection does, but it only records the call.
        run = db.reflection_eval_run_of_conversation(conversation_id)
        if run is not None:
            reflection_evals.register_recording_close(mcp, run)
        return mcp
    # An admin searches every conversation, anybody else their own.
    sessions.register(mcp, cfg, own_conversation_id=conversation_id, user_id=None if is_admin else user_id)
    # Clarifying questions exist on interactive channels only, for everyone.
    if channel in INTERACTIVE_CHANNELS:
        interaction.register(mcp, cfg, conversation_id=conversation_id)
        if db.is_resume_search(conversation_id):
            sessions.register_resume(
                mcp, cfg, own_conversation_id=conversation_id, user_id=None if is_admin else user_id
            )
    # A helper's actions, for the people it accepts and only where nobody else reads the result.
    if cfg.bridge is not None and channel in INTERACTIVE_CHANNELS and {"1": True, "0": False}[os.environ["PRIS_OWN_CHAT"]]:
        bridge.register(mcp, cfg, conversation_id=conversation_id, user_id=user_id)
    if is_admin:
        system.register(mcp, cfg, conversation_id=conversation_id, user_name=user_name)
        # Queuing an eval run spends tokens on test turns: admins only.
        skill_evals.register(mcp, cfg, user_id=user_id)
        reflection_evals.register(mcp, cfg, user_id=user_id)
    video.register(mcp, cfg)
    # Each tool module below also needs its config section.
    if cfg.cron_enabled:
        cron.register(mcp, cfg, user_id=user_id, is_admin=is_admin)
    if cfg.telegram is not None:
        telegram.register(mcp, cfg)
    if cfg.speech is not None and cfg.speech.elevenlabs_api_key is not None:
        speech.register(mcp, cfg)
    if cfg.decision is not None:
        classify.register(mcp, cfg)
    # Closing deletes a topic from somebody's Telegram: nightly reflection (an admin) and admins only.
    if cfg.telegram is not None and cfg.telegram.topics and is_admin:
        topics.register(mcp, cfg)
    return mcp


if __name__ == "__main__":
    build_server().run()
