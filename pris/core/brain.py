from collections.abc import Callable, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading

lock = threading.RLock()

PERSONA_FILES: tuple[str, ...] = ("IDENTITY.md", "SOUL.md", "USER.md", "MEMORY.md")
REFLECT_ALLOWED_FILES: frozenset[str] = frozenset({"MEMORY.md", "USER.md"})
REFLECT_ALLOWED_PREFIXES: tuple[str, ...] = ("memory/", "skills/", "users/")
_STANDARD_BRAIN_DIRS: frozenset[str] = frozenset({"memory", "skills", "prompts", "scripts", "users"})

_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_PROMPT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


class BrainRevertError(RuntimeError):
    """Raised when git revert fails (e.g. conflict with later changes). brain_dir is left clean."""


@dataclass(frozen=True)
class BrainCommit:
    commit: str  # full 40-char git commit SHA
    files: tuple[str, ...]  # changed paths relative to brain_dir
    diff: str  # unified diff (`git show --format= --patch <sha>`)

    def to_event(self) -> dict:
        return {
            "type": "brain",
            "commit": self.commit,
            "files": list(self.files),
            "diff": self.diff,
        }


@dataclass(frozen=True)
class BrainLogEntry:
    commit: str           # 40-char SHA
    short: str            # 7-char SHA
    subject: str
    timestamp: int        # unix seconds
    files: tuple[str, ...]


@dataclass(frozen=True)
class BrainCommitDetail:
    commit: str
    short: str
    subject: str
    timestamp: int
    files: tuple[str, ...]
    diff: str


@dataclass(frozen=True)
class FileChange:
    commit: str
    short: str
    subject: str
    timestamp: int        # unix seconds
    added: int            # lines this commit added to the file
    removed: int          # lines this commit removed from the file


def _run_git(brain_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-C",
            str(brain_dir),
            "-c",
            "core.quotepath=false",
            "-c",
            "user.name=pris",
            "-c",
            "user.email=pris@local",
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _git_output(res: subprocess.CompletedProcess[str]) -> str:
    parts = [part.strip() for part in (res.stderr, res.stdout) if part.strip()]
    return "\n".join(parts)


def git(brain_dir: Path, *args: str) -> str:
    res = _run_git(brain_dir, *args)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({res.returncode}): {_git_output(res)}")
    return res.stdout


def _head_sha(brain_dir: Path) -> str:
    return git(brain_dir, "rev-parse", "HEAD").strip()


def has_staged(brain_dir: Path) -> bool:
    res = _run_git(brain_dir, "diff", "--cached", "--quiet")
    if res.returncode == 0:
        return False
    if res.returncode == 1:
        return True
    raise RuntimeError(f"git diff --cached --quiet failed ({res.returncode}): {_git_output(res)}")


def _read_commit(brain_dir: Path, sha: str) -> BrainCommit:
    files_out = git(brain_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha)
    files = tuple(line for line in files_out.splitlines() if line)
    diff = git(brain_dir, "show", "--format=", "--patch", sha)
    return BrainCommit(commit=sha, files=files, diff=diff)


def _dirty_paths(brain_dir: Path) -> list[tuple[str, str]]:
    """Resets the index to HEAD and returns (xy, rel_path) for every dirty or untracked file in brain_dir."""
    git(brain_dir, "reset", "--mixed", "HEAD")
    out = git(brain_dir, "status", "--porcelain=v1", "-z", "-uall")
    if not out:
        return []
    tokens = out.split("\x00")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token:
            i += 1
            continue
        xy = token[:2]
        rel_path = token[3:]
        i += 2 if xy[0] in ("R", "C") or xy[1] in ("R", "C") else 1
        entries.append((xy, rel_path))
    return entries


def init_repo(brain_dir: Path) -> str:
    """Writes brain_dir/.gitignore ('__pycache__/\\n'), runs `git init -b main`, sets local
    user.name=pris and user.email=pris@local, stages all files and commits 'initial brain'.
    Returns HEAD commit SHA. Raises FileExistsError if (brain_dir / '.git').exists()."""
    with lock:
        if (brain_dir / ".git").exists():
            raise FileExistsError(f"{brain_dir / '.git'} already exists")
        (brain_dir / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        git(brain_dir, "init", "-b", "main")
        git(brain_dir, "config", "user.name", "pris")
        git(brain_dir, "config", "user.email", "pris@local")
        git(brain_dir, "add", "-A")
        git(brain_dir, "commit", "-m", "initial brain")
        return _head_sha(brain_dir)


def commit_external(brain_dir: Path) -> str | None:
    """Runs `git add -A`. If `git diff --cached --quiet` exits 0, returns None.
    If it exits 1, commits with message 'external changes' and returns HEAD SHA."""
    with lock:
        git(brain_dir, "add", "-A")
        if not has_staged(brain_dir):
            return None
        git(brain_dir, "commit", "-m", "external changes")
        return _head_sha(brain_dir)


def commit_turn(
    brain_dir: Path,
    channel: str,
    user: str,
    title: str,
    *,
    is_allowed: Callable[[str], bool] | None = None,
) -> BrainCommit | None:
    """Stages dirty paths (all, or only those where is_allowed(rel_path) is True). If nothing is staged,
    returns None. Otherwise commits with subject '<channel> <user>: <one-line title>' (whitespace collapsed;
    '<channel> <user>' if title is blank) and returns BrainCommit."""
    with lock:
        if is_allowed is None:
            git(brain_dir, "add", "-A")
        else:
            paths = [rel for _, rel in _dirty_paths(brain_dir) if is_allowed(rel)]
            if not paths:
                return None
            git(brain_dir, "add", "-A", "--", *paths)
        if not has_staged(brain_dir):
            return None
        clean_title = " ".join(title.split())
        message = f"{channel} {user}: {clean_title}" if clean_title else f"{channel} {user}"
        git(brain_dir, "commit", "-m", message)
        return _read_commit(brain_dir, _head_sha(brain_dir))


def commit_admin(brain_dir: Path, message: str, *, paths: Sequence[str] | None = None) -> BrainCommit | None:
    """Stages changes in brain_dir (only paths when given, otherwise all). Returns None if nothing staged,
    else commits 'admin: <message>' and returns BrainCommit."""
    with lock:
        if paths is None:
            git(brain_dir, "add", "-A")
        else:
            if not paths:
                return None
            git(brain_dir, "reset", "--mixed", "HEAD")
            tracked = {
                line
                for line in git(brain_dir, "ls-tree", "-r", "--name-only", "HEAD", "--", *paths).splitlines()
                if line
            }
            to_stage = [
                p for p in paths
                if any(t == p or t.startswith(f"{p.rstrip('/')}/") for t in tracked)
                or (brain_dir / p).exists()
                or (brain_dir / p).is_symlink()
            ]
            if not to_stage:
                return None
            git(brain_dir, "add", "-A", "--", *to_stage)
        if not has_staged(brain_dir):
            return None
        git(brain_dir, "commit", "-m", f"admin: {message}")
        return _read_commit(brain_dir, _head_sha(brain_dir))


def revert_commits(brain_dir: Path, commits: Sequence[str], *, prefix: str = "undo") -> BrainCommit | None:
    """If commits is empty, returns None. Otherwise calls commit_external(brain_dir) first,
    then runs `git revert --no-commit` on `reversed(commits)` (newest first).
    On failure: if (brain_dir / '.git' / 'REVERT_HEAD').exists(), runs `git revert --abort`;
    raises BrainRevertError with stderr/stdout.
    If `git diff --cached --quiet` exits 0 (no net diff): runs `git revert --quit` when
    REVERT_HEAD exists and returns None.
    Otherwise commits with message '<prefix>: revert <short1>, <short2>, ...' (7-char SHAs in
    the order given) and returns BrainCommit."""
    if not commits:
        return None
    with lock:
        commit_external(brain_dir)
        res = _run_git(brain_dir, "revert", "--no-commit", *reversed(commits))
        revert_head = brain_dir / ".git" / "REVERT_HEAD"
        sequencer = brain_dir / ".git" / "sequencer"
        if res.returncode != 0:
            if revert_head.exists() or sequencer.exists():
                git(brain_dir, "revert", "--abort")
            # Older git omits REVERT_HEAD on `revert --no-commit` conflicts; reset and clean guarantee brain_dir is clean.
            git(brain_dir, "reset", "--hard", "HEAD")
            git(brain_dir, "clean", "-fd")
            detail = _git_output(res)
            raise BrainRevertError(detail if detail else f"git revert failed ({res.returncode})")
        if not has_staged(brain_dir):
            if revert_head.exists() or sequencer.exists():
                git(brain_dir, "revert", "--quit")
            return None
        shorts = ", ".join(sha[:7] for sha in commits)
        git(brain_dir, "commit", "-m", f"{prefix}: revert {shorts}")
        return _read_commit(brain_dir, _head_sha(brain_dir))


def log_commits(brain_dir: Path, limit: int = 50, offset: int = 0) -> list[BrainLogEntry]:
    """Reads `git log --root --skip=<offset> -n <limit>` with ASCII RS/US separators and --name-only."""
    if limit < 0:
        raise ValueError(f"limit must be >= 0, found {limit}")
    if offset < 0:
        raise ValueError(f"offset must be >= 0, found {offset}")
    if limit == 0:
        return []
    out = git(
        brain_dir,
        "log",
        "--root",
        f"--skip={offset}",
        "-n",
        str(limit),
        "--format=%x1e%H%x1f%s%x1f%ct%x1f",
        "--name-only",
    )
    entries: list[BrainLogEntry] = []
    for chunk in out.split("\x1e")[1:]:
        sha, subject, ts_str, rest = chunk.split("\x1f", 3)
        files = tuple(line for line in rest.splitlines() if line)
        entries.append(
            BrainLogEntry(
                commit=sha,
                short=sha[:7],
                subject=subject,
                timestamp=int(ts_str),
                files=files,
            )
        )
    return entries


def show_commit(brain_dir: Path, sha: str) -> BrainCommitDetail:
    """Validates sha matches ^[0-9a-fA-F]{4,40}$ (ValueError), resolves via
    `git rev-parse --verify <sha>^{commit}` (KeyError if unknown), returns BrainCommitDetail."""
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise ValueError(f"invalid commit sha: {sha!r}")
    res = _run_git(brain_dir, "rev-parse", "--verify", f"{sha}^{{commit}}")
    if res.returncode != 0:
        raise KeyError(sha)
    full_sha = res.stdout.strip()
    meta = git(brain_dir, "show", "-s", "--format=%s%x1f%ct", full_sha).rstrip("\n")
    subject, _, ts_str = meta.partition("\x1f")
    bc = _read_commit(brain_dir, full_sha)
    return BrainCommitDetail(
        commit=full_sha,
        short=full_sha[:7],
        subject=subject,
        timestamp=int(ts_str),
        files=bc.files,
        diff=bc.diff,
    )


def history_paths(kind: str, name: str) -> tuple[str, ...]:
    """Brain-relative paths whose commits are the history of one admin-editable file. kind is "persona", "prompt"
    or "skill"; a skill has two because disabling renames its file. ValueError on a bad kind or name, KeyError on
    an unknown persona file."""
    from pris.core.config import BRAIN_DIR, PROMPTS_DIR, SKILLS_DIR

    if kind == "persona":
        if name not in PERSONA_FILES:
            raise KeyError(name)
        return (name,)
    if kind == "prompt":
        _validate_prompt_name(name)
        return ((PROMPTS_DIR / f"{name}.md").relative_to(BRAIN_DIR).as_posix(),)
    if kind == "skill":
        if not isinstance(name, str) or _SKILL_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"invalid skill name: {name!r}")
        skill_dir = (SKILLS_DIR / name).relative_to(BRAIN_DIR).as_posix()
        return (f"{skill_dir}/SKILL.md", f"{skill_dir}/SKILL.md.disabled")
    raise ValueError(f"unknown history kind: {kind!r}")


def file_history(brain_dir: Path, rel_paths: Sequence[str], limit: int = 200) -> list[FileChange]:
    """Commits that changed any of rel_paths, newest first, with the lines each one added and removed there.
    A path that was never committed has no entries."""
    out = git(
        brain_dir,
        "log",
        "--root",
        "-M",
        "-n",
        str(limit),
        "--format=%x1e%H%x1f%s%x1f%ct%x1f",
        "--numstat",
        "--",
        *rel_paths,
    )
    changes: list[FileChange] = []
    for chunk in out.split("\x1e")[1:]:
        sha, subject, ts_str, rest = chunk.split("\x1f", 3)
        added = removed = 0
        for line in rest.splitlines():
            if not line:
                continue
            plus, minus, _path = line.split("\t", 2)
            # numstat prints "-" for a binary file, which has no line counts.
            if plus != "-":
                added += int(plus)
                removed += int(minus)
        changes.append(FileChange(commit=sha, short=sha[:7], subject=subject, timestamp=int(ts_str), added=added, removed=removed))
    return changes


def blob_at(brain_dir: Path, rev: str, rel_paths: Sequence[str]) -> str | None:
    """Content at rev of the one of rel_paths that exists there; None when the file did not exist at rev."""
    present = [line for line in git(brain_dir, "ls-tree", "--name-only", rev, "--", *rel_paths).splitlines() if line]
    if not present:
        return None
    return git(brain_dir, "show", f"{rev}:{present[0]}")


def file_change(brain_dir: Path, rel_paths: Sequence[str], sha: str) -> dict:
    """The file before and after one commit: {'commit': str, 'before': str | None, 'after': str | None}; None
    means the file did not exist on that side. ValueError on a malformed sha, KeyError on an unknown one."""
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise ValueError(f"invalid commit sha: {sha!r}")
    res = _run_git(brain_dir, "rev-parse", "--verify", f"{sha}^{{commit}}")
    if res.returncode != 0:
        raise KeyError(sha)
    full_sha = res.stdout.strip()
    # The first word is the commit itself; a root commit has no parent after it.
    parents = git(brain_dir, "rev-list", "--parents", "-n", "1", full_sha).split()[1:]
    return {
        "commit": full_sha,
        "before": blob_at(brain_dir, parents[0], rel_paths) if parents else None,
        "after": blob_at(brain_dir, full_sha, rel_paths),
    }


def _placeholders(text: str) -> list[str]:
    seen: list[str] = []
    for match in _PLACEHOLDER_RE.finditer(text):
        key = match.group(1)
        if key not in seen:
            seen.append(key)
    return seen


def _validate_prompt_name(name: str) -> None:
    if not isinstance(name, str) or _PROMPT_NAME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid prompt name: {name!r}")


def list_prompts() -> list[dict]:
    """Union of *.md stems in SHIPPED_PROMPTS_DIR and PROMPTS_DIR, sorted.
    Each item: {'name': str, 'has_shipped': bool, 'has_override': bool, 'placeholders': list[str]}."""
    from pris.core.config import PROMPTS_DIR, SHIPPED_PROMPTS_DIR

    names: set[str] = set()
    for p in SHIPPED_PROMPTS_DIR.iterdir():
        if p.is_file() and p.suffix == ".md":
            names.add(p.stem)
    # brain/prompts/ is an optional override directory.
    if PROMPTS_DIR.is_dir():
        for p in PROMPTS_DIR.iterdir():
            if p.is_file() and p.suffix == ".md":
                names.add(p.stem)
    out: list[dict] = []
    for name in sorted(names):
        shipped_path = SHIPPED_PROMPTS_DIR / f"{name}.md"
        override_path = PROMPTS_DIR / f"{name}.md"
        has_shipped = shipped_path.is_file()
        has_override = override_path.is_file()
        ref_path = shipped_path if has_shipped else override_path
        out.append({
            "name": name,
            "has_shipped": has_shipped,
            "has_override": has_override,
            "placeholders": _placeholders(ref_path.read_text(encoding="utf-8")),
        })
    return out


def get_prompt(name: str) -> dict:
    """Validates name matches ^[A-Za-z0-9_-]+$ (ValueError). Raises KeyError if neither shipped
    nor override exists. Returns:
    {'name': str, 'shipped': str | None, 'override': str | None,
     'has_override': bool, 'placeholders': list[str]}."""
    from pris.core.config import PROMPTS_DIR, SHIPPED_PROMPTS_DIR

    _validate_prompt_name(name)
    shipped_path = SHIPPED_PROMPTS_DIR / f"{name}.md"
    override_path = PROMPTS_DIR / f"{name}.md"
    shipped = shipped_path.read_text(encoding="utf-8") if shipped_path.is_file() else None
    override = override_path.read_text(encoding="utf-8") if override_path.is_file() else None
    if shipped is None and override is None:
        raise KeyError(name)
    ref_text = shipped if shipped is not None else override
    return {
        "name": name,
        "shipped": shipped,
        "override": override,
        "has_override": override is not None,
        "placeholders": _placeholders(ref_text),
    }


def save_prompt_override(name: str, content: str) -> BrainCommit | None:
    """Validates name exists (shipped or override; KeyError if not). Writes PROMPTS_DIR / f'{name}.md'
    and commits 'admin: update prompt <name>'."""
    from pris.core.config import BRAIN_DIR, PROMPTS_DIR, SHIPPED_PROMPTS_DIR

    _validate_prompt_name(name)
    shipped_path = SHIPPED_PROMPTS_DIR / f"{name}.md"
    override_path = PROMPTS_DIR / f"{name}.md"
    rel_path = override_path.relative_to(BRAIN_DIR).as_posix()
    with lock:
        if not shipped_path.is_file() and not override_path.is_file():
            raise KeyError(name)
        PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
        override_path.write_text(content.replace("\r\n", "\n"), encoding="utf-8")
        return commit_admin(BRAIN_DIR, f"update prompt {name}", paths=(rel_path,))


def reset_prompt_override(name: str) -> BrainCommit | None:
    """Validates name has a shipped default (ValueError if override-only) and an override file
    (FileNotFoundError if already default). Unlinks override and commits 'admin: reset prompt <name>'."""
    from pris.core.config import BRAIN_DIR, PROMPTS_DIR, SHIPPED_PROMPTS_DIR

    _validate_prompt_name(name)
    shipped_path = SHIPPED_PROMPTS_DIR / f"{name}.md"
    override_path = PROMPTS_DIR / f"{name}.md"
    rel_path = override_path.relative_to(BRAIN_DIR).as_posix()
    with lock:
        if not shipped_path.is_file():
            if not override_path.is_file():
                raise KeyError(name)
            raise ValueError(f"prompt {name!r} has no shipped default")
        if not override_path.is_file():
            raise FileNotFoundError(f"prompt {name!r} has no override")
        override_path.unlink()
        return commit_admin(BRAIN_DIR, f"reset prompt {name}", paths=(rel_path,))


def list_persona_files() -> list[dict]:
    """For each name in PERSONA_FILES:
    {'name': str, 'exists': bool, 'required': name == 'SOUL.md', 'size': int}."""
    from pris.core.config import BRAIN_DIR

    out: list[dict] = []
    for name in PERSONA_FILES:
        path = BRAIN_DIR / name
        exists = path.is_file()
        out.append({
            "name": name,
            "exists": exists,
            "required": name == "SOUL.md",
            "size": path.stat().st_size if exists else 0,
        })
    return out


def get_persona_file(name: str) -> dict:
    """Validates name in PERSONA_FILES (KeyError if not).
    Returns {'name': str, 'exists': bool, 'required': name == 'SOUL.md', 'content': str}."""
    from pris.core.config import BRAIN_DIR

    if name not in PERSONA_FILES:
        raise KeyError(name)
    path = BRAIN_DIR / name
    exists = path.is_file()
    return {
        "name": name,
        "exists": exists,
        "required": name == "SOUL.md",
        "content": path.read_text(encoding="utf-8") if exists else "",
    }


def save_persona_file(name: str, content: str) -> BrainCommit | None:
    """Validates name in PERSONA_FILES (KeyError if not). Refuses blank SOUL.md (ValueError).
    Writes BRAIN_DIR / name and commits 'admin: update <name>'."""
    from pris.core.config import BRAIN_DIR

    if name not in PERSONA_FILES:
        raise KeyError(name)
    text = content.replace("\r\n", "\n")
    if name == "SOUL.md" and not text.strip():
        raise ValueError("SOUL.md must not be blank")
    with lock:
        (BRAIN_DIR / name).write_text(text, encoding="utf-8")
        return commit_admin(BRAIN_DIR, f"update {name}", paths=(name,))


def _parse_skill_frontmatter(text: str) -> dict[str, str | None]:
    meta: dict[str, str | None] = {"description": None, "model": None, "effort": None}
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return meta
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return meta
    fm = lines[1:end_idx]
    i = 0
    while i < len(fm):
        line = fm[i]
        if not line or line[0].isspace() or line.lstrip().startswith("#"):
            i += 1
            continue
        key, sep, rest = line.partition(":")
        key = key.strip()
        if not sep or key not in meta:
            i += 1
            continue
        val = rest.strip()
        if val in ("|", "|-", "|+", ">", ">-", ">+"):
            fold = val.startswith(">")
            i += 1
            block_lines: list[str] = []
            indent: int | None = None
            while i < len(fm):
                bl = fm[i]
                if bl.strip() == "":
                    block_lines.append("")
                    i += 1
                    continue
                lead = len(bl) - len(bl.lstrip(" "))
                if lead == 0:
                    break
                if indent is None:
                    indent = lead
                block_lines.append(bl[min(indent, lead):])
                i += 1
            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            joined = (
                " ".join(part.strip() for part in block_lines if part.strip())
                if fold
                else "\n".join(block_lines)
            )
            meta[key] = joined if joined else None
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            inner = val[1:-1]
            if val[0] == '"':
                inner = inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
            else:
                inner = inner.replace("''", "'")
            meta[key] = inner if inner else None
        elif val and val not in ("null", "~"):
            meta[key] = val
        else:
            meta[key] = None
        i += 1
    return meta


def _resolve_skill_file(name: str) -> tuple[Path, Path, bool, bool]:
    from pris.core.config import SKILLS_DIR

    if not isinstance(name, str) or _SKILL_NAME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid skill name: {name!r}")
    skill_dir = SKILLS_DIR / name
    if not skill_dir.is_dir():
        raise KeyError(name)
    enabled_path = skill_dir / "SKILL.md"
    disabled_path = skill_dir / "SKILL.md.disabled"
    has_en = enabled_path.is_file()
    has_dis = disabled_path.is_file()
    if has_en and has_dis:
        raise RuntimeError(f"skill {name!r} has both SKILL.md and SKILL.md.disabled")
    if not has_en and not has_dis:
        raise KeyError(name)
    return skill_dir, (enabled_path if has_en else disabled_path), has_en, skill_dir.is_symlink()


def list_skills(usage: dict[str, dict] | None = None) -> list[dict]:
    """Lists skills under SKILLS_DIR sorted by name. Each item:
    {'name': str, 'description': str | None, 'model': str | None, 'effort': str | None,
     'enabled': bool, 'shipped': bool, 'last_used_at': float | None, 'use_count': int}."""
    from pris.core.config import SKILLS_DIR

    if not SKILLS_DIR.is_dir():
        return []
    out: list[dict] = []
    for entry in sorted(SKILLS_DIR.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        name = entry.name
        enabled_path = entry / "SKILL.md"
        disabled_path = entry / "SKILL.md.disabled"
        has_en = enabled_path.is_file()
        has_dis = disabled_path.is_file()
        if has_en and has_dis:
            raise RuntimeError(f"skill {name!r} has both SKILL.md and SKILL.md.disabled")
        if not has_en and not has_dis:
            continue
        file_path = enabled_path if has_en else disabled_path
        meta = _parse_skill_frontmatter(file_path.read_text(encoding="utf-8"))
        # Skills that have never been invoked have no row in the audit usage map.
        used = usage[name] if usage is not None and name in usage else None
        out.append({
            "name": name,
            "description": meta["description"],
            "model": meta["model"],
            "effort": meta["effort"],
            "enabled": has_en,
            "shipped": entry.is_symlink(),
            "last_used_at": None if used is None else used["last_used_at"],
            "use_count": 0 if used is None else used["use_count"],
        })
    return out


def get_skill(name: str, usage: dict[str, dict] | None = None) -> dict:
    """Validates name matches ^[A-Za-z0-9][A-Za-z0-9._-]*$ (ValueError) and exists (KeyError).
    Returns same dict as list_skills plus 'content': str."""
    _, file_path, enabled, shipped = _resolve_skill_file(name)
    content = file_path.read_text(encoding="utf-8")
    meta = _parse_skill_frontmatter(content)
    # Skills that have never been invoked have no row in the audit usage map.
    used = usage[name] if usage is not None and name in usage else None
    return {
        "name": name,
        "description": meta["description"],
        "model": meta["model"],
        "effort": meta["effort"],
        "enabled": enabled,
        "shipped": shipped,
        "last_used_at": None if used is None else used["last_used_at"],
        "use_count": 0 if used is None else used["use_count"],
        "content": content,
    }


def save_skill(name: str, content: str) -> BrainCommit | None:
    """Writes content to SKILL.md (if enabled) or SKILL.md.disabled (if disabled).
    Refuses shipped symlinked skills (ValueError). Commits 'admin: update skill <name>'."""
    from pris.core.config import BRAIN_DIR

    with lock:
        _, file_path, _, shipped = _resolve_skill_file(name)
        if shipped:
            raise ValueError("shipped skill cannot be edited or disabled")
        rel_path = file_path.relative_to(BRAIN_DIR).as_posix()
        file_path.write_text(content.replace("\r\n", "\n"), encoding="utf-8")
        return commit_admin(BRAIN_DIR, f"update skill {name}", paths=(rel_path,))


def set_skill_enabled(name: str, enabled: bool) -> BrainCommit | None:
    """Refuses shipped symlinked skills (ValueError). Renames SKILL.md <-> SKILL.md.disabled
    when changing state (returns None if already in requested state).
    Commits 'admin: enable skill <name>' or 'admin: disable skill <name>'."""
    from pris.core.config import BRAIN_DIR

    with lock:
        skill_dir, file_path, cur_enabled, shipped = _resolve_skill_file(name)
        if shipped:
            raise ValueError("shipped skill cannot be edited or disabled")
        if cur_enabled == enabled:
            return None
        target = skill_dir / ("SKILL.md" if enabled else "SKILL.md.disabled")
        old_rel = file_path.relative_to(BRAIN_DIR).as_posix()
        new_rel = target.relative_to(BRAIN_DIR).as_posix()
        file_path.rename(target)
        action = "enable" if enabled else "disable"
        return commit_admin(BRAIN_DIR, f"{action} skill {name}", paths=(old_rel, new_rel))


def shipped_skill_names(shipped_dir: Path | None = None) -> frozenset[str]:
    """Returns names of subdirectories in shipped_dir (default SHIPPED_SKILLS_DIR) containing SKILL.md.
    Raises FileNotFoundError if shipped_dir does not exist."""
    if shipped_dir is None:
        from pris.core.config import SHIPPED_SKILLS_DIR

        shipped_dir = SHIPPED_SKILLS_DIR
    if not shipped_dir.is_dir():
        raise FileNotFoundError(f"shipped skills directory not found: {shipped_dir}")
    return frozenset(
        entry.name
        for entry in shipped_dir.iterdir()
        if entry.is_dir() and (entry / "SKILL.md").is_file()
    )


def sync_shipped_skills(
    skills_dir: Path | None = None,
    shipped_dir: Path | None = None,
) -> list[str]:
    """Links every shipped skill from shipped_dir (default SHIPPED_SKILLS_DIR) into skills_dir (default SKILLS_DIR)."""
    if skills_dir is None or shipped_dir is None:
        from pris.core.config import SHIPPED_SKILLS_DIR, SKILLS_DIR

        if skills_dir is None:
            skills_dir = SKILLS_DIR
        if shipped_dir is None:
            shipped_dir = SHIPPED_SKILLS_DIR
    names = sorted(shipped_skill_names(shipped_dir))
    skills_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        target = (shipped_dir / name).resolve()
        dest = skills_dir / name
        if dest.is_symlink():
            if Path(os.readlink(dest)) == target:
                continue
            dest.unlink()
            dest.symlink_to(target)
        elif dest.exists():
            raise FileExistsError(f"shipped skill conflict: {dest} already exists as a brain skill")
        else:
            dest.symlink_to(target)
    return names


def is_reflect_allowed(rel_path: str, *, shipped_skills: frozenset[str] | None = None, allow_skills: bool = True) -> bool:
    """True iff rel_path (POSIX relative path inside brain_dir) is allowed for nightly reflection. With
    allow_skills false every skills/ path is refused: no conversation of the day is of somebody who may edit
    skills."""
    if rel_path in REFLECT_ALLOWED_FILES:
        return True
    if not rel_path.startswith(REFLECT_ALLOWED_PREFIXES):
        return False
    if rel_path.startswith("skills/"):
        # tiers.json is written by the admin panel only.
        if not allow_skills or rel_path == "skills/tiers.json":
            return False
        parts = rel_path.split("/")
        shipped = shipped_skill_names() if shipped_skills is None else shipped_skills
        return bool(parts[1]) and parts[1] not in shipped
    return True


def revert_disallowed(brain_dir: Path, is_allowed: Callable[[str], bool]) -> tuple[str, ...]:
    """Reverts every dirty or untracked path in brain_dir for which is_allowed(rel_path) is False."""
    with lock:
        entries = _dirty_paths(brain_dir)
        if not entries:
            return ()

        untracked: list[str] = []
        tracked: list[str] = []
        for xy, rel_path in entries:
            if is_allowed(rel_path):
                continue
            if xy == "??":
                untracked.append(rel_path)
            else:
                tracked.append(rel_path)

        brain_resolved = brain_dir.resolve()
        protected = {brain_resolved, *(brain_resolved / d for d in _STANDARD_BRAIN_DIRS)}
        reverted: set[str] = set()

        # Remove untracked paths first so directories/files blocking tracked checkouts are cleared before git checkout.
        for rel_path in untracked:
            target = brain_resolved / rel_path
            if target.is_symlink():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            parent = target.parent
            while True:
                if parent.is_symlink() or not parent.is_dir():
                    break
                parent_resolved = parent.resolve()
                if parent_resolved in protected or not parent_resolved.is_relative_to(brain_resolved):
                    break
                if any(parent.iterdir()):
                    break
                parent.rmdir()
                parent = parent.parent
            reverted.add(rel_path)

        for rel_path in tracked:
            target = brain_resolved / rel_path
            if not target.is_symlink() and target.is_dir():
                shutil.rmtree(target)
            git(brain_dir, "checkout", "HEAD", "--", rel_path)
            reverted.add(rel_path)

        return tuple(sorted(reverted))
