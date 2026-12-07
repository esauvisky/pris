"""Skill tiers organized by directory:
- shipped: src/skills/<name>/ (read-only, baked in source)
- approved: brain/skills/approved/<name>/ (frozen; turn edits are held in brain/skills/proposals/<name>/)
- learned: brain/skills/learned/<name>/ (created/edited by turns and reflection with edit_skills)
- archive: brain/skills/archive/<name>/ (retired unused skills, not loaded by the CLI)

workspace/.claude/skills/ holds flat symlinks to every active skill (shipped, approved, learned) so the CLI
discovers them one level deep without polluting brain/skills/ with symlinks."""
import filecmp
import logging
import os
import shutil
from collections.abc import Callable
from pathlib import Path

from pris.core import brain
from pris.core.brain import BrainCommit
from pris.core.config import (
    APPROVED_SKILLS_DIR,
    ARCHIVE_SKILLS_DIR,
    BRAIN_DIR,
    LEARNED_SKILLS_DIR,
    PROPOSALS_SKILLS_DIR,
    SHIPPED_SKILLS_DIR,
    WORKSPACE_SKILLS_DIR,
)

PROPOSALS_DIR = PROPOSALS_SKILLS_DIR
ARCHIVE_DIR = ARCHIVE_SKILLS_DIR

log = logging.getLogger("pris.skills")


def _tier_names(directory: Path) -> frozenset[str]:
    if not directory.is_dir():
        return frozenset()
    return frozenset(
        entry.name
        for entry in directory.iterdir()
        if entry.is_dir() and ((entry / "SKILL.md").is_file() or (entry / "SKILL.md.disabled").is_file())
    )


def approved_names() -> frozenset[str]:
    """Names of skills currently in brain/skills/approved/."""
    return _tier_names(APPROVED_SKILLS_DIR)


def tier(name: str) -> str:
    """"shipped", "approved" or "learned". ValueError on a bad name, KeyError on an unknown skill."""
    # brain.get_skill validates the name, ensures it exists, and rejects duplicates across tiers.
    if brain.get_skill(name)["shipped"]:
        return "shipped"
    return "approved" if (APPROVED_SKILLS_DIR / name).is_dir() else "learned"


def sync_workspace_skills() -> list[str]:
    """Maintains workspace/.claude/skills/<name> symlinks for every active shipped, approved and learned skill.
    Replaces an old directory symlink at workspace/.claude/skills and removes stale skill links."""
    if WORKSPACE_SKILLS_DIR.is_symlink():
        WORKSPACE_SKILLS_DIR.unlink()
    WORKSPACE_SKILLS_DIR.mkdir(parents=True, exist_ok=True)

    targets: dict[str, Path] = {}
    for base in (SHIPPED_SKILLS_DIR, APPROVED_SKILLS_DIR, LEARNED_SKILLS_DIR):
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            if not ((entry / "SKILL.md").is_file() or (entry / "SKILL.md.disabled").is_file()):
                continue
            name = entry.name
            if name in targets:
                raise FileExistsError(f"skill name conflict across tiers: {name!r}")
            targets[name] = entry.resolve()

    for existing in list(WORKSPACE_SKILLS_DIR.iterdir()):
        if existing.name not in targets:
            if existing.is_symlink() or existing.is_file():
                existing.unlink()
            else:
                raise FileExistsError(f"unexpected non-symlink in {WORKSPACE_SKILLS_DIR}: {existing.name!r}")

    for name, target in targets.items():
        dest = WORKSPACE_SKILLS_DIR / name
        if dest.is_symlink():
            if Path(os.readlink(dest)) == target:
                continue
            dest.unlink()
            dest.symlink_to(target)
        elif dest.exists():
            raise FileExistsError(f"unexpected non-symlink in {WORKSPACE_SKILLS_DIR}: {name!r}")
        else:
            dest.symlink_to(target)

    return sorted(targets)


def approve(name: str) -> BrainCommit:
    """Moves brain/skills/learned/<name> to brain/skills/approved/<name> and commits 'admin: approve skill <name>'.
    KeyError on an unknown skill, ValueError on a shipped or already approved one."""
    with brain.lock:
        current = tier(name)
        if current != "learned":
            raise ValueError(f"skill {name!r} is {current}: only a learned skill can be approved")
        APPROVED_SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        (LEARNED_SKILLS_DIR / name).rename(APPROVED_SKILLS_DIR / name)
        sync_workspace_skills()
        return brain.commit_admin(
            BRAIN_DIR,
            f"approve skill {name}",
            paths=(f"skills/learned/{name}", f"skills/approved/{name}"),
        )


def origins() -> dict[str, dict]:
    """Skill name -> {"commit", "subject", "timestamp"} of the oldest brain commit that touched the skill, for
    every name the history knows. One git call, for the Skills list."""
    out = brain.git(BRAIN_DIR, "log", "--root", "--format=%x1e%H%x1f%s%x1f%ct%x1f", "--name-only", "--", "skills")
    found: dict[str, dict] = {}
    # The log is newest first, so the entry left for a name is its oldest commit.
    for chunk in out.split("\x1e")[1:]:
        sha, subject, ts, rest = chunk.split("\x1f", 3)
        entry = {"commit": sha, "subject": subject, "timestamp": int(ts)}
        for line in rest.splitlines():
            parts = line.split("/")
            if len(parts) >= 4 and parts[1] in ("approved", "learned"):
                found[parts[2]] = entry
            elif len(parts) >= 3 and parts[1] not in ("approved", "learned", "proposals", "archive"):
                # Pre-subdirectory history under skills/<name>/<file>.
                found[parts[1]] = entry
    return found


def origin(name: str) -> dict | None:
    """{"commit", "subject", "timestamp"} of the oldest brain commit that touched the skill."""
    found = origins()
    return found[name] if name in found else None


def divert_approved_changes(brain_dir: Path, can_edit: Callable[[str], bool]) -> tuple[str, ...]:
    """Holds a turn's uncommitted changes to committed approved skills for which can_edit(name) is true. Each
    changed directory under skills/approved/<name> is copied to skills/proposals/<name>/ (replacing any older
    proposal) and committed as 'proposal: <names>', and skills/approved/<name> goes back to HEAD. A deleted or
    invalid approved skill is restored with no proposal. Approved skills for which can_edit(name) is false are
    left dirty so brain.revert_disallowed reverts them as disallowed."""
    with brain.lock:
        committed = {
            line.split("/")[2]
            for line in brain.git(brain_dir, "ls-tree", "-d", "--name-only", "HEAD", "skills/approved/").splitlines()
            if line.count("/") >= 2
        }
        if not committed:
            return ()
        brain.git(brain_dir, "reset", "--mixed", "HEAD")
        status = brain.git(brain_dir, "status", "--porcelain=v1", "-z", "-uall", "--", "skills/approved")
        changed = {entry[3:].split("/")[2] for entry in status.split("\x00") if entry.count("/") >= 3}

        held: list[str] = []
        for name in sorted(changed & committed):
            if not can_edit(name):
                continue
            skill_dir = brain_dir / "skills" / "approved" / name
            if skill_dir.is_symlink() or (skill_dir / "SKILL.md").is_file() == (skill_dir / "SKILL.md.disabled").is_file():
                log.warning("Approved skill %s is missing or invalid in the working tree: restored, no proposal", name)
            else:
                proposal_dir = brain_dir / "skills" / "proposals" / name
                if proposal_dir.exists():
                    shutil.rmtree(proposal_dir)
                proposal_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(skill_dir, proposal_dir, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
                held.append(name)
            if skill_dir.is_symlink() or skill_dir.is_file():
                skill_dir.unlink()
            elif skill_dir.is_dir():
                shutil.rmtree(skill_dir)
            brain.git(brain_dir, "checkout", "HEAD", "--", f"skills/approved/{name}")
        if held:
            brain.git(brain_dir, "add", "-A", "--", *(f"skills/proposals/{name}" for name in held))
            if brain.has_staged(brain_dir):
                brain.git(brain_dir, "commit", "-m", f"proposal: {', '.join(held)}")
        return tuple(held)


def proposal_names() -> list[str]:
    """Names of the approved skills that have a proposal waiting, sorted."""
    if not PROPOSALS_DIR.is_dir():
        return []
    return sorted(entry.name for entry in PROPOSALS_DIR.iterdir() if entry.is_dir())


def get_proposal(name: str) -> dict:
    """{"name", "current", "proposed", "other_files"}: the skill file's text in skills/approved/<name> and in
    skills/proposals/<name>, and the other files that differ between them. KeyError when there is no proposal."""
    if name not in proposal_names():
        raise KeyError(name)
    roots = (APPROVED_SKILLS_DIR / name, PROPOSALS_DIR / name)
    texts: list[str] = []
    for root in roots:
        enabled = root / "SKILL.md"
        texts.append((enabled if enabled.is_file() else root / "SKILL.md.disabled").read_text(encoding="utf-8"))
    rels = sorted({
        path.relative_to(root).as_posix()
        for root in roots
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    })
    other: list[str] = []
    for rel in rels:
        if rel in ("SKILL.md", "SKILL.md.disabled"):
            continue
        current, proposed = roots[0] / rel, roots[1] / rel
        if not (current.is_file() and proposed.is_file() and filecmp.cmp(current, proposed, shallow=False)):
            other.append(rel)
    return {"name": name, "current": texts[0], "proposed": texts[1], "other_files": other}


def accept_proposal(name: str) -> BrainCommit:
    """Replaces skills/approved/<name> with its proposal and commits 'admin: accept proposal <name>'."""
    with brain.lock:
        if name not in proposal_names():
            raise KeyError(name)
        shutil.rmtree(APPROVED_SKILLS_DIR / name)
        (PROPOSALS_DIR / name).rename(APPROVED_SKILLS_DIR / name)
        sync_workspace_skills()
        return brain.commit_admin(
            BRAIN_DIR,
            f"accept proposal {name}",
            paths=(f"skills/approved/{name}", f"skills/proposals/{name}"),
        )


def discard_proposal(name: str) -> BrainCommit:
    """Removes the proposal and commits 'admin: discard proposal <name>'."""
    with brain.lock:
        if name not in proposal_names():
            raise KeyError(name)
        shutil.rmtree(PROPOSALS_DIR / name)
        return brain.commit_admin(BRAIN_DIR, f"discard proposal {name}", paths=(f"skills/proposals/{name}",))


def archive(name: str) -> BrainCommit:
    """Moves a skill from approved/ or learned/ to skills/archive/<name> and commits 'admin: archive skill <name>'.
    Drops any waiting proposal. KeyError on an unknown skill, ValueError on a bad name or a shipped skill,
    FileExistsError when the archive already holds that name."""
    with brain.lock:
        current = tier(name)
        if current == "shipped":
            raise ValueError("shipped skill cannot be archived")
        src_dir = APPROVED_SKILLS_DIR if current == "approved" else LEARNED_SKILLS_DIR
        target = ARCHIVE_DIR / name
        if target.exists():
            raise FileExistsError(f"the archive already holds a skill named {name!r}")
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        (src_dir / name).rename(target)
        paths = [f"skills/{current}/{name}", f"skills/archive/{name}"]
        if name in proposal_names():
            shutil.rmtree(PROPOSALS_DIR / name)
            paths.append(f"skills/proposals/{name}")
        sync_workspace_skills()
        return brain.commit_admin(BRAIN_DIR, f"archive skill {name}", paths=paths)


def archived_names() -> list[str]:
    """Names in brain/skills/archive/, sorted."""
    if not ARCHIVE_DIR.is_dir():
        return []
    return sorted(entry.name for entry in ARCHIVE_DIR.iterdir() if entry.is_dir())


def loadable(skills: str | list[str], learned_ok: bool) -> str | list[str]:
    """What the CLI is told to enable for a person: "all", or the sorted names of every shipped skill, the approved
    skills in the checklist and, with learned_ok, the learned ones in it. A switched-off skill is never in the list."""
    if skills == "all" and learned_ok:
        return "all"
    approved = approved_names()
    names: list[str] = []
    for item in brain.list_skills():
        if not item["enabled"]:
            continue
        if item["shipped"] or ((skills == "all" or item["name"] in skills) and (learned_ok or item["name"] in approved)):
            names.append(item["name"])
    return names
