"""Deep search (config.json["deep_search"]): a model finds a conversation of one account from a description of it."""
import json
import re

import httpx

from pris.core import db
from pris.core.config import Config, load_prompt, scrub_secrets

CONVERSATIONS = 400  # newest the model is shown: more would not fit the context window of the smaller models
FIRST_CHARS = 200
RECENT_CHARS = 160
RECENT_MESSAGES = 3


def _ranking(answer: str, count: int) -> list[int]:
    """The positions in the list the model answered with, in its order."""
    ranking = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip()))
    if not isinstance(ranking, list) or not all(type(i) is int and 0 <= i < count for i in ranking):
        raise ValueError(f"the deep search answer is not a list of listed conversations: {answer!r}")
    return list(dict.fromkeys(ranking))


async def search(cfg: Config, user_id: str, description: str) -> list[dict]:
    """The conversations of `user_id` that fit the description, the most likely first. Only theirs are sent."""
    rows = db.list_conversations(limit=CONVERSATIONS, user_id=user_id)
    texts = db.user_texts([row["id"] for row in rows])
    listed = [
        {
            "i": i,
            "title": row["title"],
            "channel": row["source"],
            "first": [t[:FIRST_CHARS] for t in texts[row["id"]][:1]],
            "last": [t[:RECENT_CHARS] for t in texts[row["id"]][-RECENT_MESSAGES:]],
        }
        for i, row in enumerate(rows)
    ]
    prompt = scrub_secrets(
        load_prompt("deep-search", conversations=json.dumps(listed, ensure_ascii=False), description=description),
        cfg.secret_values(),
    )
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.post(
            f"{cfg.llm.base_url}/v1/messages",
            headers={"x-api-key": cfg.llm.api_key, "anthropic-version": "2023-06-01"},
            json={
                "model": cfg.models[cfg.deep_search.role].model,
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
    r.raise_for_status()
    answer = "".join(b["text"] for b in r.json()["content"] if b["type"] == "text")
    return [rows[i] for i in _ranking(answer, len(rows))]
