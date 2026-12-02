from pathlib import Path
import httpx

from pris.config import Config


async def transcribe_groq(cfg: Config, audio_path: Path) -> str:
    async with httpx.AsyncClient(timeout=60.0) as client:
        with audio_path.open("rb") as f:
            r = await client.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {cfg.groq_api_key}"},
                data={"model": cfg.groq_stt_model, "language": "pt"},
                files={"file": (audio_path.name, f, "application/octet-stream")},
            )
    r.raise_for_status()
    return r.json()["text"].strip()


async def synthesize_elevenlabs(
    cfg: Config,
    text: str,
    out_path: Path,
    voice_id: str | None = None,
) -> None:
    # voice_id is optional by design: None selects the configured default voice.
    vid = cfg.elevenlabs_voice_id if voice_id is None else voice_id
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{vid}",
            headers={
                "xi-api-key": cfg.elevenlabs_api_key,
                "Accept": "audio/mpeg",
                "Content-Type": "application/json",
            },
            json={"text": text, "model_id": cfg.elevenlabs_model_id},
        )
    r.raise_for_status()
    out_path.write_bytes(r.content)
