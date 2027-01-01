import asyncio
import time

# Tools with no side effects outside brain/ (Agent's own subagent tool calls appear individually in events).
READ_ONLY_TOOLS = frozenset({
    "Read",
    "Grep",
    "Glob",
    "WebSearch",
    "WebFetch",
    "Skill",
    "ToolSearch",
    "Agent",
    "mcp__pris__session_search",
    "mcp__pris__cron_list",
    "mcp__pris__ask_user",
    "mcp__pris__classify",
})

# conversation id -> (monotonic time of the latest request, request count)
_marks: dict[str, tuple[float, int]] = {}


def note_request(conversation_id: str) -> None:
    count = _marks[conversation_id][1] + 1 if conversation_id in _marks else 1
    _marks[conversation_id] = (time.monotonic(), count)


async def wait_confirmed(conversation_id: str, confirm_seconds: float) -> bool:
    """True once confirm_seconds passed since the latest request of the conversation with no newer one.
    False when a newer request arrived meanwhile: the caller is superseded and must not run its side effect.
    KeyError without a mark."""
    count = _marks[conversation_id][1]
    while True:
        at, now_count = _marks[conversation_id]
        if now_count != count:
            return False
        remaining = at + confirm_seconds - time.monotonic()
        if remaining <= 0:
            return True
        await asyncio.sleep(remaining)
