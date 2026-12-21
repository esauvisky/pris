"""Skills live in two places: shipped ones in src/skills/<name>/ (read-only, baked in source) and the brain's in
brain/skills/actions/<name>/ and brain/skills/knowledge/<name>/ (created and edited by turns, reflection and the admin panel).

workspace/.claude/skills/ holds flat symlinks to every skill so the CLI discovers them one level deep."""
import os
from dataclasses import dataclass
from pathlib import Path

from pris.core import brain
from pris.core.config import BRAIN_DIR, WORKSPACE_SKILLS_DIR


def sync_workspace_skills() -> list[str]:
    """Maintains workspace/.claude/skills/<name> symlinks for every skill in effect (a brain override of a shipped
    skill replaces it) and removes stale links. FileExistsError when two brain skills share a name."""
    WORKSPACE_SKILLS_DIR.mkdir(parents=True, exist_ok=True)

    targets: dict[str, Path] = {}
    for name, entry, _ in brain.skill_dirs():
        if name in targets:
            raise FileExistsError(f"skill {name!r} is defined more than once")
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


def active_skill_names() -> list[str]:
    """Names of the skills in effect and switched on (a SKILL.md, not SKILL.md.disabled), sorted."""
    return sorted(name for name, entry, _ in brain.skill_dirs() if (entry / "SKILL.md").is_file())


def origins() -> dict[str, dict]:
    """Skill name -> {"commit", "subject", "timestamp"} of the oldest brain commit that touched skills/<name>/ or
    skills/<category>/<name>/, for every name the history knows. One git call, for the Skills list."""
    out = brain.git(BRAIN_DIR, "log", "--root", "--format=%x1e%H%x1f%s%x1f%ct%x1f", "--name-only", "--", "skills")
    found: dict[str, dict] = {}
    # The log is newest first, so the entry left for a name is its oldest commit.
    for chunk in out.split("\x1e")[1:]:
        sha, subject, ts, rest = chunk.split("\x1f", 3)
        entry = {"commit": sha, "subject": subject, "timestamp": int(ts)}
        for line in rest.splitlines():
            parts = line.split("/")
            if len(parts) >= 4 and parts[1] in brain.SKILL_CATEGORY_DIRS:
                found[parts[2]] = entry
            elif len(parts) >= 3:
                found[parts[1]] = entry
    return found


@dataclass(frozen=True)
class JobSkill:
    name: str
    dir: Path
    body: str  # SKILL.md without its frontmatter
    model: str | None  # frontmatter model:, None when it sets none
    effort: str | None  # frontmatter effort:, None when it sets none


def read_job_skill(name: str) -> JobSkill:
    """The active skill `name` (switched on in the admin panel), as a cron job loads it. ValueError when there is
    no such skill or it is switched off."""
    found = [d for n, d, _ in brain.skill_dirs() if n == name]
    if not found or not (found[0] / "SKILL.md").is_file():
        raise ValueError(f"no active skill named {name!r}")
    text = (found[0] / "SKILL.md").read_text(encoding="utf-8")
    meta = brain._parse_skill_frontmatter(text)
    lines = text.replace("\r\n", "\n").split("\n")
    body = text
    if lines[0].strip() == "---":
        ends = [i for i in range(1, len(lines)) if lines[i].strip() == "---"]
        if not ends:
            raise ValueError(f"skill {name!r}: its frontmatter is not closed")
        body = "\n".join(lines[ends[0] + 1:])
    return JobSkill(name=name, dir=found[0], body=body.strip(), model=meta["model"], effort=meta["effort"])


def require_job_skills(names: list[str]) -> None:
    """ValueError unless every name is an active skill, each listed once."""
    if len(set(names)) != len(names):
        raise ValueError("a skill is listed twice")
    for name in names:
        read_job_skill(name)
