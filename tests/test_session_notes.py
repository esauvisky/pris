"""What the CLI reports about the session itself, as notes and retries of the turn."""
import asyncio

from claude_agent_sdk import RateLimitEvent, RateLimitInfo, SystemMessage

from pris.channels.telegram import progress
from pris.core import agent
from test_progress import _progress


def _events(message, tmp_path):
    return agent._browser_events(message, tmp_path)


def _limit(status, **fields):
    return RateLimitEvent(rate_limit_info=RateLimitInfo(status=status, **fields), uuid="u", session_id="s")


def test_what_the_cli_reports_about_the_session_is_a_note_or_a_retry(tmp_path):
    def system(subtype, **data):
        return _events(SystemMessage(subtype=subtype, data=data), tmp_path)

    assert system("compact_boundary", compact_metadata={"trigger": "auto", "pre_tokens": 154_300, "post_tokens": 900}) == [
        {"type": "note", "text": "Conversation compacted from 154k to 900 tokens"}
    ]
    assert system("compact_boundary", compact_metadata={"trigger": "auto", "pre_tokens": 154_300}) == [
        {"type": "note", "text": "Conversation compacted at 154k tokens"}
    ]
    assert system("model_refusal_fallback", content="Switched to m2") == [{"type": "note", "text": "Switched to m2"}]
    retry = {"attempt": 3, "max_retries": 10, "retry_delay_ms": 1, "error": "overloaded"}
    assert system("api_retry", **retry, error_status=529) == [{"type": "retry", "text": "Retrying, attempt 3 of 10 (error 529)"}]
    assert system("api_retry", **retry, error_status=None) == [{"type": "retry", "text": "Retrying, attempt 3 of 10 (no connection)"}]
    [waiting] = system("api_retry", **retry, error_status=429, usage_limit={"resets_at": 1_800_000_000})
    assert waiting["type"] == "retry" and waiting["text"].startswith("Waiting for the usage limit to reset on ")
    assert system("status", status="requesting") == []


def test_a_plan_limit_is_a_note_only_when_there_is_something_to_warn_about(tmp_path):
    assert _events(_limit("allowed"), tmp_path) == []
    [close] = _events(_limit("allowed_warning", rate_limit_type="five_hour", resets_at=1_800_000_000), tmp_path)
    assert close["type"] == "note" and close["text"].startswith("The account is close to its 5-hour usage limit. It resets on ")
    assert _events(_limit("rejected"), tmp_path) == [{"type": "note", "text": "The account has reached its usage limit."}]


def test_telegram_shows_a_retry_until_the_turn_goes_on_and_keeps_a_note():
    async def play():
        p, _ = _progress()
        p.add({"type": "note", "text": "Conversation compacted at 154k tokens"})
        p.add({"type": "retry", "text": "Retrying, attempt 1 of 10 (error 529)"})
        during = p._live(0.0)
        p.add({"type": "thinking", "agent": None, "text": "Looking"})
        after = p._live(0.0)
        rows = p._rows([e for e in p._entries if isinstance(e, progress._Note)], 0.0)
        p.stop()
        return during, after, rows

    during, after, rows = asyncio.run(play())
    assert "Retrying, attempt 1 of 10" in during and "Retrying" not in after and "Looking" in after
    assert rows == "<footer>• Conversation compacted at 154k tokens</footer>"
