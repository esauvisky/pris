"""Skill tiers on top of brain/skills: shipped (a link into the source tree), approved (named in tiers.json) and
learned (every other skill). A turn's change to an approved skill is held in skill-proposals/ until an admin
decides; an archived skill moves to skills-archive/, where the CLI does not look."""
import filecmp
import json
import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from pris.core import brain
from pris.core.brain import BrainCommit
from pris.core.config import BRAIN_DIR, SKILLS_DIR

TIERS_PATH = SKILLS_DIR / "tiers.json"            # {"approved": [sorted names]}; written only by this module for the admin panel
PROPOSALS_DIR = BRAIN_DIR / "skill-proposals"     # <name>/ = the changed copy of an approved skill
ARCHIVE_DIR = BRAIN_DIR / "skills-archive"        # <name>/ = an archived skill

log = logging.getLogger("pris.skills")


def approved_names() -> frozenset[str]:
    """The names tiers.json lists. ValueError on a malformed file."""
    # No file: nothing was approved yet.
    if not TIERS_PATH.exists():
        return frozenset()
    data = json.loads(TIERS_PATH.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or set(data) != {"approved"}
        or not isinstance(data["approved"], list)
        or not all(isinstance(name, str) for name in data["approved"])
    ):
        raise ValueError(f'malformed {TIERS_PATH}: expected {{"approved": [names]}}')
    return frozenset(data["approved"])


def tier(name: str) -> str:
    """"shipped", "approved" or "learned". ValueError on a bad name, KeyError on an unknown skill."""
    # brain.get_skill checks the name and that the skill exists.
    if brain.get_skill(name)["shipped"]:
        return "shipped"
    return "approved" if name in approved_names() else "learned"


def approve(name: str) -> BrainCommit:
    """Adds a learned skill to tiers.json and commits 'admin: approve skill <name>'. KeyError on an unknown
    skill, ValueError on a shipped or already approved one."""
    with brain.lock:
        current = tier(name)
        if current != "learned":
            raise ValueError(f"skill {name!r} is {current}: only a learned skill can be approved")
        TIERS_PATH.write_text(json.dumps({"approved": sorted(approved_names() | {name})}, indent=2) + "\n", encoding="utf-8")
        # Include skills/<name> so an uncommitted skill directory is committed as the approved version;
        # tiers.json changed, so there is always a commit.
        return brain.commit_admin(BRAIN_DIR, f"approve skill {name}", paths=(f"skills/{name}", "skills/tiers.json"))


def origins() -> dict[str, dict]:
    """Skill name -> {"commit", "subject", "timestamp"} of the oldest brain commit under skills/<name>/, for every
    name the history knows. One git call, for the Skills list."""
    out = brain.git(BRAIN_DIR, "log", "--root", "--format=%x1e%H%x1f%s%x1f%ct%x1f", "--name-only", "--", "skills")
    found: dict[str, dict] = {}
    # The log is newest first, so the entry left for a name is its oldest commit.
    for chunk in out.split("\x1e")[1:]:
        sha, subject, ts, rest = chunk.split("\x1f", 3)
        entry = {"commit": sha, "subject": subject, "timestamp": int(ts)}
        for line in rest.splitlines():
            parts = line.split("/")
            # skills/<name>/<file>. Two parts is tiers.json or the link of a shipped skill.
            if len(parts) >= 3:
                found[parts[1]] = entry
    return found


def origin(name: str) -> dict | None:
    """{"commit", "subject", "timestamp"} of the oldest brain commit under skills/<name>/."""
    found = origins()
    # None: never committed. A shipped skill lives in the source tree; a new directory has no commit yet.
    return found[name] if name in found else None


def divert_approved_changes(brain_dir: Path, can_edit: Callable[[str], bool]) -> tuple[str, ...]:
    """Holds a turn's uncommitted changes to approved skills for which can_edit(name) is true. Each changed skill
    directory is copied to skill-proposals/<name>/ (replacing an older proposal) and committed there as
    'proposal: <names>', and skills/<name> goes back to the last commit. A deleted or invalid approved skill is
    put back and gets no proposal. Approved skills for which can_edit(name) is false are left dirty so
    brain.revert_disallowed reverts them as disallowed. Returns the names that have a proposal from this call."""
    with brain.lock:
        tiers = brain.blob_at(brain_dir, "HEAD", ("skills/tiers.json",))
        # No tiers.json in the last commit: nothing is approved.
        if tiers is None:
            return ()
        # The committed list, not the working tree's: the turn may have edited the file, and the gate reverts that
        # after this call.
        listed = set(json.loads(tiers)["approved"])
        # Only directories of the last commit: a listed name without one was deleted outside the admin panel.
        committed = {
            line.split("/")[1]
            for line in brain.git(brain_dir, "ls-tree", "-d", "--name-only", "HEAD", "skills/").splitlines()
        }
        brain.git(brain_dir, "reset", "--mixed", "HEAD")
        status = brain.git(brain_dir, "status", "--porcelain=v1", "-z", "-uall", "--", "skills")
        # Each entry is "XY skills/<name>/<file>"; an entry directly in skills/ belongs to no skill directory.
        changed = {entry[3:].split("/")[1] for entry in status.split("\x00") if entry.count("/") >= 2}

        held: list[str] = []
        for name in sorted(changed & listed & committed):
            # No running turn may edit skills: leave it dirty so brain.revert_disallowed reverts it as disallowed.
            if not can_edit(name):
                continue
            skill_dir = brain_dir / "skills" / name
            # Deleted, swapped for a link or a file, or holding both SKILL.md and SKILL.md.disabled:
            # no valid skill directory to hold, and copying a link would copy what it points to.
            if skill_dir.is_symlink() or (skill_dir / "SKILL.md").is_file() == (skill_dir / "SKILL.md.disabled").is_file():
                log.warning("Approved skill %s is missing or invalid in the working tree: restored, no proposal", name)
            else:
                proposal_dir = brain_dir / "skill-proposals" / name
                # An older proposal for the same skill is replaced.
                if proposal_dir.exists():
                    shutil.rmtree(proposal_dir)
                shutil.copytree(skill_dir, proposal_dir, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
                held.append(name)
            if skill_dir.is_symlink() or skill_dir.is_file():
                skill_dir.unlink()
            elif skill_dir.is_dir():
                shutil.rmtree(skill_dir)
            brain.git(brain_dir, "checkout", "HEAD", "--", f"skills/{name}")
        if held:
            brain.git(brain_dir, "add", "-A", "--", *(f"skill-proposals/{name}" for name in held))
            # Nothing staged: the change is the one the waiting proposal already holds.
            if brain.has_staged(brain_dir):
                brain.git(brain_dir, "commit", "-m", f"proposal: {', '.join(held)}")
        return tuple(held)


def proposal_names() -> list[str]:
    """Names of the approved skills that have a proposal waiting, sorted."""
    # No directory: no proposal was ever held.
    if not PROPOSALS_DIR.is_dir():
        return []
    return sorted(entry.name for entry in PROPOSALS_DIR.iterdir() if entry.is_dir())


def get_proposal(name: str) -> dict:
    """{"name", "current", "proposed", "other_files"}: the skill file's text in skills/<name> and in the proposal,
    and the other files that differ between the two directories. KeyError when there is no proposal."""
    # Membership in the directory listing also rejects names like "..".
    if name not in proposal_names():
        raise KeyError(name)
    roots = (SKILLS_DIR / name, PROPOSALS_DIR / name)
    texts: list[str] = []
    for root in roots:
        enabled = root / "SKILL.md"
        # A switched-off skill keeps its text in SKILL.md.disabled.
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
        # Listed when it is on one side only or its bytes differ.
        if not (current.is_file() and proposed.is_file() and filecmp.cmp(current, proposed, shallow=False)):
            other.append(rel)
    return {"name": name, "current": texts[0], "proposed": texts[1], "other_files": other}


def accept_proposal(name: str) -> BrainCommit:
    """Replaces skills/<name> with its proposal and commits 'admin: accept proposal <name>'. KeyError when there
    is no proposal."""
    with brain.lock:
        if name not in proposal_names():
            raise KeyError(name)
        shutil.rmtree(SKILLS_DIR / name)
        (PROPOSALS_DIR / name).rename(SKILLS_DIR / name)
        # The proposal left its directory, so there is a commit.
        return brain.commit_admin(
            BRAIN_DIR,
            f"accept proposal {name}",
            paths=(f"skills/{name}", f"skill-proposals/{name}"),
        )


def discard_proposal(name: str) -> BrainCommit:
    """Removes the proposal and commits 'admin: discard proposal <name>'. KeyError when there is none."""
    with brain.lock:
        if name not in proposal_names():
            raise KeyError(name)
        shutil.rmtree(PROPOSALS_DIR / name)
        # The proposal was committed when it was held, so there is a commit.
        return brain.commit_admin(BRAIN_DIR, f"discard proposal {name}", paths=(f"skill-proposals/{name}",))


def archive(name: str) -> BrainCommit:
    """Moves skills/<name> to skills-archive/<name> and commits 'admin: archive skill <name>'. An approved skill
    leaves tiers.json and a waiting proposal is dropped. KeyError on an unknown skill, ValueError on a bad name
    or a shipped skill, FileExistsError when the archive already holds that name."""
    with brain.lock:
        if tier(name) == "shipped":
            raise ValueError("shipped skill cannot be archived")
        target = ARCHIVE_DIR / name
        if target.exists():
            raise FileExistsError(f"the archive already holds a skill named {name!r}")
        ARCHIVE_DIR.mkdir(exist_ok=True)
        (SKILLS_DIR / name).rename(target)
        paths = [f"skills/{name}", f"skills-archive/{name}"]
        approved = approved_names()
        # Only an approved skill is named in tiers.json.
        if name in approved:
            TIERS_PATH.write_text(json.dumps({"approved": sorted(approved - {name})}, indent=2) + "\n", encoding="utf-8")
            paths.append("skills/tiers.json")
        # A waiting proposal has no skill left to be accepted into.
        if name in proposal_names():
            shutil.rmtree(PROPOSALS_DIR / name)
            paths.append(f"skill-proposals/{name}")
        # The directory moved, so there is a commit.
        return brain.commit_admin(BRAIN_DIR, f"archive skill {name}", paths=paths)


def archived_names() -> list[str]:
    """Names in skills-archive/, sorted."""
    # No directory: nothing was archived yet.
    if not ARCHIVE_DIR.is_dir():
        return []
    return sorted(entry.name for entry in ARCHIVE_DIR.iterdir() if entry.is_dir())


def loadable(skills: str | list[str], learned_ok: bool) -> str | list[str]:
    """What the CLI is told to enable for a person: "all", or the sorted names of every shipped skill, the approved
    skills in the checklist and, with learned_ok, the learned ones in it. skills is the checklist ("all" or names),
    learned_ok whether the person holds learned_skills. A switched-off skill is never in the list."""
    # Every skill of every tier: no filter, and skills created later are covered.
    if skills == "all" and learned_ok:
        return "all"
    approved = approved_names()
    names: list[str] = []
    for item in brain.list_skills():
        # SKILL.md.disabled: switched off in the admin panel.
        if not item["enabled"]:
            continue
        if item["shipped"] or ((skills == "all" or item["name"] in skills) and (learned_ok or item["name"] in approved)):
            names.append(item["name"])
    return names
