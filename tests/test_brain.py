import subprocess

import pytest

from conftest import append, write
from pris.core import agent, brain, db, runtime
from pris.core.config import BRAIN_ARCHIVE_DIR, BRAIN_DIR


def git(*args: str) -> str:
    return brain.git(BRAIN_DIR, *args)


def pending() -> dict[str, str]:
    return {item["path"]: item["status"] for item in brain.pending(BRAIN_DIR)}


def test_snapshot_sees_changes_without_touching_the_index():
    before = brain.snapshot(BRAIN_DIR)
    assert before == brain.snapshot(BRAIN_DIR) == git("rev-parse", "HEAD^{tree}").strip()
    append("MEMORY.md", "\n- probe\n")
    write("skills/probe/SKILL.md", "---\nname: probe\ndescription: d\n---\n")
    (BRAIN_DIR / "IDENTITY.md").unlink()
    (BRAIN_DIR / "scripts" / "blob.bin").write_bytes(b"\x00\x01\xff" * 8)
    change = brain.changes_between(BRAIN_DIR, before, brain.snapshot(BRAIN_DIR))
    assert set(change.files) == {"MEMORY.md", "skills/probe/SKILL.md", "IDENTITY.md", "scripts/blob.bin"}
    assert "+- probe" in change.diff
    assert change.to_event() == {"type": "brain", "files": list(change.files), "diff": change.diff}
    assert git("diff", "--cached", "--name-only") == ""
    assert pending() == {"MEMORY.md": "modified", "skills/probe/SKILL.md": "new", "IDENTITY.md": "deleted", "scripts/blob.bin": "new"}


def test_pending_file_views():
    append("MEMORY.md", "\n- probe\n")
    write("memory/new.md", "# new\n")
    (BRAIN_DIR / "IDENTITY.md").unlink()
    (BRAIN_DIR / "scripts" / "blob.bin").write_bytes(b"\x00\x01\xff")
    modified = brain.pending_file(BRAIN_DIR, "MEMORY.md")
    assert modified["after"].endswith("- probe\n") and "probe" not in modified["before"] and not modified["binary"]
    assert brain.pending_file(BRAIN_DIR, "memory/new.md")["before"] is None
    assert brain.pending_file(BRAIN_DIR, "IDENTITY.md")["after"] is None
    assert brain.pending_file(BRAIN_DIR, "scripts/blob.bin")["binary"] is True


@pytest.mark.parametrize("path", ["../config.json", "SOUL.md", "/etc/passwd", "memory/missing.md"])
def test_only_pending_paths_are_served(path):
    with pytest.raises(KeyError):
        brain.pending_file(BRAIN_DIR, path)
    with pytest.raises(KeyError):
        brain.approve(BRAIN_DIR, [path])
    with pytest.raises(KeyError):
        brain.discard(BRAIN_DIR, [path], BRAIN_ARCHIVE_DIR)


def test_approve_commits_only_the_named_paths():
    append("MEMORY.md", "\n- keep\n")
    append("SOUL.md", "\nstill pending\n")
    committed = brain.approve(BRAIN_DIR, ["MEMORY.md"])
    assert committed.files == ("MEMORY.md",) and committed.commit == brain.head(BRAIN_DIR) == brain.own_head
    assert git("log", "-1", "--format=%s").strip() == "admin: approve MEMORY.md"
    assert pending() == {"SOUL.md": "modified"}
    with pytest.raises(ValueError):
        brain.approve(BRAIN_DIR, [])


def test_approve_edited_commits_the_edited_text():
    write("memory/topic.md", "draft\n")
    brain.approve_edited(BRAIN_DIR, "memory/topic.md", "trimmed\r\n")
    assert (BRAIN_DIR / "memory/topic.md").read_text() == "trimmed\n"
    assert git("log", "-1", "--format=%s").strip() == "admin: approve memory/topic.md (edited)"
    assert pending() == {}


def test_discard_restores_and_archives_a_patch_that_reapplies():
    write("memory/new.md", "# new\n")
    (BRAIN_DIR / "scripts" / "blob.bin").write_bytes(b"\x00\x01\xff" * 8)
    identity = (BRAIN_DIR / "IDENTITY.md").read_text()
    (BRAIN_DIR / "IDENTITY.md").unlink()
    append("SOUL.md", "\nuntouched pending edit\n")
    patch = brain.discard(BRAIN_DIR, ["memory/new.md", "scripts/blob.bin", "IDENTITY.md"], BRAIN_ARCHIVE_DIR)
    assert not (BRAIN_DIR / "memory/new.md").exists() and not (BRAIN_DIR / "scripts/blob.bin").exists()
    assert (BRAIN_DIR / "IDENTITY.md").read_text() == identity
    assert pending() == {"SOUL.md": "modified"}
    git("apply", str(patch))
    assert (BRAIN_DIR / "scripts/blob.bin").read_bytes() == b"\x00\x01\xff" * 8 and not (BRAIN_DIR / "IDENTITY.md").exists()


def test_revert_leaves_other_uncommitted_changes_alone():
    append("MEMORY.md", "\n- to be reverted\n")
    committed = brain.approve(BRAIN_DIR, ["MEMORY.md"])
    append("SOUL.md", "\npending\n")
    reverted = brain.revert_commits(BRAIN_DIR, [committed.commit])
    assert reverted is not None and "to be reverted" not in (BRAIN_DIR / "MEMORY.md").read_text()
    assert pending() == {"SOUL.md": "modified"}


def test_revert_refuses_over_an_uncommitted_change_and_keeps_it():
    append("SOUL.md", "\nfirst\n")
    committed = brain.approve(BRAIN_DIR, ["SOUL.md"])
    append("SOUL.md", "\nsecond, uncommitted\n")
    with pytest.raises(brain.BrainRevertError):
        brain.revert_commits(BRAIN_DIR, [committed.commit])
    assert "second, uncommitted" in (BRAIN_DIR / "SOUL.md").read_text()
    assert not (BRAIN_DIR / ".git" / "REVERT_HEAD").exists()


@pytest.mark.parametrize("path,allowed", [
    ("MEMORY.md", True), ("memory/topic.md", False), ("users/Bia.md", True), ("skills/actions/new-skill/SKILL.md", True),
    ("skills/knowledge/new-skill/scripts/run.py", True), ("skills/knowledge/pris-development/SKILL.md", False),
    ("skills/actions/SKILL.md", False), ("skills/new-skill/SKILL.md", False), ("skills/loose.md", False),
    ("SOUL.md", False), ("IDENTITY.md", False), ("prompts/harness.md", False), ("scripts/x.sh", False),
])
def test_reflection_paths(path, allowed):
    assert brain.is_reflect_allowed(path) is allowed


def test_reflection_rollback_keeps_earlier_uncommitted_edits(fake_run):
    soul = (BRAIN_DIR / "SOUL.md").read_text()
    append("SOUL.md", "\nEARLIER LIVE EDIT\n")
    conversation_id, run = fake_run("reflect")
    before, head_before = brain.snapshot(BRAIN_DIR), brain.head(BRAIN_DIR)
    append("SOUL.md", "REFLECTION TOUCHED THIS\n")
    append("MEMORY.md", "\n- learned\n")
    write("scripts/new.sh", "echo hi\n")
    runtime._settle_brain(conversation_id, run, before, head_before)
    assert (BRAIN_DIR / "SOUL.md").read_text() == soul + "\nEARLIER LIVE EDIT\n"
    assert not (BRAIN_DIR / "scripts/new.sh").exists()
    assert "- learned" in (BRAIN_DIR / "MEMORY.md").read_text()
    notice, change = db.conversation_events(conversation_id)
    assert notice["type"] == "notice" and "SOUL.md" in notice["text"] and "scripts/new.sh" in notice["text"]
    assert change["type"] == "brain" and change["files"] == ["MEMORY.md"] and "commit" not in change
    assert pending() == {"MEMORY.md": "modified", "SOUL.md": "modified"}


def test_a_persons_turn_keeps_everything_and_never_commits(fake_run):
    conversation_id, run = fake_run("telegram")
    before, head_before = brain.snapshot(BRAIN_DIR), brain.head(BRAIN_DIR)
    append("SOUL.md", "\nperson edit\n")
    write("prompts/cron.md", "override\n")
    runtime._settle_brain(conversation_id, run, before, head_before)
    events = db.conversation_events(conversation_id)
    assert [e["type"] for e in events] == ["brain"] and set(events[0]["files"]) == {"SOUL.md", "prompts/cron.md"}
    assert brain.head(BRAIN_DIR) == head_before


def test_an_admin_commit_during_a_turn_is_not_reported_but_an_outside_one_is(fake_run):
    conversation_id, run = fake_run("telegram")
    before, head_before = brain.snapshot(BRAIN_DIR), brain.head(BRAIN_DIR)
    append("MEMORY.md", "\n- admin saved this\n")
    brain.approve(BRAIN_DIR, ["MEMORY.md"])
    after = runtime._settle_brain(conversation_id, run, before, head_before)
    assert all("outside the harness" not in e.get("text", "") for e in db.conversation_events(conversation_id))
    head_before = brain.head(BRAIN_DIR)
    append("SOUL.md", "\nsneaky\n")
    subprocess.run(["git", "-C", str(BRAIN_DIR), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "sneaky"], check=True)
    runtime._settle_brain(conversation_id, run, after, head_before)
    assert "outside the harness" in db.conversation_events(conversation_id)[-1]["text"]


@pytest.mark.parametrize("command,blocked", [
    ("cd {b} && git commit -am x", True), ("git -C {b} add -A", True), ("cd {b} && git stash", True),
    ("cd ../brain && git checkout -- MEMORY.md", True), ('git -C "$PRIS_ROOT/brain" reset --hard', True),
    ("cd {b}/scripts && git clean -fd", True),
    ("git -C {b} log --oneline -5", False), ("cd {b} && git diff", False), ("cd {b} && git status --short", False),
    ("cd {b} && git show HEAD:MEMORY.md", False), ("cd {b} && git log --grep=reset", False),
    ("cd /srv/other && git commit -m x", False), ("cat {b}/MEMORY.md", False), ("grep -r commit {b}", False),
])
def test_git_guard(command, blocked):
    assert agent.brain_git_write(command.format(b=BRAIN_DIR)) is blocked
