from pathlib import Path

import httpx

from pris.core.config import Config


async def transcribe_groq(cfg: Config, audio_path: Path) -> str:
    if cfg.speech is None or cfg.speech.groq_api_key is None or cfg.speech.groq_stt_model is None:
        raise RuntimeError("Groq STT is not configured")
    data: dict[str, str] = {"model": cfg.speech.groq_stt_model}
    # stt_language is optional by design: None lets Whisper auto-detect the spoken language.
    if cfg.speech.stt_language is not None:
        data["language"] = cfg.speech.stt_language
    async with httpx.AsyncClient(timeout=60.0) as client:
        with audio_path.open("rb") as f:
            r = await client.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {cfg.speech.groq_api_key}"},
                data=data,
                files={"file": (audio_path.name, f, "application/octet-stream")},
            )
    r.raise_for_status()
    return r.json()["text"].strip()


async def transcribe_segments(cfg: Config, audio_path: Path) -> list[tuple[float, str]]:
    """(second it starts at, text) of each stretch of speech. The language is detected: speech.stt_language is that of
    the people who talk to Pris, not of a video they send."""
    async with httpx.AsyncClient(timeout=300.0) as client:
        with audio_path.open("rb") as f:
            r = await client.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {cfg.speech.groq_api_key}"},
                data={"model": cfg.speech.groq_stt_model, "response_format": "verbose_json"},
                files={"file": (audio_path.name, f, "application/octet-stream")},
            )
    r.raise_for_status()
    return [(s["start"], s["text"].strip()) for s in r.json()["segments"]]


async def synthesize_elevenlabs(
    cfg: Config,
    text: str,
    out_path: Path,
    voice_id: str | None = None,
) -> None:
    if (
        cfg.speech is None
        or cfg.speech.elevenlabs_api_key is None
        or cfg.speech.elevenlabs_voice_id is None
        or cfg.speech.elevenlabs_model_id is None
    ):
        raise RuntimeError("ElevenLabs TTS is not configured")
    # voice_id is optional by design: None selects the configured default voice.
    vid = cfg.speech.elevenlabs_voice_id if voice_id is None else voice_id
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{vid}",
            headers={
                "xi-api-key": cfg.speech.elevenlabs_api_key,
                "Accept": "audio/mpeg",
                "Content-Type": "application/json",
            },
            json={"text": text, "model_id": cfg.speech.elevenlabs_model_id},
        )
    r.raise_for_status()
    out_path.write_bytes(r.content)
