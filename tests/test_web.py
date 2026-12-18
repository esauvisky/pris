import pytest

from conftest import append, write
from pris.core import brain, skills, users, websessions
from pris.core.config import BRAIN_DIR, SKILLS_DIR, WORKSPACE_SKILLS_DIR


def test_first_visit_has_no_session():
    from fastapi.testclient import TestClient

    from pris.channels.web.app import web_app
    client = TestClient(web_app, follow_redirects=False)
    assert client.get("/api/me").status_code == 401
    assert client.get("/admin").status_code == 303 and client.get("/api/admin/users").status_code == 401


def test_an_unlinked_browser_can_only_link(unlinked_client):
    assert unlinked_client.get("/api/me").json() == {"name": "Probe", "linked": False, "browser": False, "admin": False}
    for path in ("/api/commands", "/api/conversations", "/api/browser"):
        assert unlinked_client.get(path).status_code == 403, path
    assert unlinked_client.get("/api/admin/users").status_code == 401
    assert len(unlinked_client.post("/api/link-code").json()["code"]) == websessions.LINK_CODE_LENGTH


def test_linking_attaches_the_session_and_wrong_codes_do_not(unlinked_client, member):
    code = unlinked_client.post("/api/link-code").json()["code"]
    assert websessions.redeem_link_code("ZZZZZZ", member).status == "wrong"
    assert unlinked_client.get("/api/me").json()["linked"] is False
    assert websessions.redeem_link_code(code, member).user.id == member.id
    me = unlinked_client.get("/api/me").json()
    assert me["linked"] and me["name"] == "Bia" and not me["admin"]
    assert websessions.redeem_link_code(code, member).status == "wrong"


def test_a_member_chats_but_has_no_admin_panel(member_client):
    assert member_client.get("/api/conversations").status_code == 200
    names = [c["name"] for c in member_client.get("/api/commands").json()]
    assert "retry" in names and "restart" not in names and "undo" not in names
    assert member_client.get("/api/admin/users").status_code == 403 and member_client.get("/admin").status_code == 403


@pytest.mark.parametrize("path", [
    "/admin", "/api/admin/me", "/api/admin/status", "/api/admin/users", "/api/admin/sessions", "/api/admin/user-names",
    "/api/admin/skills", "/api/admin/inbox", "/api/admin/brain/commits", "/api/admin/config", "/api/admin/browser",
    "/api/admin/cron", "/api/admin/usage", "/api/admin/prompts", "/api/admin/memory", "/api/admin/agents",
])
def test_admin_pages_load(admin_client, path):
    assert admin_client.get(path).status_code == 200, path


def test_removed_routes_are_gone(admin_client):
    assert admin_client.get("/api/admin/permissions").status_code == 404
    for path in ("/api/admin/skills/x/approve", "/api/admin/skills/x/archive", "/api/admin/skills/x/proposal/accept"):
        assert admin_client.post(path).status_code in (404, 405), path


def test_user_management(admin_client, admin):
    created = admin_client.post("/api/admin/users", json={"name": "Temp", "is_admin": False, "telegram_id": None})
    assert created.status_code == 201 and created.json()["is_admin"] is False
    temp_id = created.json()["id"]
    updated = admin_client.put(f"/api/admin/users/{temp_id}", json={"name": "Temp2", "is_admin": True}).json()
    assert updated["name"] == "Temp2" and updated["is_admin"] is True
    assert (BRAIN_DIR / "users/Temp2.md").is_file() and not (BRAIN_DIR / "users/Temp.md").exists()
    assert admin_client.put(f"/api/admin/users/{temp_id}", json={"name": "Temp2", "is_admin": False}).status_code == 200
    assert admin_client.put(f"/api/admin/users/{admin.id}", json={"name": admin.name, "is_admin": False}).status_code == 400
    assert admin_client.delete(f"/api/admin/users/{admin.id}").status_code == 400
    assert admin_client.post("/api/admin/users", json={"name": "Ana", "is_admin": False, "telegram_id": None}).status_code == 409
    assert admin_client.delete(f"/api/admin/users/{temp_id}").status_code == 200
    assert [u.name for u in users.list_users()] == ["Ana", "Bia"]


def test_inbox_flow(admin_client):
    assert admin_client.get("/api/admin/inbox").json() == {"files": []}
    append("MEMORY.md", "\n- probe\n")
    write("memory/topic.md", "# topic\n")
    append("SOUL.md", "\ngarbage\n")
    assert [f["path"] for f in admin_client.get("/api/admin/inbox").json()["files"]] == ["MEMORY.md", "SOUL.md", "memory/topic.md"]
    assert admin_client.get("/api/admin/inbox/file", params={"path": "MEMORY.md"}).json()["status"] == "modified"
    assert admin_client.get("/api/admin/inbox/file", params={"path": "../config.json"}).status_code == 404
    assert admin_client.post("/api/admin/inbox/commit", json={"paths": []}).status_code == 400
    assert admin_client.post("/api/admin/inbox/commit", json={"paths": ["IDENTITY.md"]}).status_code == 404
    committed = admin_client.post("/api/admin/inbox/commit", json={"paths": ["MEMORY.md"]})
    assert committed.status_code == 200 and committed.json()["files"] == ["MEMORY.md"]
    edited = admin_client.put("/api/admin/inbox/file", json={"path": "memory/topic.md", "content": "# trimmed\n"})
    assert edited.status_code == 200 and (BRAIN_DIR / "memory/topic.md").read_text() == "# trimmed\n"
    discarded = admin_client.post("/api/admin/inbox/discard", json={"paths": ["SOUL.md"]})
    assert discarded.status_code == 200 and "garbage" not in (BRAIN_DIR / "SOUL.md").read_text()
    assert admin_client.get("/api/admin/inbox").json() == {"files": []}


def test_an_editor_save_commits_only_its_own_file(admin_client):
    append("SOUL.md", "\npending from a turn\n")
    memory = admin_client.get("/api/admin/memory/MEMORY.md").json()["content"]
    assert admin_client.put("/api/admin/memory/MEMORY.md", json={"content": memory + "\n- saved in the editor\n"}).status_code in (200, 204)
    assert [f["path"] for f in admin_client.get("/api/admin/inbox").json()["files"]] == ["SOUL.md"]
    sha = brain.head(BRAIN_DIR)
    assert admin_client.post(f"/api/admin/brain/commits/{sha}/revert").json()["commit"]
    assert [f["path"] for f in admin_client.get("/api/admin/inbox").json()["files"]] == ["SOUL.md"]


def test_skills_are_categorized_and_editable(admin_client):
    write("skills/actions/probe/SKILL.md", "---\nname: probe\ndescription: A probe.\n---\nSteps.\n")
    brain.approve(BRAIN_DIR, ["skills/actions/probe/SKILL.md"])
    names = skills.sync_workspace_skills()
    assert "probe" in names and "pris-development" in names
    assert (WORKSPACE_SKILLS_DIR / "probe").resolve() == (SKILLS_DIR / "actions" / "probe").resolve()
    listed = {s["name"]: s for s in admin_client.get("/api/admin/skills").json()["skills"]}
    assert listed["probe"]["origin"] is not None and listed["pris-development"]["shipped"] and "tier" not in listed["probe"]
    assert admin_client.put("/api/admin/skills/probe", json={"content": "---\nname: probe\ndescription: Edited.\n---\n"}).status_code == 200
    assert admin_client.post("/api/admin/skills/probe/enabled", json={"enabled": False}).json()["skill"]["enabled"] is False
    assert (SKILLS_DIR / "actions" / "probe" / "SKILL.md.disabled").is_file()
    assert admin_client.post("/api/admin/skills/probe/enabled", json={"enabled": True}).json()["skill"]["enabled"] is True
    assert len(admin_client.get("/api/admin/file-history", params={"kind": "skill", "name": "probe"}).json()["entries"]) == 4
    assert admin_client.put("/api/admin/skills/pris-development", json={"content": "x"}).status_code == 400
    write("skills/actions/SKILL.md", "---\nname: actions\ndescription: Not a skill.\n---\n")
    assert "probe" in skills.sync_workspace_skills() and "actions" not in skills.sync_workspace_skills()
    write("skills/knowledge/probe/SKILL.md", "---\nname: probe\ndescription: Twin.\n---\n")
    with pytest.raises(FileExistsError, match="defined more than once"):
        skills.sync_workspace_skills()


def test_reflection_run_needs_the_loop(admin_client):
    assert admin_client.get("/api/admin/reflection").json() == {"running": False}
    assert admin_client.post("/api/admin/reflection/run").status_code == 409
