"""Reads Claude Code workflow runs and per-agent transcripts stored under CLAUDE_CONFIG_DIR."""

import json
import re
from pathlib import Path

from pris.core.config import CLAUDE_CONFIG_DIR

RUN_ID_RE = re.compile(r"^wf_[A-Za-z0-9-]+$")
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_TRANSCRIPT_DIR_RE = re.compile(r"Transcript dir:\s*(\S+)")


def is_valid_run_id(run_id: str) -> bool:
    return RUN_ID_RE.fullmatch(run_id) is not None


def is_valid_agent_id(agent_id: str) -> bool:
    return AGENT_ID_RE.fullmatch(agent_id) is not None


def _projects_root() -> Path:
    return CLAUDE_CONFIG_DIR / "projects"


def find_session_dir(session_id: str | None, events: list[dict], run_id: str) -> Path | None:
    """Locates the Claude project session directory containing `run_id` for this conversation.

    Checks `session_id` first, then falls back to any `Transcript dir:` recorded in this conversation's
    Workflow tool results (for conversations whose session id changed after a rewind or fork), constrained
    under CLAUDE_CONFIG_DIR/projects.
    """
    projects = _projects_root()
    if not projects.is_dir():
        return None
    projects_real = projects.resolve()

    candidates: list[Path] = []
    if session_id:
        for proj in projects.iterdir():
            if proj.is_dir():
                cand = proj / session_id
                if cand.is_dir():
                    candidates.append(cand)

    for ev in events:
        if ev.get("type") != "tool_result":
            continue
        content = ev.get("content")
        if not isinstance(content, str) or run_id not in content:
            continue
        m = _TRANSCRIPT_DIR_RE.search(content)
        if m is None:
            continue
        tdir = Path(m.group(1))
        # Transcript dir is <session_dir>/subagents/workflows/<run_id>.
        if tdir.name == run_id and tdir.parent.name == "workflows" and tdir.parent.parent.name == "subagents":
            cand = tdir.parent.parent.parent
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            if resolved.is_relative_to(projects_real) and resolved.is_dir() and resolved not in candidates:
                candidates.append(resolved)

    for cand in candidates:
        if (cand / "workflows" / f"{run_id}.json").is_file() or (cand / "subagents" / "workflows" / run_id).is_dir():
            return cand
    return None


def _normalize_state(raw: str | None, started_at: int | float | None) -> str:
    if raw in ("error", "failed"):
        return "failed"
    if raw in ("done", "completed"):
        return "done"
    if started_at is not None or raw in ("running", "progress"):
        return "running"
    return "queued"


def _read_journal(subagent_dir: Path) -> list[dict]:
    path = subagent_dir / "journal.jsonl"
    if not path.is_file():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line:
            out.append(json.loads(line))
    return out


def _read_agent_meta(subagent_dir: Path, agent_id: str) -> dict | None:
    path = subagent_dir / f"agent-{agent_id}.meta.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8", errors="replace"))


def _preview_result(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value[:240]
    text = json.dumps(value, ensure_ascii=False)
    return text[:240] + "…" if len(text) > 240 else text


def read_workflow(session_dir: Path, run_id: str) -> dict | None:
    if not is_valid_run_id(run_id):
        raise ValueError(f"invalid workflow run id: {run_id}")
    summary_path = session_dir / "workflows" / f"{run_id}.json"
    subagent_dir = session_dir / "subagents" / "workflows" / run_id

    def has_transcript(agent_id: str | None) -> bool:
        return bool(agent_id and is_valid_agent_id(agent_id) and (subagent_dir / f"agent-{agent_id}.jsonl").is_file())

    if summary_path.is_file():
        raw = json.loads(summary_path.read_text(encoding="utf-8", errors="replace"))
        progress = raw.get("workflowProgress") if isinstance(raw.get("workflowProgress"), list) else []
        phases: list[dict] = []
        agents: list[dict] = []
        for row in progress:
            rtype = row.get("type")
            if rtype == "workflow_phase":
                phases.append({
                    "index": row.get("index", len(phases) + 1),
                    "title": str(row.get("title", "")),
                    "detail": row.get("detail") if isinstance(row.get("detail"), str) else None,
                })
            elif rtype == "workflow_agent":
                aid = row.get("agentId") if isinstance(row.get("agentId"), str) else None
                started = row.get("startedAt") if isinstance(row.get("startedAt"), (int, float)) else None
                agents.append({
                    "index": row.get("index", len(agents) + 1),
                    "label": str(row.get("label", f"agent-{len(agents) + 1}")),
                    "phase_index": row.get("phaseIndex") if isinstance(row.get("phaseIndex"), int) else None,
                    "phase_title": row.get("phaseTitle") if isinstance(row.get("phaseTitle"), str) else None,
                    "agent_id": aid,
                    "model": row.get("model") if isinstance(row.get("model"), str) else None,
                    "state": _normalize_state(row.get("state") if isinstance(row.get("state"), str) else None, started),
                    "started_at": started,
                    "duration_ms": row.get("durationMs") if isinstance(row.get("durationMs"), (int, float)) else None,
                    "tokens": row.get("tokens") if isinstance(row.get("tokens"), int) else None,
                    "tool_calls": row.get("toolCalls") if isinstance(row.get("toolCalls"), int) else None,
                    "last_tool_name": row.get("lastToolName") if isinstance(row.get("lastToolName"), str) else None,
                    "last_tool_summary": row.get("lastToolSummary") if isinstance(row.get("lastToolSummary"), str) else None,
                    "prompt_preview": row.get("promptPreview") if isinstance(row.get("promptPreview"), str) else None,
                    "result_preview": row.get("resultPreview") if isinstance(row.get("resultPreview"), str) else None,
                    "error": row.get("error") if isinstance(row.get("error"), str) else None,
                    "has_transcript": has_transcript(aid),
                })

        if not phases and isinstance(raw.get("phases"), list):
            for idx, p in enumerate(raw["phases"], start=1):
                if isinstance(p, dict):
                    phases.append({
                        "index": idx,
                        "title": str(p.get("title", "")),
                        "detail": p.get("detail") if isinstance(p.get("detail"), str) else None,
                    })

        return {
            "run_id": run_id,
            "workflow_name": raw.get("workflowName") if isinstance(raw.get("workflowName"), str) else None,
            "summary": raw.get("summary") if isinstance(raw.get("summary"), str) else None,
            "status": raw.get("status") if isinstance(raw.get("status"), str) else "completed",
            "duration_ms": raw.get("durationMs") if isinstance(raw.get("durationMs"), (int, float)) else None,
            "start_time": raw.get("startTime") if isinstance(raw.get("startTime"), (int, float)) else None,
            "total_tokens": raw.get("totalTokens") if isinstance(raw.get("totalTokens"), int) else None,
            "total_tool_calls": raw.get("totalToolCalls") if isinstance(raw.get("totalToolCalls"), int) else None,
            "phases": phases,
            "agents": agents,
            "result": raw.get("result"),
            "script": raw.get("script") if isinstance(raw.get("script"), str) else None,
        }

    if not subagent_dir.is_dir():
        return None

    # Live workflow before its final summary JSON is written: synthesize from journal.jsonl and agent meta files.
    journal = _read_journal(subagent_dir)
    phase_titles: list[str] = []
    by_agent: dict[str, dict] = {}
    next_index = 1

    for entry in journal:
        aid = entry.get("agentId") if isinstance(entry.get("agentId"), str) else None
        etype = entry.get("type")
        if etype == "started" and aid is not None:
            phase = entry.get("phase") if isinstance(entry.get("phase"), str) else None
            if phase is not None and phase not in phase_titles:
                phase_titles.append(phase)
            meta = _read_agent_meta(subagent_dir, aid)
            by_agent[aid] = {
                "index": next_index,
                "label": str(entry.get("label", aid)),
                "phase_index": phase_titles.index(phase) + 1 if phase is not None else None,
                "phase_title": phase,
                "agent_id": aid,
                "model": meta.get("model") if isinstance(meta, dict) and isinstance(meta.get("model"), str) else None,
                "state": "running",
                "started_at": None,
                "duration_ms": None,
                "tokens": None,
                "tool_calls": None,
                "last_tool_name": None,
                "last_tool_summary": None,
                "prompt_preview": None,
                "result_preview": None,
                "error": None,
                "has_transcript": has_transcript(aid),
            }
            next_index += 1
        elif etype == "result" and aid is not None and aid in by_agent:
            rec = by_agent[aid]
            tools_used = entry.get("toolsUsed") if isinstance(entry.get("toolsUsed"), list) else []
            err = entry.get("error") if isinstance(entry.get("error"), str) else None
            rec["state"] = "failed" if err is not None else "done"
            rec["result_preview"] = _preview_result(entry.get("result"))
            rec["error"] = err
            if tools_used:
                rec["last_tool_name"] = str(tools_used[-1])
            rec["has_transcript"] = has_transcript(aid)

    for path in sorted(subagent_dir.glob("agent-*.jsonl")):
        aid = path.stem[len("agent-"):]
        if not is_valid_agent_id(aid) or aid in by_agent:
            continue
        meta = _read_agent_meta(subagent_dir, aid)
        phase = meta.get("workflowPhase") if isinstance(meta, dict) and isinstance(meta.get("workflowPhase"), str) else None
        if phase is not None and phase not in phase_titles:
            phase_titles.append(phase)
        by_agent[aid] = {
            "index": next_index,
            "label": meta.get("description") if isinstance(meta, dict) and isinstance(meta.get("description"), str) else aid,
            "phase_index": phase_titles.index(phase) + 1 if phase is not None else None,
            "phase_title": phase,
            "agent_id": aid,
            "model": meta.get("model") if isinstance(meta, dict) and isinstance(meta.get("model"), str) else None,
            "state": "running",
            "started_at": None,
            "duration_ms": None,
            "tokens": None,
            "tool_calls": None,
            "last_tool_name": None,
            "last_tool_summary": None,
            "prompt_preview": None,
            "result_preview": None,
            "error": None,
            "has_transcript": True,
        }
        next_index += 1

    return {
        "run_id": run_id,
        "workflow_name": None,
        "summary": None,
        "status": "running",
        "duration_ms": None,
        "start_time": None,
        "total_tokens": None,
        "total_tool_calls": None,
        "phases": [{"index": i, "title": title, "detail": None} for i, title in enumerate(phase_titles, start=1)],
        "agents": list(by_agent.values()),
        "result": None,
        "script": None,
    }


def _tool_result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                else:
                    parts.append(f"[{block.get('type', 'block')}]")
        return "\n".join(parts)
    return "" if content is None else str(content)


def _read_transcript(path: Path) -> list[dict]:
    """The prompts, texts, thoughts, tool calls and results of an agent's transcript."""
    events: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line:
            continue
        row = json.loads(line)
        rtype = row.get("type")
        if rtype not in ("user", "assistant"):
            continue
        if row.get("isMeta") is True or row.get("isSynthetic") is True:
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        ts = row.get("timestamp") if isinstance(row.get("timestamp"), str) else None
        if rtype == "user":
            if isinstance(content, str):
                events.append({"type": "user", "text": content, "timestamp": ts})
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        events.append({"type": "user", "text": str(block.get("text", "")), "timestamp": ts})
                    elif btype == "tool_result":
                        events.append({
                            "type": "tool_result",
                            "tool_use_id": str(block.get("tool_use_id", "")),
                            "is_error": block.get("is_error") is True,
                            "content": _tool_result_text(block.get("content")),
                            "timestamp": ts,
                        })
        else:
            if isinstance(content, str):
                events.append({"type": "text", "text": content, "timestamp": ts})
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "thinking":
                        text = str(block.get("thinking", ""))
                        if text:
                            events.append({"type": "thinking", "text": text, "timestamp": ts})
                    elif btype == "text":
                        text = str(block.get("text", ""))
                        if text:
                            events.append({"type": "text", "text": text, "timestamp": ts})
                    elif btype in ("tool_use", "server_tool_use"):
                        events.append({
                            "type": "tool_use",
                            "id": str(block.get("id", "")),
                            "name": str(block.get("name", "")),
                            "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                            "timestamp": ts,
                        })
    return events


def read_workflow_agent(session_dir: Path, run_id: str, agent_id: str) -> dict | None:
    if not is_valid_run_id(run_id):
        raise ValueError(f"invalid workflow run id: {run_id}")
    if not is_valid_agent_id(agent_id):
        raise ValueError(f"invalid workflow agent id: {agent_id}")
    subagent_dir = session_dir / "subagents" / "workflows" / run_id
    transcript_path = subagent_dir / f"agent-{agent_id}.jsonl"
    if not transcript_path.is_file():
        return None

    events = _read_transcript(transcript_path)
    journal = _read_journal(subagent_dir)
    result_val = None
    for entry in reversed(journal):
        if entry.get("type") == "result" and entry.get("agentId") == agent_id:
            result_val = entry.get("result")
            break

    return {
        "agent_id": agent_id,
        "meta": _read_agent_meta(subagent_dir, agent_id),
        "result": result_val,
        "events": events,
    }


def _subagent_file(agent_id: str, suffix: str) -> Path | None:
    """A file the CLI keeps of a subagent, under the session that started it: a rewind or a fork changes the
    conversation's session. None until the CLI has written it."""
    if not is_valid_agent_id(agent_id):
        raise ValueError(f"invalid agent id: {agent_id}")
    return next(_projects_root().glob(f"*/*/subagents/agent-{agent_id}{suffix}"), None)


def read_subagent(agent_id: str) -> list[dict]:
    """The transcript of a subagent, as of read_workflow_agent. Empty until it has said something."""
    path = _subagent_file(agent_id, ".jsonl")
    return [] if path is None else _read_transcript(path)


def subagent_model(agent_id: str) -> str | None:
    """The model a subagent runs on. None until the CLI has noted it."""
    path = _subagent_file(agent_id, ".meta.json")
    if path is None:
        return None
    meta = json.loads(path.read_text(encoding="utf-8"))
    return meta["model"] if "model" in meta else None
