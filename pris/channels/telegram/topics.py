import httpx

from pris.channels.telegram.format import clip, scrub_secrets
from pris.core.config import Config, load_prompt

TITLE_MESSAGE_CHARS = 1500
TITLE_MAX_CHARS = 64


def _clean_topic_title(raw: str) -> str:
    """Extracts a single clean title line suitable for Telegram's 1-128 char topic name."""
    line = next((part.strip() for part in raw.splitlines() if part.strip()), "")
    line = line.strip(" \t\"'`*_#")
    line = " ".join(line.split()).rstrip(".")
    title = clip(line, TITLE_MAX_CHARS).strip()
    if not title:
        raise ValueError(f"empty topic title from model: {raw!r}")
    return title


async def generate_topic_title(cfg: Config, message: str) -> str:
    """Asks the chat subagent model for a concise topic title summarizing `message`."""
    prompt = scrub_secrets(
        load_prompt("topic-title", message=clip(" ".join(message.split()), TITLE_MESSAGE_CHARS)),
        cfg.secret_values(),
    )
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.post(
            f"{cfg.llm.base_url}/v1/messages",
            headers={
                "x-api-key": cfg.llm.api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": cfg.models[cfg.channels["telegram"].subagent.role].model,
                "max_tokens": 128,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
    r.raise_for_status()
    blocks = r.json()["content"]
    raw = "".join(b["text"] for b in blocks if b["type"] == "text")
    return _clean_topic_title(raw)

