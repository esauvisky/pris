import json

from fastapi.testclient import TestClient

from pris.channels.web.app import web_app
from pris.core import db, users, websessions, workflows


def _client_for(name: str, is_admin: bool) -> tuple[TestClient, users.User]:
    user = users.create_user(name, is_admin=is_admin, telegram_id=None)
    sess, token = websessions.create_session(f"{name}-browser")
    db.set_web_session_user(sess.id, user.id)
    client = TestClient(web_app)
    client.cookies.set("pris_session", token)
    return client, user


def test_workflow_endpoints_serve_completed_and_agent_transcript(monkeypatch, tmp_path):
    monkeypatch.setattr(workflows, "CLAUDE_CONFIG_DIR", tmp_path)
    owner_client, owner = _client_for("wf_owner", is_admin=False)
    other_client, _ = _client_for("wf_other", is_admin=False)
    admin_client, _ = _client_for("wf_admin", is_admin=True)

    cid = "conv-wf-1"
    db.create_conversation(cid, "web", owner.id, "wf conv", "m")
    session_id = "sess-wf-1"
    db.set_conversation_session(cid, session_id, None)

    sess_dir = tmp_path / "projects" / "-proj" / session_id
    (sess_dir / "workflows").mkdir(parents=True)
    sub_dir = sess_dir / "subagents" / "workflows" / "wf_test123"
    sub_dir.mkdir(parents=True)

    (sess_dir / "workflows" / "wf_test123.json").write_text(json.dumps({
        "runId": "wf_test123",
        "workflowName": "demo-wf",
        "summary": "Check things",
        "status": "completed",
        "durationMs": 3200,
        "startTime": 1000,
        "totalTokens": 1200,
        "totalToolCalls": 2,
        "workflowProgress": [
            {"type": "workflow_phase", "index": 1, "title": "Inspect", "detail": "scan files"},
            {
                "type": "workflow_agent",
                "index": 1,
                "label": "inspect:a",
                "phaseIndex": 1,
                "phaseTitle": "Inspect",
                "agentId": "ag1",
                "model": "claude-haiku",
                "state": "done",
                "durationMs": 1500,
                "toolCalls": 1,
                "resultPreview": "all good",
            },
        ],
    }))
    (sub_dir / "agent-ag1.meta.json").write_text(json.dumps({"model": "claude-haiku", "description": "inspect:a"}))
    (sub_dir / "agent-ag1.jsonl").write_text(
        json.dumps({"type": "user", "isSidechain": True, "message": {"role": "user", "content": "check a"}}) + "\n"
        + json.dumps({"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls", "description": "List files"}},
        ]}}) + "\n"
        + json.dumps({"type": "user", "isSidechain": True, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "file.txt"},
        ]}}) + "\n"
        + json.dumps({"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Found file.txt"},
        ]}}) + "\n"
    )
    (sub_dir / "journal.jsonl").write_text(
        json.dumps({"type": "result", "agentId": "ag1", "result": {"ok": True}}) + "\n"
    )

    # Owner and admin can read both workflow and individual agent transcript.
    for client in (owner_client, admin_client):
        r = client.get(f"/api/conversations/{cid}/workflows/wf_test123")
        assert r.status_code == 200
        body = r.json()
        assert body["workflow_name"] == "demo-wf"
        assert body["phases"] == [{"index": 1, "title": "Inspect", "detail": "scan files"}]
        assert len(body["agents"]) == 1
        assert body["agents"][0]["agent_id"] == "ag1"
        assert body["agents"][0]["has_transcript"] is True

        ra = client.get(f"/api/conversations/{cid}/workflows/wf_test123/agents/ag1")
        assert ra.status_code == 200
        abody = ra.json()
        assert [e["type"] for e in abody["events"]] == ["user", "tool_use", "tool_result", "text"]
        assert abody["result"] == {"ok": True}

    # Foreign user gets 404; invalid ids get 400.
    assert other_client.get(f"/api/conversations/{cid}/workflows/wf_test123").status_code == 404
    assert owner_client.get(f"/api/conversations/{cid}/workflows/not-a-run").status_code == 400
    assert owner_client.get(f"/api/conversations/{cid}/workflows/wf_test123/agents/bad!id").status_code == 400


def test_workflow_synthesizes_live_journal(tmp_path):
    sess_dir = tmp_path / "sess"
    sub_dir = sess_dir / "subagents" / "workflows" / "wf_live99"
    sub_dir.mkdir(parents=True)
    (sub_dir / "journal.jsonl").write_text(
        json.dumps({"type": "launched"}) + "\n"
        + json.dumps({"type": "started", "agentId": "a1", "label": "scan:one", "phase": "Scan"}) + "\n"
    )
    (sub_dir / "agent-a1.meta.json").write_text(json.dumps({"model": "claude-sonnet"}))
    (sub_dir / "agent-a1.jsonl").write_text("")

    data = workflows.read_workflow(sess_dir, "wf_live99")
    assert data is not None
    assert data["status"] == "running"
    assert data["phases"] == [{"index": 1, "title": "Scan", "detail": None}]
    assert data["agents"][0]["label"] == "scan:one"
    assert data["agents"][0]["state"] == "running"
    assert data["agents"][0]["has_transcript"] is True