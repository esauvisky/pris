import json
from pathlib import Path

import pytest

from conftest import append, write
from pris.core import db, doctor, runtime
from pris.core.config import BRAIN_DIR, CONVERSATIONS_DIR


SAMPLE_MD = """# Prompt doctor report, 2026-12-21

**1 error, 1 warn, 1 info** (4 findings).

## ERROR

### brain/MEMORY.md
1. `brain/MEMORY.md:2` [check 16] **Broken host fact**. Evidence: old line here. Suggestion: fix the line.

## WARN

### brain/SOUL.md
2. `brain/SOUL.md:5` [check 11] **Contradiction in tone**. Evidence: conflicting text. Suggestion: keep one rule.

## INFO

### src/prompts/harness.md
3. `src/prompts/harness.md:1` [check 17] [unverified] **Minor wording issue**. Evidence: vague phrase. Suggestion: tighten wording.

## Check 24: Ship / Split candidates
4. `brain/prompts/voice.md:10` **Ship: shared rule into src/prompts/voice.md**. Evidence: brain/prompts/voice.md:10: rule text. Proposal: add to src/prompts/voice.md.

## Token budget (always-loaded files)

| File | Tokens | Change |
|---|---|---|
| brain/SOUL.md | 2000 | +10 |
| **total** | 2000 | +10 |
"""


@pytest.fixture(autouse=True)
def clean_doctor_dir():
    if doctor.RUNS_DIR.is_dir():
        for p in doctor.RUNS_DIR.glob("*.json"):
            p.unlink()
    if doctor.SUPPRESSIONS_PATH.is_file():
        doctor.SUPPRESSIONS_PATH.unlink()
    yield
    if doctor.RUNS_DIR.is_dir():
        for p in doctor.RUNS_DIR.glob("*.json"):
            p.unlink()
    if doctor.SUPPRESSIONS_PATH.is_file():
        doctor.SUPPRESSIONS_PATH.unlink()


def test_parse_and_import_markdown_report(tmp_path):
    report = tmp_path / "prompt-doctor-2026-12-21.md"
    report.write_text(SAMPLE_MD, encoding="utf-8")
    run = doctor.import_markdown_report(report, run_id="2026-12-21-sample", conversation_id="conv-1")
    assert run["id"] == "2026-12-21-sample"
    assert run["date"] == "2026-12-21"
    assert len(run["findings"]) == 4
    assert [f["severity"] for f in run["findings"]] == ["error", "warn", "info", "ship"]
    assert run["findings"][0]["file"] == "brain/MEMORY.md" and run["findings"][0]["line"] == 2
    assert run["findings"][2]["unverified"] is True
    assert run["findings"][3]["check"] == 24 and "add to src/prompts/voice.md" in run["findings"][3]["suggestion"]
    assert len(run["budget"]) == 2 and run["budget"][1] == {"file": "total", "tokens": 2000, "change": 10}

    # Round-trip markdown rendering produces parseable markdown with the same finding count.
    rendered = doctor.render_markdown_report(run)
    reparsed = doctor.parse_markdown_report(rendered)
    assert len(reparsed["findings"]) == 4


def test_triage_suppressions_and_future_run_auto_ignore():
    run1 = doctor.save_run(
        [
            {
                "check": 16,
                "severity": "error",
                "file": "brain/MEMORY.md",
                "line": 1,
                "title": "Stale fact",
                "evidence": "old",
                "suggestion": "update",
            },
            {
                "check": 9,
                "severity": "info",
                "file": "brain/MEMORY.md",
                "line": 2,
                "title": "Portuguese bullet",
                "evidence": "casa",
                "suggestion": "translate",
            },
        ],
        run_id="run-1",
        date="2026-12-21",
    )
    # Queue #1 with custom instruction; ignore & suppress #2 with reason.
    r1 = doctor.update_finding(run1["id"], "1", status="queued", note="Keep the header, fix only line 1")
    assert r1["finding"]["status"] == "queued"
    assert r1["finding"]["note"] == "Keep the header, fix only line 1"

    r2 = doctor.update_finding(run1["id"], "2", status="ignored", suppress=True, note="Intentional pt-BR")
    assert r2["finding"]["status"] == "ignored" and r2["finding"]["suppress"] is True
    assert r2["suppressions_count"] == 1

    # A later run with the same second finding automatically marks it ignored & suppressed.
    run2 = doctor.save_run(
        [
            {
                "check": 9,
                "severity": "info",
                "file": "brain/MEMORY.md",
                "line": 5,
                "title": "Portuguese bullet",
                "evidence": "casa",
                "suggestion": "translate",
            },
        ],
        run_id="run-2",
        date="2026-12-28",
    )
    assert run2["findings"][0]["status"] == "ignored"
    assert run2["findings"][0]["suppress"] is True
    assert run2["findings"][0]["note"] == "Intentional pt-BR"

    # Removing the suppression clears suppress flag across runs.
    fp = run2["findings"][0]["fingerprint"]
    assert doctor.remove_suppression(fp) is True
    assert doctor.load_run("run-2")["findings"][0]["suppress"] is False
    assert doctor.load_suppressions() == []


def test_file_context_and_path_traversal_rejection(admin):
    append("MEMORY.md", "\nline-a\nline-b\nline-c\n")
    ctx = doctor.read_file_context("brain/MEMORY.md", 2)
    assert ctx["exists"] is True and not ctx["binary"]
    assert ctx["edit_hash"] == "#persona/MEMORY.md"
    assert ctx["inbox_path"] == "MEMORY.md"
    assert any("line-a" in line for line in ctx["lines"])

    prof_ctx = doctor.read_file_context(f"brain/{admin.profile_path}", 1)
    assert prof_ctx["edit_hash"] == f"#users/{admin.id}/profile"

    src_ctx = doctor.read_file_context("src/prompts/harness.md", 1)
    assert src_ctx["exists"] is True and src_ctx["edit_hash"] == "#prompts/harness"

    for bad in ("../config.json", "brain/../config.json", "src/../../etc/passwd", "/etc/passwd", "other/file.md"):
        with pytest.raises(ValueError):
            doctor.read_file_context(bad, 1)


def test_batch_lifecycle_and_reconcile_after_restart():
    run = doctor.save_run(
        [
            {"check": 16, "severity": "error", "file": "brain/MEMORY.md", "line": 1, "title": "Fix A", "evidence": "a", "suggestion": "fix a"},
            {"check": 11, "severity": "warn", "file": "brain/SOUL.md", "line": 2, "title": "Fix B", "evidence": "b", "suggestion": "fix b"},
            {"check": 14, "severity": "info", "file": "brain/IDENTITY.md", "line": 1, "title": "Keep C", "evidence": "c", "suggestion": "fix c"},
        ],
        run_id="run-batch",
        date="2026-12-21",
    )
    doctor.update_finding(run["id"], "1", status="queued", note="Do A carefully")
    doctor.update_finding(run["id"], "2", status="queued")

    cid = "conv-doctor-batch-1"
    db.create_conversation(cid, source="web", user_id="u1", title="Doctor apply", model="m")
    batch, selected = doctor.start_batch(run["id"], None, cid)
    assert [f["id"] for f in selected] == ["1", "2"]
    # Finding #3 stays open so the admin can continue later.
    mid = doctor.load_run(run["id"])
    assert [f["status"] for f in mid["findings"]] == ["applying", "applying", "open"]

    # Starting a second batch while one is running is rejected.
    with pytest.raises(RuntimeError):
        doctor.start_batch(run["id"], ["3"], "conv-2")

    # Simulate restart recovery using work/doctor-batch-result.json and stored result event.
    work_dir = CONVERSATIONS_DIR / cid / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "doctor-batch-result.json").write_text(
        json.dumps({"results": {"1": {"status": "applied", "note": "Updated MEMORY.md"}, "2": {"status": "failed", "note": "Needs choice"}}}),
        encoding="utf-8",
    )
    db.append_event(cid, {"type": "result", "is_error": False, "errors": None, "result": "done", "interrupted": False})

    reconciled = doctor.reconcile_run(run["id"], is_running_fn=lambda _: False)
    assert reconciled["batches"][0]["status"] == "done"
    assert [f["status"] for f in reconciled["findings"]] == ["applied", "failed", "open"]
    assert reconciled["findings"][0]["result_note"] == "Updated MEMORY.md"
    assert reconciled["findings"][1]["result_note"] == "Needs choice"


def test_admin_doctor_api_and_auth(admin_client, member_client, monkeypatch):
    # Non-admins are rejected.
    assert member_client.get("/api/admin/doctor").status_code == 403

    run = doctor.save_run(
        [
            {"check": 16, "severity": "error", "file": "brain/MEMORY.md", "line": 1, "title": "Fix A", "evidence": "a", "suggestion": "fix a"},
            {"check": 12, "severity": "warn", "file": "brain/SOUL.md", "line": 1, "title": "Fix B", "evidence": "b", "suggestion": "fix b"},
        ],
        run_id="api-run",
        date="2026-12-21",
    )

    listing = admin_client.get("/api/admin/doctor")
    assert listing.status_code == 200
    assert listing.json()["runs"][0]["id"] == "api-run"

    detail = admin_client.get("/api/admin/doctor/runs/api-run")
    assert detail.status_code == 200 and len(detail.json()["run"]["findings"]) == 2
    assert admin_client.get("/api/admin/doctor/runs/nope").status_code == 404
    assert admin_client.get("/api/admin/doctor/runs/../evil").status_code in (400, 404)

    # Triage finding #1 with custom instruction.
    patched = admin_client.patch(
        "/api/admin/doctor/runs/api-run/findings/1",
        json={"status": "queued", "note": "Adjust wording only"},
    )
    assert patched.status_code == 200
    assert patched.json()["finding"]["status"] == "queued"
    assert patched.json()["finding"]["note"] == "Adjust wording only"

    # Suppress finding #2 and verify suppressions endpoint + delete.
    sup = admin_client.patch(
        "/api/admin/doctor/runs/api-run/findings/2",
        json={"status": "ignored", "suppress": True, "note": "Keep duplicate"},
    )
    assert sup.status_code == 200 and sup.json()["suppressions_count"] == 1
    sups = admin_client.get("/api/admin/doctor/suppressions").json()["suppressions"]
    assert len(sups) == 1
    fp = sups[0]["fingerprint"]
    assert admin_client.delete(f"/api/admin/doctor/suppressions/{fp}").status_code == 200
    assert admin_client.delete(f"/api/admin/doctor/suppressions/{fp}").status_code == 404

    # Context endpoint returns file lines and rejects traversal.
    ctx = admin_client.get("/api/admin/doctor/context", params={"file": "brain/MEMORY.md", "line": 1})
    assert ctx.status_code == 200 and ctx.json()["exists"] is True
    assert admin_client.get("/api/admin/doctor/context", params={"file": "brain/../config.json"}).status_code == 400

    # Bulk update (including suppress on bulk ignore and validation).
    bad_bulk = admin_client.post(
        "/api/admin/doctor/runs/api-run/findings/bulk",
        json={"finding_ids": ["2"], "status": "queued", "suppress": True},
    )
    assert bad_bulk.status_code == 400

    bulk_ignore = admin_client.post(
        "/api/admin/doctor/runs/api-run/findings/bulk",
        json={"finding_ids": ["2"], "status": "ignored", "suppress": True},
    )
    assert bulk_ignore.status_code == 200
    assert bulk_ignore.json()["suppressions_count"] == 1
    assert bulk_ignore.json()["findings"][0]["suppress"] is True

    bulk = admin_client.post(
        "/api/admin/doctor/runs/api-run/findings/bulk",
        json={"finding_ids": ["2"], "status": "open"},
    )
    assert bulk.status_code == 200
    assert bulk.json()["counts"]["by_status"]["open"] == 1
    assert bulk.json()["suppressions_count"] == 0
    assert bulk.json()["findings"][0]["suppress"] is False

    # Apply batch endpoint with mocked runtime.start_or_steer and collect_turn_output.
    captured = {}

    async def fake_start_or_steer(cfg, conversation_id, **kwargs):
        captured["conversation_id"] = conversation_id
        captured["prompt"] = kwargs["prompt"]
        return runtime.Started(conversation_id, 0, False, {}, "test-model", "medium")

    async def fake_collect(started):
        return runtime.TurnOutput(text="Applied #1", files=[], error=None, interrupted=False, notices=[])

    monkeypatch.setattr(runtime, "start_or_steer", fake_start_or_steer)
    monkeypatch.setattr(runtime, "collect_turn_output", fake_collect)
    monkeypatch.setattr(runtime, "is_running", lambda cid: False)

    applied = admin_client.post("/api/admin/doctor/runs/api-run/apply", json={})
    assert applied.status_code == 202
    assert "Adjust wording only" in captured["prompt"]
    assert (CONVERSATIONS_DIR / captured["conversation_id"] / "work" / "doctor-batch.json").is_file()