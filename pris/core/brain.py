from collections.abc import Iterator, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

lock = threading.RLock()
# The newest commit the harness itself made in this process. None: it has made none yet.
own_head: str | None = None

PERSONA_FILES: tuple[str, ...] = ("IDENTITY.md", "SOUL.md", "MEMORY.md")
REFLECT_ALLOWED_FILES: frozenset[str] = frozenset({"MEMORY.md"})
REFLECT_ALLOWED_PREFIXES: tuple[str, ...] = ("skills/", "users/")
_STANDARD_BRAIN_DIRS: frozenset[str] = frozenset({
    "skills",
    "prompts",
    "scripts",
    "users",
})

_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_PROMPT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SKILL_CATEGORY_DIRS: tuple[str, ...] = ("actions", "knowledge")
_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


class BrainRevertError(RuntimeError):
    """Raised when git revert fails (e.g. conflict with later changes). brain_dir is left clean."""


@dataclass(frozen=True)
class BrainCommit:
    commit: str  # full 40-char git commit SHA
    files: tuple[str, ...]  # changed paths relative to brain_dir
    diff: str  # unified diff (`git show --format= --patch <sha>`)


@dataclass(frozen=True)
class BrainChange:
    """What a turn changed in the working tree. Nothing of it is committed: it waits in the admin inbox."""
    files: tuple[str, ...]  # changed paths relative to brain_dir
    diff: str  # unified diff between the snapshot before the turn and the one after it

    def to_event(self) -> dict:
        return {"type": "brain", "files": list(self.files), "diff": self.diff}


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


def _run_git(brain_dir: Path, *args: str, index: Path | None = None) -> subprocess.CompletedProcess[str]:
    # index: a scratch index file, so a snapshot or a restore never touches the repository's own index.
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
        env=None if index is None else os.environ | {"GIT_INDEX_FILE": str(index)},
    )


def _git_output(res: subprocess.CompletedProcess[str]) -> str:
    parts = [part.strip() for part in (res.stderr, res.stdout) if part.strip()]
    return "\n".join(parts)


def git(brain_dir: Path, *args: str, index: Path | None = None) -> str:
    res = _run_git(brain_dir, *args, index=index)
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


def _own_commit(brain_dir: Path) -> BrainCommit:
    """The commit the harness just made, remembered so a turn can tell it from a commit made behind its back."""
    global own_head
    own_head = _head_sha(brain_dir)
    return _read_commit(brain_dir, own_head)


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


def snapshot(brain_dir: Path) -> str:
    """The tree SHA of the working tree as it is now: tracked, changed and new files, ignored ones left out."""
    with lock, tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        # Starting from the repository's index lets git skip the files whose stat data did not change.
        shutil.copyfile(brain_dir / ".git" / "index", index)
        git(brain_dir, "add", "-A", index=index)
        return git(brain_dir, "write-tree", index=index).strip()


def changes_between(brain_dir: Path, before: str, after: str) -> BrainChange | None:
    """What differs between two snapshot trees. None when nothing does."""
    files = tuple(p for p in git(brain_dir, "diff", "--name-only", "-z", before, after).split("\x00") if p)
    if not files:
        return None
    return BrainChange(files=files, diff=git(brain_dir, "diff", before, after))


def head(brain_dir: Path) -> str:
    return _head_sha(brain_dir)


def pending(brain_dir: Path) -> list[dict]:
    """The uncommitted changes, by path: {"path", "status": "new" | "modified" | "deleted"}."""
    with lock:
        entries = _dirty_paths(brain_dir)
    out = []
    for xy, rel_path in entries:
        status = "new" if xy == "??" else ("deleted" if "D" in xy else "modified")
        out.append({"path": rel_path, "status": status})
    return sorted(out, key=lambda item: item["path"])


def pending_patch(brain_dir: Path, paths: Sequence[str]) -> str:
    """A binary-safe patch (for `git apply`) of the uncommitted changes to paths, new files included."""
    with lock, tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        shutil.copyfile(brain_dir / ".git" / "index", index)
        git(brain_dir, "add", "-A", "--", *paths, index=index)
        return git(brain_dir, "diff", "--cached", "--binary", "HEAD", "--", *paths, index=index)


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
        return _own_commit(brain_dir)


def _require_pending(brain_dir: Path, paths: Sequence[str]) -> None:
    if not paths:
        raise ValueError("no paths given")
    known = {item["path"] for item in pending(brain_dir)}
    missing = sorted(set(paths) - known)
    if missing:
        raise KeyError(f"not an uncommitted change: {', '.join(missing)}")


def pending_file(brain_dir: Path, rel_path: str) -> dict:
    """One uncommitted change: {"path", "status", "binary", "before", "after"}. before is the committed text
    (None for a new file), after the working tree's (None for a deleted file); both None for a binary file.
    KeyError when rel_path is not an uncommitted change."""
    with lock:
        _require_pending(brain_dir, [rel_path])
        status = next(item["status"] for item in pending(brain_dir) if item["path"] == rel_path)
        raw = None if status == "deleted" else (brain_dir / rel_path).read_bytes()
        before = None if status == "new" else git(brain_dir, "show", f"HEAD:{rel_path}")
    # NUL bytes or invalid UTF-8: not a text file, so there is no diff to show.
    binary = raw is not None and (b"\x00" in raw or _decodes(raw) is None)
    if binary:
        return {"path": rel_path, "status": status, "binary": True, "before": None, "after": None}
    after = None if raw is None else raw.decode("utf-8")
    return {"path": rel_path, "status": status, "binary": False, "before": before, "after": after}


def _decodes(raw: bytes) -> str | None:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def approve(brain_dir: Path, paths: Sequence[str]) -> BrainCommit:
    """Commits the uncommitted changes to paths as 'admin: approve ...'. ValueError on no paths, KeyError when a
    path is not an uncommitted change."""
    with lock:
        _require_pending(brain_dir, paths)
        what = paths[0] if len(paths) == 1 else f"{len(paths)} changes"
        return commit_admin(brain_dir, f"approve {what}", paths=paths)


def approve_edited(brain_dir: Path, rel_path: str, content: str) -> BrainCommit:
    """Replaces an uncommitted change's file with content and commits it as 'admin: approve <path> (edited)'.
    KeyError when rel_path is not an uncommitted change."""
    with lock:
        _require_pending(brain_dir, [rel_path])
        (brain_dir / rel_path).write_text(content.replace("\r\n", "\n"), encoding="utf-8")
        committed = commit_admin(brain_dir, f"approve {rel_path} (edited)", paths=(rel_path,))
        if committed is None:
            raise ValueError("the edited file equals the committed one: discard the change instead")
        return committed


def discard(brain_dir: Path, paths: Sequence[str], archive_dir: Path) -> Path:
    """Puts paths back to the last commit. The discarded changes are first saved in archive_dir as one patch
    that `git apply` restores. Returns the patch file. ValueError on no paths, KeyError when a path is not an
    uncommitted change."""
    with lock:
        _require_pending(brain_dir, paths)
        archive_dir.mkdir(parents=True, exist_ok=True)
        patch_path = archive_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.patch"
        patch_path.write_text(pending_patch(brain_dir, paths), encoding="utf-8")
        restore(brain_dir, "HEAD", paths)
        return patch_path


def revert_commits(brain_dir: Path, commits: Sequence[str]) -> BrainCommit | None:
    """Reverts commits (newest first) in one commit 'admin: revert <short1>, <short2>, ...'. Uncommitted changes
    to other files stay as they are. None when commits is empty or the revert has no net diff. BrainRevertError
    when git refuses: a conflict with later commits, or an uncommitted change to a file the revert touches."""
    if not commits:
        return None
    with lock:
        git(brain_dir, "reset", "--mixed", "HEAD")
        res = _run_git(brain_dir, "revert", "--no-commit", *reversed(commits))
        if res.returncode != 0:
            # Nothing to abort when git refused before it started (a dirty file in the way).
            if (brain_dir / ".git" / "REVERT_HEAD").exists() or (brain_dir / ".git" / "sequencer").exists():
                git(brain_dir, "revert", "--abort")
            raise BrainRevertError(_git_output(res))
        if not has_staged(brain_dir):
            # The reverts cancel each other out: git still waits for a commit.
            git(brain_dir, "revert", "--quit")
            return None
        shorts = ", ".join(sha[:7] for sha in commits)
        git(brain_dir, "commit", "-m", f"admin: revert {shorts}")
        return _own_commit(brain_dir)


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
    or "skill"; a skill has SKILL.md and SKILL.md.disabled (disabling renames its file) under every directory it can
    have had: skills/<name>/ before the categories and skills/<category>/<name>/ now. ValueError on a bad kind or
    name, KeyError on an unknown persona file. A prompt's history covers its override and both extras."""
    from pris.core.config import BRAIN_DIR

    if kind == "persona":
        if name not in PERSONA_FILES:
            raise KeyError(name)
        return (name,)
    if kind == "prompt":
        _validate_prompt_name(name)
        paths = _prompt_paths(name)
        return tuple(paths[k].relative_to(BRAIN_DIR).as_posix() for k in ("override", "extra", "command"))
    if kind == "skill":
        if not isinstance(name, str) or _SKILL_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"invalid skill name: {name!r}")
        dirs = (f"skills/{name}", *(f"skills/{category}/{name}" for category in SKILL_CATEGORY_DIRS))
        return tuple(f"{d}/{f}" for d in dirs for f in ("SKILL.md", "SKILL.md.disabled"))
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


# The files a deployment adds to a prompt, by kind (see config.load_prompt).
def _prompt_addition_suffix(kind: str) -> str:
    from pris.core.config import PROMPT_COMMAND_SUFFIX, PROMPT_EXTRA_SUFFIX

    suffixes = {"extra": PROMPT_EXTRA_SUFFIX, "command": PROMPT_COMMAND_SUFFIX}
    if kind not in suffixes:
        raise ValueError(f"unknown prompt addition: {kind!r}")
    return suffixes[kind]


def _prompt_paths(name: str) -> dict[str, Path]:
    from pris.core.config import PROMPTS_DIR, SHIPPED_PROMPTS_DIR

    return {
        "shipped": SHIPPED_PROMPTS_DIR / f"{name}.md",
        "override": PROMPTS_DIR / f"{name}.md",
        "extra": PROMPTS_DIR / f"{name}{_prompt_addition_suffix('extra')}",
        "command": PROMPTS_DIR / f"{name}{_prompt_addition_suffix('command')}",
    }


def list_prompts() -> list[dict]:
    """Every prompt once, by base name: the shipped *.md stems and the brain's override stems (an extra is not a
    prompt of its own), sorted. Each item: {'name', 'has_shipped', 'has_override', 'has_extra', 'has_command',
    'placeholders'}."""
    from pris.core.config import PROMPTS_DIR, SHIPPED_PROMPTS_DIR

    names: set[str] = set()
    for p in SHIPPED_PROMPTS_DIR.iterdir():
        if p.is_file() and p.suffix == ".md":
            names.add(p.stem)
    # brain/prompts/ is an optional override directory.
    if PROMPTS_DIR.is_dir():
        for p in PROMPTS_DIR.iterdir():
            if p.is_file() and p.suffix == ".md" and _PROMPT_NAME_RE.fullmatch(p.stem) is not None:
                names.add(p.stem)
    out: list[dict] = []
    for name in sorted(names):
        paths = _prompt_paths(name)
        ref_path = paths["shipped"] if paths["shipped"].is_file() else paths["override"]
        out.append({
            "name": name,
            "has_shipped": paths["shipped"].is_file(),
            "has_override": paths["override"].is_file(),
            "has_extra": paths["extra"].is_file(),
            "has_command": paths["command"].is_file(),
            "placeholders": _placeholders(ref_path.read_text(encoding="utf-8")),
        })
    return out


def get_prompt(name: str) -> dict:
    """Validates name matches ^[A-Za-z0-9_-]+$ (ValueError). Raises KeyError if neither shipped
    nor override exists. Returns:
    {'name': str, 'shipped': str | None, 'override': str | None, 'extra': str | None, 'command': str | None,
     'has_override': bool, 'placeholders': list[str]}."""
    _validate_prompt_name(name)
    texts = {k: p.read_text(encoding="utf-8") if p.is_file() else None for k, p in _prompt_paths(name).items()}
    if texts["shipped"] is None and texts["override"] is None:
        raise KeyError(name)
    ref_text = texts["shipped"] if texts["shipped"] is not None else texts["override"]
    return {
        "name": name,
        "shipped": texts["shipped"],
        "override": texts["override"],
        "extra": texts["extra"],
        "command": texts["command"],
        "has_override": texts["override"] is not None,
        "placeholders": _placeholders(ref_text),
    }


def save_prompt_override(name: str, content: str) -> BrainCommit | None:
    """Validates name exists (shipped or override; KeyError if not). Writes PROMPTS_DIR / f'{name}.md'
    and commits 'admin: update prompt <name>'."""
    from pris.core.config import BRAIN_DIR, PROMPTS_DIR

    _validate_prompt_name(name)
    paths = _prompt_paths(name)
    rel_path = paths["override"].relative_to(BRAIN_DIR).as_posix()
    with lock:
        if not paths["shipped"].is_file() and not paths["override"].is_file():
            raise KeyError(name)
        PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
        paths["override"].write_text(content.replace("\r\n", "\n"), encoding="utf-8")
        return commit_admin(BRAIN_DIR, f"update prompt {name}", paths=(rel_path,))


def reset_prompt_override(name: str) -> BrainCommit | None:
    """Validates name has a shipped default (ValueError if override-only) and an override file
    (FileNotFoundError if already default). Unlinks override and commits 'admin: reset prompt <name>'."""
    from pris.core.config import BRAIN_DIR

    _validate_prompt_name(name)
    paths = _prompt_paths(name)
    rel_path = paths["override"].relative_to(BRAIN_DIR).as_posix()
    with lock:
        if not paths["shipped"].is_file():
            if not paths["override"].is_file():
                raise KeyError(name)
            raise ValueError(f"prompt {name!r} has no shipped default")
        if not paths["override"].is_file():
            raise FileNotFoundError(f"prompt {name!r} has no override")
        paths["override"].unlink()
        return commit_admin(BRAIN_DIR, f"reset prompt {name}", paths=(rel_path,))


def save_prompt_addition(name: str, kind: str, content: str) -> BrainCommit | None:
    """Writes the prompt's `kind` addition ("extra" text or "command" script) and commits 'admin: update prompt
    <name> <kind>'. KeyError when the prompt has no base (an addition needs one), ValueError on a bad name or kind."""
    from pris.core.config import BRAIN_DIR, PROMPTS_DIR

    _validate_prompt_name(name)
    _prompt_addition_suffix(kind)
    paths = _prompt_paths(name)
    target = paths[kind]
    rel_path = target.relative_to(BRAIN_DIR).as_posix()
    with lock:
        if not paths["shipped"].is_file() and not paths["override"].is_file():
            raise KeyError(name)
        PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
        target.write_text(content.replace("\r\n", "\n"), encoding="utf-8")
        return commit_admin(BRAIN_DIR, f"update prompt {name} {kind}", paths=(rel_path,))


def delete_prompt_addition(name: str, kind: str) -> BrainCommit | None:
    """Removes the prompt's `kind` addition and commits 'admin: remove prompt <name> <kind>'. FileNotFoundError
    when it has none, ValueError on a bad name or kind."""
    from pris.core.config import BRAIN_DIR

    _validate_prompt_name(name)
    _prompt_addition_suffix(kind)
    target = _prompt_paths(name)[kind]
    rel_path = target.relative_to(BRAIN_DIR).as_posix()
    with lock:
        if not target.is_file():
            raise FileNotFoundError(f"prompt {name!r} has no {kind}")
        target.unlink()
        return commit_admin(BRAIN_DIR, f"remove prompt {name} {kind}", paths=(rel_path,))


def prompt_command_output(name: str) -> str:
    """Runs the prompt's command addition now and returns what it adds. FileNotFoundError when it has none,
    RuntimeError when it fails."""
    from pris.core.config import run_prompt_command

    _validate_prompt_name(name)
    target = _prompt_paths(name)["command"]
    if not target.is_file():
        raise FileNotFoundError(f"prompt {name!r} has no command")
    return run_prompt_command(target)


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


def _skill_file_in(skill_dir: Path, name: str) -> tuple[Path, bool] | None:
    if not skill_dir.is_dir():
        return None
    enabled_path = skill_dir / "SKILL.md"
    disabled_path = skill_dir / "SKILL.md.disabled"
    has_en = enabled_path.is_file()
    has_dis = disabled_path.is_file()
    if has_en and has_dis:
        raise RuntimeError(f"skill {name!r} has both SKILL.md and SKILL.md.disabled")
    if not has_en and not has_dis:
        return None
    return (enabled_path if has_en else disabled_path), has_en


def skill_dirs() -> Iterator[tuple[str, Path, bool]]:
    """Yields (skill name, skill dir, shipped) for every skill in effect: each brain skill
    (brain/skills/<category>/<name>/ for each of SKILL_CATEGORY_DIRS), then each shipped skill (src/skills/<name>/)
    that no brain skill overrides. A brain skill named like a shipped one is that skill's override, as a prompt in
    brain/prompts/ overrides the shipped one. Nothing else under brain/skills/ is a skill."""
    from pris.core.config import SHIPPED_SKILLS_DIR, SKILLS_DIR

    brain_names: set[str] = set()
    for category in SKILL_CATEGORY_DIRS:
        category_dir = SKILLS_DIR / category
        # Git keeps no empty directory: a brain with no skill of a category has no such directory after a checkout.
        if not category_dir.is_dir():
            continue
        for entry in sorted(category_dir.iterdir(), key=lambda p: p.name):
            if _skill_file_in(entry, entry.name) is not None:
                brain_names.add(entry.name)
                yield entry.name, entry, False
    for entry in sorted(SHIPPED_SKILLS_DIR.iterdir(), key=lambda p: p.name):
        if entry.name not in brain_names and _skill_file_in(entry, entry.name) is not None:
            yield entry.name, entry, True


def _resolve_skill_file(name: str) -> tuple[Path, Path, bool, bool]:
    if not isinstance(name, str) or _SKILL_NAME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid skill name: {name!r}")
    matches: list[tuple[Path, Path, bool, bool]] = []
    for skill_name, skill_dir, is_shipped in skill_dirs():
        if skill_name != name:
            continue
        found = _skill_file_in(skill_dir, name)
        matches.append((skill_dir, found[0], found[1], is_shipped))
    if len(matches) > 1:
        raise RuntimeError(f"skill {name!r} is defined more than once")
    if not matches:
        raise KeyError(name)
    return matches[0]


def list_skills(usage: dict[str, dict] | None = None) -> list[dict]:
    """Lists the skills in effect sorted by name. Each item:
    {'name': str, 'description': str | None, 'model': str | None, 'effort': str | None, 'enabled': bool,
     'shipped': bool (served from src/skills/), 'override': bool (a brain copy of a shipped skill),
     'last_used_at': float | None, 'use_count': int}."""
    shipped_names = shipped_skill_names()
    seen: set[str] = set()
    out: list[dict] = []
    for name, entry, is_shipped in skill_dirs():
        if name in seen:
            raise RuntimeError(f"skill {name!r} is defined more than once")
        seen.add(name)
        file_path, enabled = _skill_file_in(entry, name)
        meta = _parse_skill_frontmatter(file_path.read_text(encoding="utf-8"))
        # Skills that have never been invoked have no row in the audit usage map.
        used = usage[name] if usage is not None and name in usage else None
        out.append({
            "name": name,
            "description": meta["description"],
            "model": meta["model"],
            "effort": meta["effort"],
            "enabled": enabled,
            "shipped": is_shipped,
            "override": not is_shipped and name in shipped_names,
            "last_used_at": None if used is None else used["last_used_at"],
            "use_count": 0 if used is None else used["use_count"],
        })
    return sorted(out, key=lambda item: item["name"])


def get_skill(name: str, usage: dict[str, dict] | None = None) -> dict:
    """Validates name matches ^[A-Za-z0-9][A-Za-z0-9._-]*$ (ValueError) and exists (KeyError).
    Returns same dict as list_skills plus 'content': str and 'shipped_content': the shipped SKILL.md of a shipped
    or overridden skill, None for a brain-only skill."""
    from pris.core.config import SHIPPED_SKILLS_DIR

    _, file_path, enabled, shipped = _resolve_skill_file(name)
    has_shipped = name in shipped_skill_names()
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
        "override": not shipped and has_shipped,
        "last_used_at": None if used is None else used["last_used_at"],
        "use_count": 0 if used is None else used["use_count"],
        "content": content,
        "shipped_content": (SHIPPED_SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8") if has_shipped else None,
    }


def save_skill(name: str, content: str) -> BrainCommit | None:
    """Writes content to SKILL.md (if enabled) or SKILL.md.disabled (if disabled) and commits
    'admin: update skill <name>'. A shipped skill without an override first gets one: its whole directory is
    copied to brain/skills/actions/<name>/, which then replaces it, and the commit is 'admin: override skill <name>'.
    Callers resync the workspace links (skills.sync_workspace_skills)."""
    from pris.core.config import BRAIN_DIR, SKILLS_DIR

    with lock:
        skill_dir, file_path, _, shipped = _resolve_skill_file(name)
        if not shipped:
            rel_path = file_path.relative_to(BRAIN_DIR).as_posix()
            file_path.write_text(content.replace("\r\n", "\n"), encoding="utf-8")
            return commit_admin(BRAIN_DIR, f"update skill {name}", paths=(rel_path,))
        # Shipped skills are procedures Pris carries out, so their overrides are action skills.
        override_dir = SKILLS_DIR / "actions" / name
        shutil.copytree(skill_dir, override_dir, ignore=shutil.ignore_patterns("__pycache__"))
        (override_dir / "SKILL.md").write_text(content.replace("\r\n", "\n"), encoding="utf-8")
        return commit_admin(BRAIN_DIR, f"override skill {name}", paths=(override_dir.relative_to(BRAIN_DIR).as_posix(),))


def reset_skill_override(name: str) -> BrainCommit | None:
    """Validates name is a shipped skill (ValueError if not) that has a brain override (FileNotFoundError if not).
    Deletes the override directory, so the shipped skill applies again, and commits 'admin: reset skill <name>'.
    Callers resync the workspace links (skills.sync_workspace_skills)."""
    from pris.core.config import BRAIN_DIR

    with lock:
        skill_dir, _, _, shipped = _resolve_skill_file(name)
        if name not in shipped_skill_names():
            raise ValueError(f"skill {name!r} is not a shipped skill")
        if shipped:
            raise FileNotFoundError(f"skill {name!r} has no override")
        rel_dir = skill_dir.relative_to(BRAIN_DIR).as_posix()
        shutil.rmtree(skill_dir)
        return commit_admin(BRAIN_DIR, f"reset skill {name}", paths=(rel_dir,))


def set_skill_enabled(name: str, enabled: bool) -> BrainCommit | None:
    """Refuses a shipped skill without an override (ValueError): saving it creates the override, which can then be
    disabled. Renames SKILL.md <-> SKILL.md.disabled when changing state (returns None if already in requested state).
    Commits 'admin: enable skill <name>' or 'admin: disable skill <name>'."""
    from pris.core.config import BRAIN_DIR

    with lock:
        skill_dir, file_path, cur_enabled, shipped = _resolve_skill_file(name)
        if shipped:
            raise ValueError("a shipped skill is disabled through its override: save it first")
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


def is_reflect_allowed(rel_path: str) -> bool:
    """True iff rel_path (POSIX relative path inside brain_dir) is allowed for nightly reflection. Under skills/
    only files inside skills/<category>/<name>/ (category in SKILL_CATEGORY_DIRS, name not a shipped skill's) are
    allowed."""
    if rel_path in REFLECT_ALLOWED_FILES:
        return True
    if not rel_path.startswith(REFLECT_ALLOWED_PREFIXES):
        return False
    if rel_path.startswith("skills/"):
        parts = rel_path.split("/")
        return len(parts) >= 4 and parts[1] in SKILL_CATEGORY_DIRS and parts[2] not in shipped_skill_names()
    return True


def restore(brain_dir: Path, tree: str, paths: Sequence[str]) -> None:
    """Puts each of paths (files, brain-relative) back to what it is in tree (a snapshot tree or "HEAD"): its
    content there, or gone when the tree has no such file. Nothing else in the working tree changes."""
    if not paths:
        return
    with lock, tempfile.TemporaryDirectory() as tmp:
        in_tree = {p for p in git(brain_dir, "ls-tree", "-r", "--name-only", "-z", tree, "--", *paths).split("\x00") if p}
        brain_resolved = brain_dir.resolve()
        protected = {brain_resolved, *(brain_resolved / d for d in _STANDARD_BRAIN_DIRS)}

        # Files the tree does not have go first, so nothing of them blocks a file that is written back below.
        for rel_path in paths:
            if rel_path in in_tree:
                continue
            target = brain_resolved / rel_path
            target.unlink()
            parent = target.parent
            while parent.resolve() not in protected and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent

        wanted = [p for p in paths if p in in_tree]
        if not wanted:
            return
        for rel_path in wanted:
            target = brain_resolved / rel_path
            # A directory now sits where the tree has a file.
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
        index = Path(tmp) / "index"
        git(brain_dir, "read-tree", tree, index=index)
        git(brain_dir, "checkout-index", "-f", "--", *wanted, index=index)
