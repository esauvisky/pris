"""Prompt doctor runs, per-finding triage state, persistent suppressions, and batch application.

Runs live under $PRIS_ROOT/data/prompt-doctor/runs/<run_id>.json and suppressions under
$PRIS_ROOT/data/prompt-doctor/suppressions.json. Every triage edit (status, custom instruction,
suppression) is persisted atomically so an admin can review a large report across multiple sessions
and apply fixes in batches."""

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from pris.core import brain, db, users
from pris.core.config import (
    BRAIN_DIR,
    CONVERSATIONS_DIR,
    DATA_DIR,
    SHIPPED_PROMPTS_DIR,
    load_config,
    load_prompt,
)

SRC_DIR = SHIPPED_PROMPTS_DIR.parent
DOCTOR_DIR = DATA_DIR / "prompt-doctor"
RUNS_DIR = DOCTOR_DIR / "runs"
SUPPRESSIONS_PATH = DOCTOR_DIR / "suppressions.json"

SEVERITIES: tuple[str, ...] = ("error", "warn", "info", "ship")
SEVERITY_ORDER: dict[str, int] = {name: idx for idx, name in enumerate(SEVERITIES)}
STATUSES: tuple[str, ...] = ("open", "queued", "applying", "applied", "ignored", "failed")
EDITABLE_STATUSES: frozenset[str] = frozenset({"open", "queued", "applied", "ignored", "failed"})
RESULT_STATUSES: frozenset[str] = frozenset({"applied", "failed", "open"})
BATCH_STATUSES: frozenset[str] = frozenset({"running", "done", "failed", "interrupted"})

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_REPORT_HEADER_RE = re.compile(r"^#\s+Prompt doctor report,\s*(\d{4}-\d{2}-\d{2})\b")
_FINDING_LINE_RE = re.compile(
    r"^(?P<num>\d+)\.\s+`(?P<loc>[^`]+)`\s+"
    r"(?:\[check\s+(?P<check>\d+)\]\s+)?"
    r"(?:\[(?P<unv>unverified)\]\s+)?"
    r"\*\*(?P<title>.+?)\*\*(?:\s*\(unverified\))?\.?\s*"
    r"(?P<rest>.*)$"
)
_BUDGET_ROW_RE = re.compile(r"^\|\s*(?P<file>[^|]+?)\s*\|\s*(?P<tokens>\d+)\s*\|\s*(?P<change>[^|]+?)\s*\|$")


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _validate_run_id(run_id: str) -> Path:
    if not isinstance(run_id, str) or _RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError(f"invalid run id: {run_id!r}")
    return RUNS_DIR / f"{run_id}.json"


def finding_fingerprint(file: str, check: int, title: str) -> str:
    """Stable identifier across runs for suppressions."""
    norm = f"{file.strip()}\0{int(check)}\0{' '.join(title.lower().split())}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def load_suppressions() -> list[dict]:
    if not SUPPRESSIONS_PATH.is_file():
        return []
    raw = json.loads(SUPPRESSIONS_PATH.read_text(encoding="utf-8"))
    items = raw["suppressions"]
    if not isinstance(items, list):
        raise ValueError("suppressions.json: suppressions must be a list")
    return items


def _save_suppressions(items: list[dict]) -> None:
    _write_json_atomic(SUPPRESSIONS_PATH, {"suppressions": items})


def add_suppression(
    fingerprint: str,
    *,
    file: str,
    check: int,
    title: str,
    reason: str = "",
) -> dict:
    if _FINGERPRINT_RE.fullmatch(fingerprint) is None:
        raise ValueError(f"invalid fingerprint: {fingerprint!r}")
    items = load_suppressions()
    entry = {
        "fingerprint": fingerprint,
        "file": file,
        "check": int(check),
        "title": title,
        "reason": reason.strip(),
        "created_at": time.time(),
    }
    updated = [item for item in items if item["fingerprint"] != fingerprint]
    updated.insert(0, entry)
    _save_suppressions(updated)
    return entry


def remove_suppression(fingerprint: str) -> bool:
    if _FINGERPRINT_RE.fullmatch(fingerprint) is None:
        raise ValueError(f"invalid fingerprint: {fingerprint!r}")
    items = load_suppressions()
    kept = [item for item in items if item["fingerprint"] != fingerprint]
    if len(kept) == len(items):
        return False
    _save_suppressions(kept)
    if RUNS_DIR.is_dir():
        for path in RUNS_DIR.glob("*.json"):
            if path.name.startswith("."):
                continue
            run = json.loads(path.read_text(encoding="utf-8"))
            changed = False
            for finding in run["findings"]:
                if finding["fingerprint"] == fingerprint and finding["suppress"]:
                    finding["suppress"] = False
                    changed = True
            if changed:
                _write_json_atomic(path, run)
    return True


def count_findings(findings: Sequence[dict]) -> dict:
    by_severity = {sev: 0 for sev in SEVERITIES}
    by_status = {st: 0 for st in STATUSES}
    for item in findings:
        by_severity[item["severity"]] += 1
        by_status[item["status"]] += 1
    return {
        "total": len(findings),
        "by_severity": by_severity,
        "by_status": by_status,
    }


def _normalize_severity(raw_severity: str, check: int) -> str:
    if check == 24:
        return "ship"
    sev = raw_severity.strip().lower()
    if sev not in SEVERITIES:
        raise ValueError(f"invalid severity: {raw_severity!r}")
    return sev


def save_run(
    findings: Sequence[dict],
    *,
    run_id: str | None = None,
    date: str | None = None,
    source: str = "manual",
    conversation_id: str | None = None,
    failed_reviewers: Sequence[str] = (),
    budget: Sequence[dict] = (),
    preserve_order: bool = False,
) -> dict:
    """Persists a prompt-doctor run, applying active suppressions to matching findings."""
    now = time.time()
    run_date = date if date is not None else datetime.now(load_config().timezone).date().isoformat()
    if _DATE_RE.fullmatch(run_date) is None:
        raise ValueError(f"invalid run date: {run_date!r}")
    if run_id is None:
        suffix = conversation_id[:8] if conversation_id else uuid.uuid4().hex[:8]
        run_id = f"{run_date}-{suffix}"
    path = _validate_run_id(run_id)

    suppressed_by_fp = {s["fingerprint"]: s for s in load_suppressions()}
    normalized: list[dict] = []
    for raw in findings:
        check = int(raw["check"])
        severity = _normalize_severity(str(raw["severity"]), check)
        file = str(raw["file"]).strip()
        line_val = raw["line"] if "line" in raw else None
        line = None if line_val is None else int(line_val)
        title = str(raw["title"]).strip()
        detail = str(raw["detail"]).strip() if "detail" in raw and raw["detail"] is not None else ""
        evidence = str(raw["evidence"]).strip() if "evidence" in raw and raw["evidence"] is not None else ""
        suggestion = str(raw["suggestion"]).strip() if "suggestion" in raw and raw["suggestion"] is not None else ""
        unverified = bool(raw["unverified"]) if "unverified" in raw else False
        verdict = str(raw["verdict"]).strip() if "verdict" in raw and raw["verdict"] is not None else ""
        fp = finding_fingerprint(file, check, title)
        sup = suppressed_by_fp.get(fp)
        normalized.append({
            "fingerprint": fp,
            "check": check,
            "severity": severity,
            "file": file,
            "line": line,
            "title": title,
            "detail": detail,
            "evidence": evidence,
            "suggestion": suggestion,
            "unverified": unverified,
            "verdict": verdict,
            "status": "ignored" if sup is not None else "open",
            "note": sup["reason"] if sup is not None else "",
            "suppress": sup is not None,
            "batch_id": None,
            "conversation_id": None,
            "result_note": "",
            "updated_at": now,
        })

    if not preserve_order:
        normalized.sort(
            key=lambda item: (
                SEVERITY_ORDER[item["severity"]],
                item["file"],
                item["line"] if item["line"] is not None else 0,
                item["check"],
                item["title"].lower(),
            )
        )

    numbered: list[dict] = []
    for idx, item in enumerate(normalized, start=1):
        numbered.append({"id": str(idx), "number": idx, **item})

    run = {
        "id": run_id,
        "date": run_date,
        "created_at": now,
        "source": source,
        "conversation_id": conversation_id,
        "failed_reviewers": list(failed_reviewers),
        "budget": list(budget),
        "findings": numbered,
        "batches": [],
    }
    _write_json_atomic(path, run)
    return run


def load_run(run_id: str) -> dict:
    path = _validate_run_id(run_id)
    if not path.is_file():
        raise KeyError(f"unknown doctor run: {run_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_existing_run(run: dict) -> None:
    path = _validate_run_id(run["id"])
    _write_json_atomic(path, run)


def delete_run(run_id: str) -> bool:
    path = _validate_run_id(run_id)
    if not path.is_file():
        return False
    path.unlink()
    return True


def _run_summary(run: dict) -> dict:
    return {
        "id": run["id"],
        "date": run["date"],
        "created_at": run["created_at"],
        "source": run["source"],
        "conversation_id": run["conversation_id"],
        "failed_reviewers": run["failed_reviewers"],
        "counts": count_findings(run["findings"]),
        "batches": run["batches"],
    }


def list_runs() -> list[dict]:
    if not RUNS_DIR.is_dir():
        return []
    runs: list[dict] = []
    for path in RUNS_DIR.glob("*.json"):
        if path.name.startswith("."):
            continue
        run = json.loads(path.read_text(encoding="utf-8"))
        runs.append(_run_summary(run))
    runs.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
    return runs


def latest_counts() -> dict | None:
    runs = list_runs()
    if not runs:
        return None
    latest = runs[0]
    return {"run_id": latest["id"], "counts": latest["counts"]}


def update_finding(
    run_id: str,
    finding_id: str,
    *,
    status: str | None = None,
    note: str | None = None,
    suppress: bool | None = None,
) -> dict:
    """Updates one finding's triage state and persists immediately.
    KeyError on unknown run or finding; ValueError on bad status or while applying."""
    run = load_run(run_id)
    target = next((f for f in run["findings"] if f["id"] == finding_id), None)
    if target is None:
        raise KeyError(f"unknown finding: {finding_id}")
    if target["status"] == "applying":
        raise ValueError("finding is currently being applied")
    if status is not None:
        if status not in EDITABLE_STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        target["status"] = status
    if note is not None:
        target["note"] = note.strip()
    if suppress is not None:
        if suppress and target["status"] != "ignored":
            raise ValueError("only ignored findings can be suppressed")
        target["suppress"] = suppress
        if suppress:
            add_suppression(
                target["fingerprint"],
                file=target["file"],
                check=target["check"],
                title=target["title"],
                reason=target["note"],
            )
        else:
            remove_suppression(target["fingerprint"])
    elif status is not None and status != "ignored" and target["suppress"]:
        # Reopening or queuing an ignored+suppressed finding lifts its suppression too.
        target["suppress"] = False
        remove_suppression(target["fingerprint"])
    elif target["suppress"] and note is not None:
        # Keep suppression reason in sync when the admin edits the note on a suppressed finding.
        add_suppression(
            target["fingerprint"],
            file=target["file"],
            check=target["check"],
            title=target["title"],
            reason=target["note"],
        )

    target["updated_at"] = time.time()
    save_existing_run(run)
    return {
        "finding": target,
        "counts": count_findings(run["findings"]),
        "suppressions_count": len(load_suppressions()),
    }


def bulk_update_findings(
    run_id: str,
    finding_ids: Sequence[str],
    *,
    status: str,
    suppress: bool | None = None,
) -> dict:
    if status not in EDITABLE_STATUSES:
        raise ValueError(f"invalid status: {status!r}")
    if suppress and status != "ignored":
        raise ValueError("only ignored findings can be suppressed")
    if not finding_ids:
        raise ValueError("finding_ids must not be empty")
    run = load_run(run_id)
    by_id = {f["id"]: f for f in run["findings"]}
    missing = [fid for fid in finding_ids if fid not in by_id]
    if missing:
        raise KeyError(f"unknown findings: {', '.join(missing)}")
    now = time.time()
    updated: list[str] = []
    for fid in finding_ids:
        item = by_id[fid]
        if item["status"] == "applying":
            raise ValueError(f"finding #{item['number']} is currently being applied")
    for fid in finding_ids:
        item = by_id[fid]
        item["status"] = status
        if suppress is not None:
            item["suppress"] = suppress
            if suppress:
                add_suppression(
                    item["fingerprint"],
                    file=item["file"],
                    check=item["check"],
                    title=item["title"],
                    reason=item["note"],
                )
            else:
                remove_suppression(item["fingerprint"])
        elif status != "ignored" and item["suppress"]:
            item["suppress"] = False
            remove_suppression(item["fingerprint"])
        item["updated_at"] = now
        updated.append(fid)
    save_existing_run(run)
    return {
        "updated": updated,
        "findings": [by_id[fid] for fid in updated],
        "counts": count_findings(run["findings"]),
        "suppressions_count": len(load_suppressions()),
    }


def start_batch(run_id: str, finding_ids: Sequence[str] | None, conversation_id: str) -> tuple[dict, list[dict]]:
    """Marks queued (or explicitly named) findings as applying and records a new batch.
    Raises RuntimeError if another batch is already running on this run."""
    run = load_run(run_id)
    if any(b["status"] == "running" for b in run["batches"]):
        raise RuntimeError("an apply batch is already running for this run")
    by_id = {f["id"]: f for f in run["findings"]}
    if finding_ids is None:
        selected = [f for f in run["findings"] if f["status"] == "queued"]
    else:
        missing = [fid for fid in finding_ids if fid not in by_id]
        if missing:
            raise KeyError(f"unknown findings: {', '.join(missing)}")
        selected = [by_id[fid] for fid in finding_ids]
    if not selected:
        raise ValueError("no findings queued to apply")
    for item in selected:
        if item["status"] == "applying":
            raise ValueError(f"finding #{item['number']} is already being applied")

    now = time.time()
    batch_id = uuid.uuid4().hex[:8]
    batch = {
        "id": batch_id,
        "conversation_id": conversation_id,
        "finding_ids": [f["id"] for f in selected],
        "status": "running",
        "created_at": now,
        "finished_at": None,
        "error": None,
    }
    for item in selected:
        item["status"] = "applying"
        item["batch_id"] = batch_id
        item["conversation_id"] = conversation_id
        item["result_note"] = ""
        item["updated_at"] = now
    run["batches"].insert(0, batch)
    save_existing_run(run)
    return batch, selected


def _read_batch_results(result_path: Path) -> dict[str, dict] | None:
    if not result_path.is_file():
        return None
    raw = json.loads(result_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("results"), dict):
        return None
    return raw["results"]


def finish_batch(
    run_id: str,
    batch_id: str,
    *,
    status: str,
    error: str | None = None,
    results: dict[str, dict] | None = None,
) -> dict:
    if status not in BATCH_STATUSES or status == "running":
        raise ValueError(f"invalid final batch status: {status!r}")
    run = load_run(run_id)
    batch = next((b for b in run["batches"] if b["id"] == batch_id), None)
    if batch is None:
        raise KeyError(f"unknown batch: {batch_id}")
    now = time.time()
    batch["status"] = status
    batch["finished_at"] = now
    batch["error"] = error
    by_id = {f["id"]: f for f in run["findings"]}
    for fid in batch["finding_ids"]:
        item = by_id[fid]
        if item["status"] != "applying":
            continue
        entry = None if results is None else results.get(fid)
        if isinstance(entry, dict) and entry.get("status") in RESULT_STATUSES:
            item["status"] = entry["status"]
            note_val = entry.get("note")
            item["result_note"] = str(note_val).strip() if note_val is not None else ""
        elif status == "done":
            item["status"] = "applied"
        else:
            item["status"] = "failed"
            item["result_note"] = error if error is not None else status
        item["updated_at"] = now
    save_existing_run(run)
    return run


def reconcile_run(run_id: str, *, is_running_fn: Callable[[str], bool]) -> dict:
    """Settles any batch marked running whose turn is no longer active (e.g. after a restart)."""
    run = load_run(run_id)
    stale = [b for b in run["batches"] if b["status"] == "running" and not is_running_fn(b["conversation_id"])]
    for batch in stale:
        cid = batch["conversation_id"]
        result_path = CONVERSATIONS_DIR / cid / "work" / "doctor-batch-result.json"
        results = None
        try:
            results = _read_batch_results(result_path)
        except json.JSONDecodeError:
            results = None
        events = db.conversation_events(cid)
        result_events = [ev for ev in events if ev["type"] == "result"]
        if result_events:
            last = result_events[-1]
            if last["is_error"]:
                errs = last["errors"]
                err_msg = "; ".join(errs) if errs else "turn failed"
                run = finish_batch(run_id, batch["id"], status="failed", error=err_msg, results=results)
            elif "interrupted" in last and last["interrupted"]:
                run = finish_batch(run_id, batch["id"], status="interrupted", error="turn interrupted", results=results)
            else:
                run = finish_batch(run_id, batch["id"], status="done", error=None, results=results)
        elif results is not None:
            run = finish_batch(run_id, batch["id"], status="done", error=None, results=results)
        else:
            run = finish_batch(run_id, batch["id"], status="interrupted", error="turn stopped before finishing")
    return run


def format_batch_prompt(
    run: dict,
    batch: dict,
    findings: Sequence[dict],
    batch_json_path: Path,
    result_json_path: Path,
) -> str:
    """Writes the batch payload file and renders prompts/doctor-apply.md."""
    payload = {
        "run_id": run["id"],
        "batch_id": batch["id"],
        "findings": [
            {
                "id": f["id"],
                "number": f["number"],
                "severity": f["severity"],
                "check": f["check"],
                "file": f["file"],
                "line": f["line"],
                "title": f["title"],
                "detail": f["detail"],
                "evidence": f["evidence"],
                "suggestion": f["suggestion"],
                "admin_instruction": f["note"],
            }
            for f in findings
        ],
    }
    _write_json_atomic(batch_json_path, payload)

    summary_lines: list[str] = []
    for f in findings:
        loc = f"{f['file']}:{f['line']}" if f["line"] is not None else f["file"]
        line = f"- #{f['number']} (id={f['id']}, {f['severity']}, check {f['check']}) `{loc}` — {f['title']}"
        if f["note"]:
            line += f"\n  Admin instruction: {f['note']}"
        else:
            line += f"\n  Suggestion: {f['suggestion']}"
        summary_lines.append(line)

    return load_prompt(
        "doctor-apply",
        run_id=run["id"],
        batch_id=batch["id"],
        count=str(len(findings)),
        batch_path=str(batch_json_path),
        result_path=str(result_json_path),
        items_summary="\n".join(summary_lines),
    )


def _editor_hash(rel_file: str) -> tuple[str | None, str | None]:
    """Returns (edit_hash, inbox_path) for a repo-relative finding path."""
    if rel_file.startswith("brain/"):
        sub = rel_file.removeprefix("brain/")
        pending_paths = {item["path"] for item in brain.pending(BRAIN_DIR)}
        inbox_path = sub if sub in pending_paths else None
        if sub in ("IDENTITY.md", "SOUL.md", "MEMORY.md"):
            return f"#persona/{sub}", inbox_path
        if sub.startswith("prompts/"):
            fname = sub.removeprefix("prompts/")
            if "/" not in fname:
                base = fname
                for suffix in (".extra.md", ".extra.sh", ".md"):
                    if base.endswith(suffix):
                        base = base.removesuffix(suffix)
                        break
                return f"#prompts/{base}", inbox_path
        m = re.fullmatch(r"skills/(actions|knowledge)/([^/]+)/.+", sub)
        if m is not None:
            return f"#{m.group(1)}/{m.group(2)}", inbox_path
        if sub.startswith("users/"):
            for user in users.list_users():
                if user.profile_path == sub:
                    return f"#users/{user.id}/profile", inbox_path
        return None, inbox_path

    if rel_file.startswith("src/"):
        sub = rel_file.removeprefix("src/")
        if sub.startswith("prompts/") and sub.endswith(".md") and "/" not in sub.removeprefix("prompts/"):
            base = sub.removeprefix("prompts/").removesuffix(".md")
            return f"#prompts/{base}", None
        m = re.fullmatch(r"skills/([^/]+)/.+", sub)
        if m is not None:
            return f"#actions/{m.group(1)}", None
    return None, None


def read_file_context(rel_file: str, line: int | None = None, *, before: int = 12, after: int = 18) -> dict:
    """Reads lines around `line` of a brain/ or src/ file. Rejects traversal outside those roots."""
    if not isinstance(rel_file, str) or not rel_file.strip():
        raise ValueError("file is required")
    clean = rel_file.strip()
    if clean.startswith("brain/"):
        root = BRAIN_DIR.resolve()
        sub = clean.removeprefix("brain/")
    elif clean.startswith("src/"):
        root = SRC_DIR.resolve()
        sub = clean.removeprefix("src/")
    else:
        raise ValueError(f"path must start with brain/ or src/: {clean!r}")

    if not sub or sub.startswith("/") or ".." in Path(sub).parts:
        raise ValueError(f"invalid relative path: {clean!r}")
    full = (root / sub).resolve()
    if not full.is_relative_to(root):
        raise ValueError(f"path escapes root: {clean!r}")

    edit_hash, inbox_path = _editor_hash(clean)
    if not full.is_file():
        return {
            "file": clean,
            "exists": False,
            "binary": False,
            "start_line": 1,
            "end_line": 0,
            "target_line": line,
            "total_lines": 0,
            "lines": [],
            "edit_hash": edit_hash,
            "inbox_path": inbox_path,
        }

    raw = full.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "file": clean,
            "exists": True,
            "binary": True,
            "start_line": 1,
            "end_line": 0,
            "target_line": line,
            "total_lines": 0,
            "lines": [],
            "edit_hash": edit_hash,
            "inbox_path": inbox_path,
        }

    all_lines = text.splitlines()
    total = len(all_lines)
    if total == 0:
        start, end = 1, 0
    elif line is None or line < 1:
        start, end = 1, min(total, before + after + 1)
    else:
        clamped = min(line, total)
        start = max(1, clamped - before)
        end = min(total, clamped + after)

    return {
        "file": clean,
        "exists": True,
        "binary": False,
        "start_line": start,
        "end_line": end,
        "target_line": line,
        "total_lines": total,
        "lines": all_lines[start - 1 : end] if end >= start else [],
        "edit_hash": edit_hash,
        "inbox_path": inbox_path,
    }


def _split_evidence_suggestion(rest: str) -> tuple[str, str]:
    ev_match = re.search(r"\bEvidence:\s*", rest)
    sug_match = re.search(r"\b(?:Suggestion|Proposal):\s*", rest)
    if ev_match is not None and sug_match is not None and sug_match.start() >= ev_match.end():
        evidence = rest[ev_match.end() : sug_match.start()].strip()
        suggestion = rest[sug_match.end() :].strip()
        return evidence, suggestion
    if sug_match is not None:
        return rest[: sug_match.start()].strip(), rest[sug_match.end() :].strip()
    if ev_match is not None:
        return rest[ev_match.end() :].strip(), ""
    return "", rest.strip()


def _parse_location(loc: str) -> tuple[str, int | None]:
    m = re.fullmatch(r"(.+):(\d+)(?:-\d+)?", loc.strip())
    if m is not None:
        return m.group(1), int(m.group(2))
    return loc.strip(), None


def parse_markdown_report(text: str) -> dict:
    """Parses a prompt-doctor markdown report into {date, findings, budget}."""
    report_date: str | None = None
    section: str | None = None
    findings: list[dict] = []
    budget: list[dict] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        hm = _REPORT_HEADER_RE.match(line)
        if hm is not None:
            report_date = hm.group(1)
            continue
        if line.startswith("## "):
            heading = line[3:].strip().lower()
            if heading.startswith("error"):
                section = "error"
            elif heading.startswith("warn"):
                section = "warn"
            elif heading.startswith("info"):
                section = "info"
            elif heading.startswith("check 24") or "ship" in heading:
                section = "ship"
            elif heading.startswith("token budget"):
                section = "budget"
            else:
                section = None
            continue
        if line.startswith("### "):
            continue

        if section == "budget":
            bm = _BUDGET_ROW_RE.match(line)
            if bm is not None:
                fname = bm.group("file").strip().strip("*")
                tokens = int(bm.group("tokens"))
                raw_change = bm.group("change").strip()
                change: int | None
                try:
                    change = int(raw_change)
                except ValueError:
                    change = None
                budget.append({"file": fname, "tokens": tokens, "change": change})
            continue

        if section in ("error", "warn", "info", "ship"):
            fm = _FINDING_LINE_RE.match(line)
            if fm is None:
                continue
            file, lineno = _parse_location(fm.group("loc"))
            check = 24 if section == "ship" else (int(fm.group("check")) if fm.group("check") else 0)
            evidence, suggestion = _split_evidence_suggestion(fm.group("rest"))
            unverified = fm.group("unv") is not None or "(unverified)" in line
            findings.append({
                "check": check,
                "severity": section,
                "file": file,
                "line": lineno,
                "title": fm.group("title").strip(),
                "detail": "",
                "evidence": evidence,
                "suggestion": suggestion,
                "unverified": unverified,
                "verdict": "",
            })

    if not findings and not budget:
        raise ValueError("no findings or token budget found in markdown report")
    return {"date": report_date, "findings": findings, "budget": budget}


def import_markdown_report(
    path: Path,
    *,
    run_id: str | None = None,
    conversation_id: str | None = None,
    source: str = "import",
) -> dict:
    """Imports a prompt-doctor markdown report file into a persisted doctor run."""
    parsed = parse_markdown_report(path.read_text(encoding="utf-8"))
    return save_run(
        parsed["findings"],
        run_id=run_id,
        date=parsed["date"],
        source=source,
        conversation_id=conversation_id,
        budget=parsed["budget"],
        preserve_order=True,
    )


def render_markdown_report(run: dict) -> str:
    """Renders a run dict into the prompt-doctor markdown report format."""
    counts = count_findings(run["findings"])["by_severity"]
    lines: list[str] = [
        f"# Prompt doctor report, {run['date']}",
        "",
        f"**{counts['error']} error, {counts['warn']} warn, {counts['info']} info"
        + (f", {counts['ship']} ship/split" if counts["ship"] else "")
        + f"** ({len(run['findings'])} findings"
        + (f"; failed reviewers: {', '.join(run['failed_reviewers'])}" if run["failed_reviewers"] else "")
        + ").",
        "",
    ]

    for sev, heading in (("error", "ERROR"), ("warn", "WARN"), ("info", "INFO")):
        group = [f for f in run["findings"] if f["severity"] == sev]
        if not group:
            continue
        lines.append(f"## {heading}")
        lines.append("")
        current_file: str | None = None
        for f in group:
            if f["file"] != current_file:
                current_file = f["file"]
                lines.append(f"### {current_file}")
            loc = f"{f['file']}:{f['line']}" if f["line"] is not None else f["file"]
            unv = " [unverified]" if f["unverified"] else ""
            lines.append(
                f"{f['number']}. `{loc}` [check {f['check']}]{unv} **{f['title']}**. "
                f"Evidence: {f['evidence']}. Suggestion: {f['suggestion']}"
            )
        lines.append("")

    ship_group = [f for f in run["findings"] if f["severity"] == "ship"]
    if ship_group:
        lines.append("## Check 24: Ship / Split candidates")
        for f in ship_group:
            loc = f"{f['file']}:{f['line']}" if f["line"] is not None else f["file"]
            lines.append(
                f"{f['number']}. `{loc}` **{f['title']}**. "
                f"Evidence: {f['evidence']} Proposal: {f['suggestion']}"
            )
        lines.append("")

    if run["budget"]:
        lines.append("## Token budget (always-loaded files)")
        lines.append("")
        lines.append("| File | Tokens | Change |")
        lines.append("|---|---|---|")
        for row in run["budget"]:
            label = f"**{row['file']}**" if row["file"] == "total" else row["file"]
            change = "n/a" if row["change"] is None else f"{row['change']:+d}"
            lines.append(f"| {label} | {row['tokens']} | {change} |")
        lines.append("")

    return "\n".join(lines)