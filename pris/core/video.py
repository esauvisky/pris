"""Turns a video into what a model without video input can take: still frames and a transcript, both with times."""
import asyncio
import json
import math
from dataclasses import dataclass
from pathlib import Path

MAX_FRAMES = 16
MAX_FRAMES_PER_SECOND = 4
FRAME_SIDE = 768  # pixels of the longer side


@dataclass(frozen=True)
class VideoInfo:
    duration: float  # seconds
    has_audio: bool


async def _run(*cmd: str) -> bytes:
    """The command's stdout. RuntimeError with its stderr when it fails."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"{cmd[0]} exited {proc.returncode}: {err.decode(errors='replace').strip()[-500:]}")
    return out


async def probe(path: Path) -> VideoInfo:
    """ValueError when the file has no video or does not say how long it is."""
    found = json.loads(await _run(
        "ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,duration:stream_disposition=attached_pic",
        "-of", "json", f"file:{path}",
    ))
    # The cover picture of an audio file is a video stream too.
    videos = [s for s in found["streams"] if s["codec_type"] == "video" and not s["disposition"]["attached_pic"]]
    if not videos:
        raise ValueError("the file has no video")
    # The picture can end before the sound. Matroska and WebM give no duration per stream, only the file's.
    timed = videos[0] if "duration" in videos[0] else found["format"]
    if "duration" not in timed:
        raise ValueError("the file does not say how long it is: remux it first (ffmpeg -i in -c copy out.mkv)")
    return VideoInfo(float(timed["duration"]), any(s["codec_type"] == "audio" for s in found["streams"]))


def frame_times(start: float, end: float) -> list[float]:
    """The middle of each of up to MAX_FRAMES equal parts of the range."""
    count = min(MAX_FRAMES, max(1, math.ceil((end - start) * MAX_FRAMES_PER_SECOND)))
    step = (end - start) / count
    return [start + step * (i + 0.5) for i in range(count)]


async def frame(path: Path, at: float) -> bytes:
    """The picture at that second, as JPEG."""
    jpeg = await _run(
        "ffmpeg", "-v", "error", "-ss", f"{at:.3f}", "-i", f"file:{path}", "-map", "0:V:0", "-frames:v", "1",
        "-vf", f"scale={FRAME_SIDE}:{FRAME_SIDE}:force_original_aspect_ratio=decrease",
        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "4", "pipe:1",
    )
    if not jpeg:
        raise RuntimeError(f"ffmpeg found no picture at {at:.1f}s")
    return jpeg


async def extract_audio(path: Path, start: float, end: float, destination: Path) -> None:
    # Mono Opus at 24 kbit/s: two hours stay under the 25 MB Groq takes.
    await _run(
        "ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", f"file:{path}",
        "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "24k", str(destination),
    )
