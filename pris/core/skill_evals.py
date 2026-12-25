"""Skill evals: a skill's test cases, run once with the skill and once without it as contained turns
(channel skill-eval), then graded by a third turn. This module holds what needs no turn: where a skill's
cases live, reading and checking them, which skills a turn changed, and the totals of a run. The runs
themselves are pris.channels.skill_eval's.

A skill's cases are data, not brain: $PRIS_ROOT/data/skills/<name>/evals/evals.json,
{"evals": [{"name": "...", "prompt": "...", "expectations": ["...", ...]}, ...]}."""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from pris.core import brain, skills
from pris.core.config import DATA_DIR

MAX_CASES = 10
MAX_EXPECTATIONS = 10
_CASE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


@dataclass(frozen=True)
class EvalCase:
    name: str  # lowercase letters, digits and dashes
    prompt: str  # what a person would ask
    expectations: tuple[str, ...]  # what a good answer or plan does, each checkable from the transcript


def evals_path(skill: str) -> Path:
    """ValueError on a name that is not a skill name (it becomes a path)."""
    if brain._SKILL_NAME_RE.fullmatch(skill) is None:
        raise ValueError(f"invalid skill name: {skill!r}")
    return DATA_DIR / "skills" / skill / "evals" / "evals.json"


def load_cases(skill: str) -> list[EvalCase]:
    """The skill's test cases. FileNotFoundError when it has none; ValueError when the file is malformed."""
    return read_cases(evals_path(skill))


def read_cases(path: Path) -> list[EvalCase]:
    """The test cases in a file. FileNotFoundError when it does not exist; ValueError when it is malformed."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw) != {"evals"} or not isinstance(raw["evals"], list):
        raise ValueError(f"{path} must be an object with only an 'evals' list")
    if not 1 <= len(raw["evals"]) <= MAX_CASES:
        raise ValueError(f"{path} must have 1 to {MAX_CASES} cases, found {len(raw['evals'])}")
    cases: list[EvalCase] = []
    for index, item in enumerate(raw["evals"]):
        where = f"{path} case {index + 1}"
        if not isinstance(item, dict) or set(item) != {"name", "prompt", "expectations"}:
            raise ValueError(f"{where} must have exactly name, prompt and expectations")
        name, prompt, expectations = item["name"], item["prompt"], item["expectations"]
        if not isinstance(name, str) or _CASE_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"{where}: name must be lowercase letters, digits and dashes, found {name!r}")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"{where}: prompt must be a non-empty string")
        if (
            not isinstance(expectations, list)
            or not 1 <= len(expectations) <= MAX_EXPECTATIONS
            or any(not isinstance(e, str) or not e.strip() for e in expectations)
        ):
            raise ValueError(f"{where}: expectations must be 1 to {MAX_EXPECTATIONS} non-empty strings")
        cases.append(EvalCase(name=name, prompt=prompt.strip(), expectations=tuple(e.strip() for e in expectations)))
    if len({c.name for c in cases}) != len(cases):
        raise ValueError(f"{path}: case names must be unique")
    return cases


def require_runnable(skill: str) -> list[EvalCase]:
    """The cases of an active skill, as a run needs them. ValueError for a skill that is not active or a malformed
    file; FileNotFoundError when the skill has no cases."""
    if skill not in skills.active_skill_names():
        raise ValueError(f"no active skill named {skill!r}")
    path = evals_path(skill)
    if not path.is_file():
        raise FileNotFoundError(f"skill {skill!r} has no test cases: write {path}")
    return load_cases(skill)


def changed_skills(events: list[dict]) -> list[str]:
    """Names of the brain skills a turn's brain events changed (skills/<category>/<name>/...), in first-seen order."""
    names: list[str] = []
    for ev in events:
        if ev["type"] != "brain":
            continue
        for rel in ev["files"]:
            parts = rel.split("/")
            if len(parts) >= 4 and parts[0] == "skills" and parts[1] in brain.SKILL_CATEGORY_DIRS and parts[2] not in names:
                names.append(parts[2])
    return names


def summarize(cases: list[dict]) -> dict:
    """Totals of a run's graded cases: expectations met with and without the skill, how often the skill loaded,
    and the tokens and cost of every turn the run started."""
    expectations = [e for case in cases for e in case["expectations"]]
    total = len(expectations)
    with_met = sum(1 for e in expectations if e["with_skill"])
    without_met = sum(1 for e in expectations if e["without_skill"])
    usages = [case[part]["usage"] for case in cases for part in ("with_skill", "without_skill", "grader")]
    costs = [u["cost_usd"] for u in usages if u["cost_usd"] is not None]
    return {
        "cases": len(cases),
        "expectations": total,
        "met_with_skill": with_met,
        "met_without_skill": without_met,
        "pass_rate_with_skill": None if total == 0 else round(with_met / total, 3),
        "pass_rate_without_skill": None if total == 0 else round(without_met / total, 3),
        "skill_loaded": sum(1 for case in cases if case["with_skill"]["skill_loaded"]),
        "input_tokens": sum(u["input_tokens"] for u in usages),
        "output_tokens": sum(u["output_tokens"] for u in usages),
        "cache_read_tokens": sum(u["cache_read_tokens"] for u in usages),
        "cache_creation_tokens": sum(u["cache_creation_tokens"] for u in usages),
        # None when no turn reported a cost (the gateway sends none).
        "cost_usd": round(sum(costs), 4) if costs else None,
    }
