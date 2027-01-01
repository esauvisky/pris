"""Which MCP tools a channel's prompt holds from the start, for the channels with tools_on_demand. The model sees only
the names of the others and loads one with a ToolSearch call. After nightly reflection a model chooses them from what
each channel used and what each tool costs."""
import json
import logging
import os
import time
from pathlib import Path

import httpx

from pris.core import db
from pris.core.config import DATA_DIR, Config, load_prompt, scrub_secrets

log = logging.getLogger("pris.tool_pins")

PINS_PATH = DATA_DIR / "tool-pins.json"  # {channel: {tool: why it is pinned}}
CATALOG_DIR = DATA_DIR / "tool-catalog"  # <server>.json, written by pris.tools.relay each time a server lists its tools
WINDOWS_DAYS = (14, 30, 90)
CHARS_PER_TOKEN = 2.6  # of tool definitions, measured
MAX_ANSWER_TOKENS = 16_000


def load() -> dict[str, dict[str, str]]:
    # No file before the first choice: nothing is pinned.
    return json.loads(PINS_PATH.read_text(encoding="utf-8")) if PINS_PATH.exists() else {}


def pinned(channel: str) -> list[str]:
    pins = load()
    return sorted(pins[channel]) if channel in pins else []


def _save(pins: dict[str, dict[str, str]]) -> None:
    tmp = PINS_PATH.with_name(PINS_PATH.name + ".tmp")
    tmp.write_text(json.dumps(pins, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, PINS_PATH)


def _catalog(cfg: Config) -> dict[str, dict]:
    """Full tool name -> {description, chars} of every configured server that has listed its tools. One that is opened
    as a whole (open_when) has nothing to pin."""
    found: dict[str, dict] = {}
    for server in ("pris", *(name for name, spec in cfg.mcp_servers.items() if "open_when" not in spec)):
        path = CATALOG_DIR / f"{server}.json"
        if path.exists():
            found |= {f"mcp__{server}__{n}": t for n, t in json.loads(path.read_text(encoding="utf-8")).items()}
    return found


def _evidence(channel: str, catalog: dict[str, dict], now: float) -> str:
    """What the channel used, one line per tool, and the never used ones by name."""
    since = now - WINDOWS_DAYS[-1] * 86400
    totals = [db.count_conversations_since(channel, now - d * 86400) for d in WINDOWS_DAYS]
    uses: dict[str, list[dict]] = {}
    for row in db.tool_uses_by_conversation(channel, since):
        uses.setdefault(row["tool_name"], []).append(row)
    history_days = (now - db.first_audit_at()) / 86400
    lines = [f"Tool use is recorded since {history_days:.0f} days ago: a longer window holds no more than that."] if history_days < WINDOWS_DAYS[-1] else []
    lines += [f"Conversations in the last {'/'.join(map(str, WINDOWS_DAYS))} days: {'/'.join(map(str, totals))}"]
    used = {name: uses[name] for name in catalog if name in uses}
    for name, rows in sorted(used.items(), key=lambda item: -len(item[1])):
        counts = [sum(r["first_at"] > now - d * 86400 for r in rows) for d in WINDOWS_DAYS]
        lines.append(
            f"- {name}: {round(catalog[name]['chars'] / CHARS_PER_TOKEN)} tokens; used in {'/'.join(map(str, counts))} conversations, "
            f"{sum(r['calls'] for r in rows)} calls, last {round((now - max(r['last_at'] for r in rows)) / 86400)} days ago; "
            f"a skill was loaded first in {sum(r['after_skill'] for r in rows)} of {len(rows)}; "
            f"median {sorted(r['tool_calls'] for r in rows)[len(rows) // 2]} tool calls in those conversations"
        )
    unused = [n for n in catalog if n not in used]
    lines.append(f"- never used in {WINDOWS_DAYS[-1]} days: {', '.join(unused) if unused else 'none'}")
    return "\n".join(lines)


def _parse(answer: str, channels: list[str], catalog: dict[str, dict]) -> dict[str, dict[str, str]]:
    start, end = answer.find("{"), answer.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"no JSON in the answer: {answer[:300]!r}")
    chosen = json.loads(answer[start:end + 1])
    if not isinstance(chosen, dict) or set(chosen) != set(channels):
        raise ValueError(f"expected exactly the channels {channels}: {answer[:300]!r}")
    for channel, tools in chosen.items():
        if not isinstance(tools, dict) or any(not isinstance(why, str) for why in tools.values()):
            raise ValueError(f"{channel} must map tools to reasons")
        if unknown := set(tools) - set(catalog):
            raise ValueError(f"{channel} names unknown tools: {', '.join(sorted(unknown))}")
    return chosen


async def choose(cfg: Config) -> list[str]:
    """Has the reflect channel's model choose the pinned tools of every channel with tools_on_demand and saves them.
    Returns one line per channel that changed. Raises, leaving the pins as they were, when the model's answer is not
    usable."""
    channels = [name for name, ch in cfg.channels.items() if ch.tools_on_demand]
    catalog = _catalog(cfg)
    if not channels or not catalog:
        return []
    now = time.time()
    before = load()
    current = {c: before[c] if c in before else {} for c in channels}
    prompt = scrub_secrets(load_prompt(
        "tool-pins",
        evidence="\n\n".join(f"## {c}\n{_evidence(c, catalog, now)}" for c in channels),
        current=json.dumps(current, ensure_ascii=False, indent=1),
        tools="\n".join(f"- {n}: {' '.join(t['description'].split())[:160]}" for n, t in catalog.items()),
    ), cfg.secret_values())
    async with httpx.AsyncClient(timeout=300.0) as client:
        r = await client.post(
            f"{cfg.llm.base_url}/v1/messages",
            headers={"x-api-key": cfg.llm.api_key, "anthropic-version": "2023-06-01"},
            json={
                "model": cfg.models[cfg.channels["reflect"].main.role].model,
                "max_tokens": MAX_ANSWER_TOKENS,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
    r.raise_for_status()
    chosen = _parse("".join(b["text"] for b in r.json()["content"] if b["type"] == "text"), channels, catalog)
    _save(before | chosen)
    changes: list[str] = []
    for channel in channels:
        added, removed = sorted(set(chosen[channel]) - set(current[channel])), sorted(set(current[channel]) - set(chosen[channel]))
        if added or removed:
            changes.append(f"{channel}: " + "; ".join(
                f"{label} {', '.join(n.removeprefix('mcp__') for n in names)}"
                for label, names in (("added", added), ("removed", removed)) if names
            ))
    log.info("Pinned tools chosen: %s", "; ".join(changes) if changes else "no change")
    return changes
