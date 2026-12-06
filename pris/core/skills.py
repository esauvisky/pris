"""Skill tiers on top of brain/skills: shipped (a link into the source tree), approved (named in tiers.json) and
learned (every other skill)."""
import json

from pris.core import brain
from pris.core.brain import BrainCommit
from pris.core.config import BRAIN_DIR, SKILLS_DIR

TIERS_PATH = SKILLS_DIR / "tiers.json"            # {"approved": [sorted names]}; written only by this module for the admin panel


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
    current = tier(name)
    if current != "learned":
        raise ValueError(f"skill {name!r} is {current}: only a learned skill can be approved")
    # Also commits a skill directory nobody committed yet, so the approved version is in the last commit.
    brain.commit_external(BRAIN_DIR)
    TIERS_PATH.write_text(json.dumps({"approved": sorted(approved_names() | {name})}, indent=2) + "\n", encoding="utf-8")
    # tiers.json changed, so there is a commit.
    return brain.commit_admin(BRAIN_DIR, f"approve skill {name}")


def origins() -> dict[str, dict]:
    """Skill name -> {"commit", "subject", "timestamp"} of the oldest brain commit under skills/<name>/, for every
    name the history knows. One git call, for the Skills list."""
    out = brain._git(BRAIN_DIR, "log", "--root", "--format=%x1e%H%x1f%s%x1f%ct%x1f", "--name-only", "--", "skills")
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
