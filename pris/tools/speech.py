import json
import os
import time
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core.config import Config, load_config, load_prompt
from pris.core.speech import synthesize_elevenlabs


def register(mcp: MCPServer, cfg: Config) -> None:
    if cfg.speech is None or cfg.speech.elevenlabs_api_key is None:
        raise RuntimeError("ElevenLabs TTS is not configured")

    @mcp.tool(description=load_prompt("tool-speak_tts"))
    async def speak_tts(text: str, filename: str = "", voice_id: str | None = None) -> str:
        current = load_config()
        # filename is optional by design: empty generates a timestamped name.
        name = filename if filename else f"tts-{int(time.time())}.mp3"
        if not name.endswith(".mp3"):
            name += ".mp3"
        out_path = Path(os.environ["PRIS_OUT_DIR"]) / name
        try:
            await synthesize_elevenlabs(current, text, out_path, voice_id=voice_id)
        except httpx.HTTPStatusError as e:
            raise ToolError(f"ElevenLabs HTTP {e.response.status_code}: {e.response.text[:500]}") from e
        return json.dumps({"path": str(out_path), "filename": name})
