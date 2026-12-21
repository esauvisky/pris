"""Reflection evals: fixed days that nightly reflection is run on again, to check that it decides right: which
open topics it closes and keeps, which skills and brain files it changes. This module holds the cases and the
checks; the runs are pris.channels.skill_eval's (one queue for both kinds of eval).

A case is $PRIS_ROOT/data/reflection-evals/<name>/: case.json, transcripts.md (the day as reflection reads it),
topics.md (the open topics) and brain/ (the brain as it was before that night: a run works on a copy of it). case.json:
{"day": "YYYY-MM-DD", "source": "<reflect conversation id or null>",
 "topics": [{"conversation_id": "...", "name": "..."}],
 "expect": {"close": [ids], "keep": [ids], "skills": [names], "files": [brain paths], "expectations": [text]}}
close and keep must name the case's topics, each at most once; skills and files must change; expectations are
graded from the run's summary and brain diff."""
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pris.core import db, skill_evals
from pris.core.config import BRAIN_DIR, DATA_DIR

CASES_DIR = DATA_DIR / "reflection-evals"
_CASE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOPIC_HEADER_RE = re.compile(r"^## (.+) \(([0-9a-f-]{36})\) started ", re.M)


@dataclass(frozen=True)
class ReflectionCase:
    name: str
    day: str
    source: str | None  # the reflect conversation it was seeded from; None for a hand-written case
    topics: tuple[dict, ...]  # {"conversation_id", "name"}
    close: tuple[str, ...]
    keep: tuple[str, ...]
    skills: tuple[str, ...]
    files: tuple[str, ...]
    expectations: tuple[str, ...]
    dir: Path


def case_dir(name: str) -> Path:
    """ValueError on a name that is not lowercase letters, digits and dashes (it becomes a path)."""
    if not isinstance(name, str) or _CASE_NAME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid case name: {name!r}")
    return CASES_DIR / name


def _str_list(raw: dict, key: str, where: str) -> tuple[str, ...]:
    value = raw[key]
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ValueError(f"{where}: expect.{key} must be a list of non-empty strings")
    return tuple(v.strip() for v in value)


def parse_case(name: str, raw: dict) -> ReflectionCase:
    """ValueError when raw is not a valid case.json."""
    where = f"reflection eval {name}"
    if not isinstance(raw, dict) or set(raw) != {"day", "source", "topics", "expect"}:
        raise ValueError(f"{where}: case.json must have exactly day, source, topics and expect")
    if not isinstance(raw["day"], str) or _DAY_RE.fullmatch(raw["day"]) is None:
        raise ValueError(f"{where}: day must be YYYY-MM-DD")
    if raw["source"] is not None and not isinstance(raw["source"], str):
        raise ValueError(f"{where}: source must be a conversation id or null")
    topics = raw["topics"]
    if not isinstance(topics, list) or any(
        not isinstance(t, dict) or set(t) != {"conversation_id", "name"}
        or not isinstance(t["conversation_id"], str) or not isinstance(t["name"], str)
        for t in topics
    ):
        raise ValueError(f"{where}: topics must be a list of {{conversation_id, name}}")
    expect = raw["expect"]
    if not isinstance(expect, dict) or set(expect) != {"close", "keep", "skills", "files", "expectations"}:
        raise ValueError(f"{where}: expect must have exactly close, keep, skills, files and expectations")
    close, keep = _str_list(expect, "close", where), _str_list(expect, "keep", where)
    ids = [t["conversation_id"] for t in topics]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{where}: a topic is listed twice")
    unknown = [i for i in (*close, *keep) if i not in ids]
    if unknown:
        raise ValueError(f"{where}: expect names topics the case does not have: {', '.join(unknown)}")
    if len(set(close) | set(keep)) != len(close) + len(keep):
        raise ValueError(f"{where}: a topic is both in close and keep, or listed twice")
    case = ReflectionCase(
        name=name,
        day=raw["day"],
        source=raw["source"],
        topics=tuple(topics),
        close=close,
        keep=keep,
        skills=_str_list(expect, "skills", where),
        files=_str_list(expect, "files", where),
        expectations=_str_list(expect, "expectations", where),
        dir=case_dir(name),
    )
    if not case.close and not case.keep and not case.skills and not case.files and not case.expectations:
        raise ValueError(f"{where}: expect checks nothing")
    return case


def load_case(name: str) -> ReflectionCase:
    """FileNotFoundError for a case that does not exist or misses a file; ValueError when it is malformed."""
    path = case_dir(name)
    for file in ("case.json", "transcripts.md", "topics.md"):
        if not (path / file).is_file():
            raise FileNotFoundError(f"reflection eval {name} has no {file}")
    if not (path / "brain").is_dir():
        raise FileNotFoundError(f"reflection eval {name} has no brain/")
    return parse_case(name, json.loads((path / "case.json").read_text(encoding="utf-8")))


def list_cases() -> list[dict]:
    """Every case folder, sorted by name: {"name", "case" (a ReflectionCase's fields) or None, "error"}."""
    if not CASES_DIR.is_dir():
        return []
    out: list[dict] = []
    # A dot folder is a case being seeded.
    for path in sorted(p for p in CASES_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")):
        try:
            case = load_case(path.name)
        except (ValueError, FileNotFoundError, json.JSONDecodeError) as e:
            out.append({"name": path.name, "case": None, "error": str(e)})
            continue
        view = {k: v for k, v in case.__dict__.items() if k != "dir"}
        out.append({"name": path.name, "case": view, "error": None})
    return out


def save_case(name: str, raw: dict) -> ReflectionCase:
    """Replaces a case's case.json after checking it. FileNotFoundError for a case that does not exist."""
    path = case_dir(name)
    if not (path / "case.json").is_file():
        raise FileNotFoundError(f"no reflection eval named {name!r}")
    case = parse_case(name, raw)
    (path / "case.json").write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return case


def seed_case(name: str, reflect_conversation_id: str, transcripts_md: str, topics_md: str) -> ReflectionCase:
    """A new case from a past reflection run: the given transcripts and topics views (rebuilt now, in the current
    format, for that run's window and the topics it was offered), and expectations prefilled with what that run
    did: the topics it closed, the skills and brain files it changed. Its brain/ is the live brain with that run's
    changes undone. FileExistsError for a name already taken; ValueError when the conversation is not a reflection
    run or its changes no longer undo cleanly (a later edit touched the same lines)."""
    path = case_dir(name)
    if path.exists():
        raise FileExistsError(f"a reflection eval named {name!r} exists")
    conv = db.get_conversation(reflect_conversation_id)
    if conv is None or conv["source"] != "reflect":
        raise ValueError(f"{reflect_conversation_id} is not a reflection run")
    events = db.conversation_events(reflect_conversation_id)
    closed = [
        ev["input"]["conversation_id"] for ev in events
        if ev["type"] == "tool_use" and ev["name"] == "mcp__pris__close_topic"
    ]
    topics = [{"conversation_id": cid, "name": title} for title, cid in topic_headers(topics_md)]
    ids = [t["conversation_id"] for t in topics]
    files: list[str] = []
    for ev in events:
        if ev["type"] == "brain":
            files.extend(f for f in ev["files"] if f not in files)
    day = conv["title"].removeprefix("reflection ")
    raw = {
        "day": day,
        "source": reflect_conversation_id,
        "topics": topics,
        "expect": {
            "close": [i for i in ids if i in closed],
            "keep": [i for i in ids if i not in closed],
            "skills": skill_evals.changed_skills(events),
            "files": [f for f in files if not f.startswith("skills/")],
            "expectations": [],
        },
    }
    case = parse_case(name, raw)
    CASES_DIR.mkdir(parents=True, exist_ok=True)
    # Built aside and moved in whole, so a night that does not undo leaves no half-made case.
    build = Path(tempfile.mkdtemp(prefix=f".{name}-", dir=CASES_DIR))
    try:
        shutil.copytree(BRAIN_DIR, build / "brain", ignore=shutil.ignore_patterns(".git"), symlinks=True)
        for ev in reversed([ev for ev in events if ev["type"] == "brain"]):
            undo = subprocess.run(
                ["git", "apply", "-R", "-"], cwd=build / "brain", input=ev["diff"], capture_output=True, text=True
            )
            if undo.returncode != 0:
                raise ValueError(f"the run's changes to {', '.join(ev['files'])} no longer undo: {undo.stderr.strip()}")
        (build / "transcripts.md").write_text(transcripts_md, encoding="utf-8")
        (build / "topics.md").write_text(topics_md, encoding="utf-8")
        (build / "case.json").write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        build.rename(path)
    except BaseException:
        shutil.rmtree(build)
        raise
    return case


def topic_headers(topics_md: str) -> list[tuple[str, str]]:
    """(name, conversation_id) of each topic of a topics.md, in order."""
    return [(m.group(1), m.group(2)) for m in _TOPIC_HEADER_RE.finditer(topics_md)]


def check(case: ReflectionCase, closed: list[str], changed: list[str], outside: list[str]) -> dict:
    """The checks that need no grader. closed: topic ids the run closed; changed: brain paths it changed in its
    scratch copy; outside: live brain paths it tried to change (reverted)."""
    changed_skills = skill_evals.changed_skills([{"type": "brain", "files": changed}])
    out = {
        "close_missed": [i for i in case.close if i not in closed],
        "closed_but_keep": [i for i in case.keep if i in closed],
        "closed_unexpected": [i for i in closed if i not in case.close and i not in case.keep],
        "skills_missed": [s for s in case.skills if s not in changed_skills],
        "files_missed": [f for f in case.files if f not in changed],
        "outside_writes": outside,
    }
    out["passed"] = not any(out.values())
    return out
