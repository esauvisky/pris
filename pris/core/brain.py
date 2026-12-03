from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import subprocess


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


def _git(brain_dir: Path, *args: str) -> str:
    res = _run_git(brain_dir, *args)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({res.returncode}): {_git_output(res)}")
    return res.stdout


def _head_sha(brain_dir: Path) -> str:
    return _git(brain_dir, "rev-parse", "HEAD").strip()


def _has_staged(brain_dir: Path) -> bool:
    res = _run_git(brain_dir, "diff", "--cached", "--quiet")
    if res.returncode == 0:
        return False
    if res.returncode == 1:
        return True
    raise RuntimeError(f"git diff --cached --quiet failed ({res.returncode}): {_git_output(res)}")


def _read_commit(brain_dir: Path, sha: str) -> BrainCommit:
    files_out = _git(brain_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha)
    files = tuple(line for line in files_out.splitlines() if line)
    diff = _git(brain_dir, "show", "--format=", "--patch", sha)
    return BrainCommit(commit=sha, files=files, diff=diff)


def init_repo(brain_dir: Path) -> str:
    """Writes brain_dir/.gitignore ('__pycache__/\\n'), runs `git init -b main`, sets local
    user.name=pris and user.email=pris@local, stages all files and commits 'initial brain'.
    Returns HEAD commit SHA. Raises FileExistsError if (brain_dir / '.git').exists()."""
    if (brain_dir / ".git").exists():
        raise FileExistsError(f"{brain_dir / '.git'} already exists")
    (brain_dir / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    _git(brain_dir, "init", "-b", "main")
    _git(brain_dir, "config", "user.name", "pris")
    _git(brain_dir, "config", "user.email", "pris@local")
    _git(brain_dir, "add", "-A")
    _git(brain_dir, "commit", "-m", "initial brain")
    return _head_sha(brain_dir)


def commit_external(brain_dir: Path) -> str | None:
    """Runs `git add -A`. If `git diff --cached --quiet` exits 0, returns None.
    If it exits 1, commits with message 'external changes' and returns HEAD SHA."""
    _git(brain_dir, "add", "-A")
    if not _has_staged(brain_dir):
        return None
    _git(brain_dir, "commit", "-m", "external changes")
    return _head_sha(brain_dir)


def commit_turn(brain_dir: Path, channel: str, user: str, title: str) -> BrainCommit | None:
    """Runs `git add -A`. If nothing is staged, returns None.
    Otherwise commits with subject '<channel> <user>: <one-line title>' (whitespace collapsed;
    '<channel> <user>' if title is blank) and returns BrainCommit."""
    _git(brain_dir, "add", "-A")
    if not _has_staged(brain_dir):
        return None
    clean_title = " ".join(title.split())
    message = f"{channel} {user}: {clean_title}" if clean_title else f"{channel} {user}"
    _git(brain_dir, "commit", "-m", message)
    return _read_commit(brain_dir, _head_sha(brain_dir))


def revert_commits(brain_dir: Path, commits: Sequence[str]) -> BrainCommit | None:
    """If commits is empty, returns None. Otherwise calls commit_external(brain_dir) first,
    then runs `git revert --no-commit` on `reversed(commits)` (newest first).
    On failure: if (brain_dir / '.git' / 'REVERT_HEAD').exists(), runs `git revert --abort`;
    raises BrainRevertError with stderr/stdout.
    If `git diff --cached --quiet` exits 0 (no net diff): runs `git revert --quit` when
    REVERT_HEAD exists and returns None.
    Otherwise commits with message 'undo: revert <short1>, <short2>, ...' (7-char SHAs in
    the order given) and returns BrainCommit."""
    if not commits:
        return None
    commit_external(brain_dir)
    res = _run_git(brain_dir, "revert", "--no-commit", *reversed(commits))
    revert_head = brain_dir / ".git" / "REVERT_HEAD"
    sequencer = brain_dir / ".git" / "sequencer"
    if res.returncode != 0:
        if revert_head.exists() or sequencer.exists():
            _git(brain_dir, "revert", "--abort")
        # Older git omits REVERT_HEAD on `revert --no-commit` conflicts; reset and clean guarantee brain_dir is clean.
        _git(brain_dir, "reset", "--hard", "HEAD")
        _git(brain_dir, "clean", "-fd")
        detail = _git_output(res)
        raise BrainRevertError(detail if detail else f"git revert failed ({res.returncode})")
    if not _has_staged(brain_dir):
        if revert_head.exists() or sequencer.exists():
            _git(brain_dir, "revert", "--quit")
        return None
    shorts = ", ".join(sha[:7] for sha in commits)
    _git(brain_dir, "commit", "-m", f"undo: revert {shorts}")
    return _read_commit(brain_dir, _head_sha(brain_dir))
