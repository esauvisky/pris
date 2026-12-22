"""Saves a prompt-doctor workflow result as a structured run in $PRIS_ROOT/data/prompt-doctor/runs/
(applying active suppressions) and writes the markdown report file.

Usage:
  python save_report.py --workflow <workflow.json> --static <static.json> --out <report.md> [--source cron|manual] [--conversation-id <id>]
"""
import argparse
import json
from pathlib import Path

from pris.core import doctor
from pris.core.config import load_config


def _budget_rows(static_data: dict) -> list[dict]:
    history = static_data.get("budget")
    if not isinstance(history, list) or not history:
        return []
    current = history[0].get("files", {})
    prev = history[1].get("files", {}) if len(history) > 1 else {}
    rows: list[dict] = []
    total = 0
    prev_total = 0
    has_prev = bool(prev)
    for fname, tokens in current.items():
        tok = int(tokens)
        total += tok
        prev_tok = prev.get(fname)
        change = None if prev_tok is None else tok - int(prev_tok)
        if prev_tok is not None:
            prev_total += int(prev_tok)
        rows.append({"file": fname, "tokens": tok, "change": change})
    rows.append({"file": "total", "tokens": total, "change": (total - prev_total) if has_prev else None})
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflow", required=True, help="JSON file with {failed, findings} from doctor.workflow.js")
    parser.add_argument("--static", required=True, help="JSON file written by static_checks.py")
    parser.add_argument("--out", required=True, help="Output markdown report path")
    parser.add_argument("--source", default="manual")
    parser.add_argument("--conversation-id", default=None)
    args = parser.parse_args()

    wf = json.loads(Path(args.workflow).read_text(encoding="utf-8"))
    st = json.loads(Path(args.static).read_text(encoding="utf-8"))
    findings = wf["findings"]
    failed = wf["failed"] if "failed" in wf else []
    budget = _budget_rows(st)

    run = doctor.save_run(
        findings,
        source=args.source,
        conversation_id=args.conversation_id,
        failed_reviewers=failed,
        budget=budget,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doctor.render_markdown_report(run), encoding="utf-8")

    cfg = load_config()
    admin_url = None
    if cfg.web is not None and cfg.web.url:
        admin_url = f"{cfg.web.url.rstrip('/')}/admin#doctor/{run['id']}"

    counts = doctor.count_findings(run["findings"])
    open_findings = [f for f in run["findings"] if f["status"] == "open"]
    top5 = [
        {"number": f["number"], "severity": f["severity"], "file": f["file"], "line": f["line"], "title": f["title"]}
        for f in open_findings[:5]
    ]
    print(json.dumps({
        "run_id": run["id"],
        "date": run["date"],
        "report_path": str(out_path),
        "admin_url": admin_url,
        "counts": counts,
        "top5": top5,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()