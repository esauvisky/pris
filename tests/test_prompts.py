import pytest

from conftest import write
from pris.core import brain
from pris.core.config import BRAIN_DIR, load_prompt


def test_extras_follow_the_base_with_its_placeholders():
    write("prompts/cron-skill.extra.md", "EXTRA for {{name}}\n")
    text = load_prompt("cron-skill", name="n", path="p", body="b")
    assert text.endswith("b\n\nEXTRA for n")
    write("prompts/cron-skill.md", "OVERRIDE {{name}}\n")
    assert load_prompt("cron-skill", name="n", path="p", body="b") == "OVERRIDE n\n\nEXTRA for n"
    with pytest.raises(KeyError):
        write("prompts/cron-skill.extra.md", "{{missing}}\n")
        load_prompt("cron-skill", name="n", path="p", body="b")


def test_a_command_extra_is_appended_after_the_text_extra_and_failures_raise():
    write("prompts/cron-skill.extra.md", "TEXT\n")
    write("prompts/cron-skill.extra.sh", "echo '{{not a placeholder}}'\n")
    assert load_prompt("cron-skill", name="n", path="p", body="b").endswith("TEXT\n\n{{not a placeholder}}")
    write("prompts/cron-skill.extra.sh", "echo broken >&2; exit 3\n")
    with pytest.raises(RuntimeError, match="exited 3: broken"):
        load_prompt("cron-skill", name="n", path="p", body="b")


def test_an_extra_without_a_base_is_an_error():
    write("prompts/no-such-prompt.extra.md", "orphan\n")
    with pytest.raises(FileNotFoundError):
        load_prompt("no-such-prompt")


def test_the_context_prompts_are_gone_and_telegram_reply_loads():
    for name in ("harness-context", "voice-context", "reply-context"):
        with pytest.raises(FileNotFoundError):
            load_prompt(name)
    assert "QUOTE" in load_prompt("telegram-reply", quoted="QUOTE", text="T")


def test_admin_lists_each_prompt_once_and_edits_its_extras(admin_client):
    write("prompts/voice.extra.md", "x\n")
    names = [p["name"] for p in admin_client.get("/api/admin/prompts").json()["prompts"]]
    assert names.count("voice") == 1 and not any("." in n for n in names)
    voice = next(p for p in admin_client.get("/api/admin/prompts").json()["prompts"] if p["name"] == "voice")
    assert voice["has_extra"] and not voice["has_command"]
    groups = {p["name"]: (p["group"], p["family"]) for p in admin_client.get("/api/admin/prompts").json()["prompts"]}
    assert groups["voice"] == ("system", None) and groups["tool-classify"] == ("tools", None)
    assert groups["telegram-reply"] == ("wrappers", None)
    assert groups["effort-high"] == ("decision", "effort") and groups["session-route-new"] == ("decision", "voice-session")
    assert groups["voice-follow-up-yes"] == ("decision", "voice-follow-up")

    saved = admin_client.put("/api/admin/prompts/voice/command", json={"content": "echo hi\n"})
    assert saved.status_code == 200 and saved.json()["prompt"]["command"] == "echo hi\n" and saved.json()["commit"]
    assert (BRAIN_DIR / "prompts/voice.extra.sh").is_file()
    assert admin_client.post("/api/admin/prompts/voice/command/run").json() == {"output": "hi"}
    paths = brain.history_paths("prompt", "voice")
    assert paths == ("prompts/voice.md", "prompts/voice.extra.md", "prompts/voice.extra.sh")
    assert admin_client.delete("/api/admin/prompts/voice/command").json()["prompt"]["command"] is None
    assert admin_client.delete("/api/admin/prompts/voice/command").status_code == 404
    assert admin_client.post("/api/admin/prompts/voice/command/run").status_code == 404
    assert admin_client.put("/api/admin/prompts/voice/bogus", json={"content": "x"}).status_code == 400
    assert admin_client.put("/api/admin/prompts/nope/extra", json={"content": "x"}).status_code == 404
    write("prompts/voice.extra.sh", "exit 1\n")
    assert admin_client.post("/api/admin/prompts/voice/command/run").status_code == 502
