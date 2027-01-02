import os
import tempfile
from pathlib import Path

import httpx
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import video
from pris.core.config import Config, load_config, load_prompt
from pris.core.speech import transcribe_segments

# A longer transcript goes to a file, so that it cannot push the frames out of the tool result.
MAX_TRANSCRIPT_CHARS = 12000


def clock(seconds: float) -> str:
    minutes, rest = divmod(round(seconds, 1), 60)
    return f"{int(minutes)}:{rest:04.1f}"


async def _transcript(cfg: Config, path: Path, info: video.VideoInfo, start: float, end: float) -> str:
    if not info.has_audio:
        return "Transcript: the video has no sound."
    # Speech to text is optional by design: a deployment without Groq still gets the frames.
    if cfg.speech is None or cfg.speech.groq_api_key is None:
        return "Transcript: none, speech to text is not configured."
    work = Path(os.environ["PRIS_WORK_DIR"])
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        audio = Path(scratch) / "audio.ogg"
        await video.extract_audio(path, start, end, audio)
        segments = await transcribe_segments(cfg, audio)
    if not segments:
        return "Transcript: no speech was found."
    text = "\n".join(f"[{clock(start + at)}] {said}" for at, said in segments)
    if len(text) <= MAX_TRANSCRIPT_CHARS:
        return f"Transcript:\n{text}"
    full = work / f"{path.stem}-{start:.0f}-{end:.0f}.transcript.txt"
    full.write_text(text, encoding="utf-8")
    return f"Transcript, cut here; whole in {full}:\n{text[:MAX_TRANSCRIPT_CHARS]}"


def register(mcp: MCPServer, cfg: Config) -> None:
    @mcp.tool(description=load_prompt("tool-watch_video"), structured_output=False)
    # end is optional by design: None is the end of the video.
    async def watch_video(path: str, start: float = 0, end: float | None = None) -> list[str | Image]:
        source = Path(path).absolute()
        if not source.is_file():
            raise ToolError(f"no such file: {path}")
        try:
            info = await video.probe(source)
            stop = info.duration if end is None else min(end, info.duration)
            if not 0 <= start < stop:
                raise ToolError(f"start must be before end and inside the video, which lasts {info.duration:.1f} seconds")
            parts: list[str | Image] = [f"{source.name}: {clock(info.duration)} long, shown from {clock(start)} to {clock(stop)}."]
            for at in video.frame_times(start, stop):
                parts += [f"Frame at {clock(at)}:", Image(data=await video.frame(source, at), format="jpeg")]
            parts.append(await _transcript(load_config(), source, info, start, stop))
        except httpx.HTTPStatusError as e:
            raise ToolError(f"Groq HTTP {e.response.status_code}: {e.response.text[:500]}") from e
        except (ValueError, RuntimeError) as e:
            raise ToolError(f"cannot read {source.name}: {e}") from e
        return parts
