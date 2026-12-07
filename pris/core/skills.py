"""Skills live in two places: shipped ones in src/skills/<name>/ (read-only, baked in source) and the brain's in
brain/skills/<name>/ (created and edited by turns, reflection and the admin panel).

workspace/.claude/skills/ holds flat symlinks to every skill so the CLI discovers them one level deep."""
import os
from pathlib import Path

from pris.core import brain
from pris.core.config import BRAIN_DIR, SHIPPED_SKILLS_DIR, SKILLS_DIR, WORKSPACE_SKILLS_DIR


def sync_workspace_skills() -> list[str]:
    """Maintains workspace/.claude/skills/<name> symlinks for every shipped and brain skill and removes stale
    links. FileExistsError when a name is both shipped and in the brain."""
    WORKSPACE_SKILLS_DIR.mkdir(parents=True, exist_ok=True)

    targets: dict[str, Path] = {}
    for base in (SHIPPED_SKILLS_DIR, SKILLS_DIR):
        # Git keeps no empty directory: a brain without a skill of its own has no skills/ after a checkout.
        if base == SKILLS_DIR and not base.is_dir():
            continue
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            if not ((entry / "SKILL.md").is_file() or (entry / "SKILL.md.disabled").is_file()):
                continue
            name = entry.name
            if name in targets:
                raise FileExistsError(f"skill {name!r} is both shipped and in the brain")
            targets[name] = entry.resolve()

    for existing in list(WORKSPACE_SKILLS_DIR.iterdir()):
        if existing.name not in targets:
            if existing.is_symlink():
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

    return sorted(targets)


def origins() -> dict[str, dict]:
    """Skill name -> {"commit", "subject", "timestamp"} of the oldest brain commit that touched skills/<name>/,
    for every name the history knows. One git call, for the Skills list."""
    out = brain.git(BRAIN_DIR, "log", "--root", "--format=%x1e%H%x1f%s%x1f%ct%x1f", "--name-only", "--", "skills")
    found: dict[str, dict] = {}
    # The log is newest first, so the entry left for a name is its oldest commit.
    for chunk in out.split("\x1e")[1:]:
        sha, subject, ts, rest = chunk.split("\x1f", 3)
        entry = {"commit": sha, "subject": subject, "timestamp": int(ts)}
        for line in rest.splitlines():
            parts = line.split("/")
            if len(parts) >= 3:
                found[parts[1]] = entry
    return found
