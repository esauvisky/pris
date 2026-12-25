import asyncio
import dataclasses
import json
import re
import time
import types
import uuid

import pytest

from conftest import append, write
from pris.channels.telegram import bot as tg_bot
from pris.channels.web import app as web_app_mod
from pris.core import brain, commands, db, runtime, skills, users, websessions
from pris.core.config import BRAIN_DIR, CONFIG_PATH, CONVERSATIONS_DIR, SKILLS_DIR, WORKSPACE_SKILLS_DIR, load_config


@pytest.fixture
def pristine_config():
    before = CONFIG_PATH.read_text(encoding="utf-8")
    yield
    CONFIG_PATH.write_text(before, encoding="utf-8")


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


def test_the_command_menu_gets_what_each_command_takes(member_client):
    hints = {c["name"]: c["hint"] for c in member_client.get("/api/commands").json()}
    assert hints["fork"] == "[prompt]" and hints["btw"] == "[question]" and hints["stop"] is None


@pytest.mark.parametrize("path", [
    "/admin", "/api/admin/me", "/api/admin/status", "/api/admin/users", "/api/admin/sessions", "/api/admin/user-names",
    "/api/admin/skills", "/api/admin/inbox", "/api/admin/doctor", "/api/admin/doctor/suppressions", "/api/admin/config", "/api/admin/browser",
    "/api/admin/cron", "/api/admin/usage", "/api/admin/prompts", "/api/admin/roles",
])
def test_admin_pages_load(admin_client, path):
    assert admin_client.get(path).status_code == 200, path


@pytest.mark.parametrize("url,files", [
    ("/admin", ("/assets/theme.js", "/assets/theme.css", "/style.css", "/admin/admin.css", "/admin/admin.js")),
    ("/", ("/assets/theme.js", "/assets/theme.css", "/style.css", "/app.js")),
    ("/c/0000", ("/style.css", "/app.js")),
])
def test_pages_load_their_files_under_versioned_names(admin_client, url, files):
    page = admin_client.get(url)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    for name in files:
        versioned = re.search(rf'"({re.escape(name)}\?v=\d+)"', page.text).group(1)
        assert admin_client.get(versioned).status_code == 200, versioned
        assert f'"{name}"' not in page.text
    # Fonts keep their plain names: the stylesheet asks for them by the same url the page preloads.
    assert re.search(r'href="/assets/fonts/[^"?]+\.woff2"', page.text)


def test_the_app_installs_without_a_session(pristine_config):
    from fastapi.testclient import TestClient

    from pris.channels.web.app import web_app
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["web"]["title"] = "Harbour"
    CONFIG_PATH.write_text(json.dumps(raw), encoding="utf-8")
    client = TestClient(web_app, follow_redirects=False)

    response = client.get("/manifest.webmanifest")
    assert response.status_code == 200 and response.headers["content-type"] == "application/manifest+json"
    manifest = response.json()
    assert manifest["name"] == manifest["short_name"] == "Harbour"
    assert manifest["start_url"] == "/" and manifest["display"] == "standalone"
    light = client.get("/assets/theme.css").text.split(':root[data-theme="dark"]')[0]
    assert f"--coast: {manifest['theme_color']};" in light and f"--water: {manifest['background_color']};" in light
    assert [(i["sizes"], i["purpose"]) for i in manifest["icons"]] == [
        ("192x192", "any"), ("512x512", "any"), ("512x512", "maskable"),
    ]
    for icon in manifest["icons"]:
        png = client.get(icon["src"]).content
        # The width and height of a PNG's header.
        assert f"{int.from_bytes(png[16:20])}x{int.from_bytes(png[20:24])}" == icon["sizes"], icon["src"]
    assert client.get("/assets/icons/apple-touch-icon.png").status_code == 200


def test_the_service_worker_is_at_the_root_and_caches_only_a_share():
    from fastapi.testclient import TestClient

    from pris.channels.web.app import web_app
    response = TestClient(web_app, follow_redirects=False).get("/sw.js")
    assert response.status_code == 200 and "javascript" in response.headers["content-type"]
    # The one request it answers is the share's form, and the one thing it stores is that form: a page, a script
    # or an API answer can only come from the server.
    assert re.findall(r'addEventListener\("(\w+)"', response.text) == ["install", "fetch", "push", "notificationclick"]
    assert 'event.request.method !== "POST" || new URL(event.request.url).pathname !== "/share") return;' in response.text
    assert re.findall(r"cache\w*\.\w+\(.*?,", response.text) == ['cache.put("/share",']
    assert "importScripts" not in response.text


def test_a_share_is_left_to_the_worker():
    from fastapi.testclient import TestClient

    from pris.channels.web.app import web_app
    client = TestClient(web_app, follow_redirects=False)

    assert client.get("/manifest.webmanifest").json()["share_target"] == {
        "action": "/share",
        "method": "POST",
        "enctype": "multipart/form-data",
        "params": {"title": "title", "text": "text", "url": "url", "files": [{"name": "files", "accept": ["*/*"]}]},
    }
    page = client.get("/share")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert 'id="share-dialog"' in page.text
    # The server takes no form there: the worker answers the post before it leaves the device.
    assert client.post("/share", files={"files": ("a.txt", b"a")}).status_code == 405


def test_only_the_chat_applies_the_text_size_before_it_draws(admin_client):
    chat = admin_client.get("/").text
    script = re.search(r'<script src="(/assets/text-size\.js\?v=\d+)"></script>', chat)
    assert script.start() < chat.index("<body")
    assert admin_client.get(script.group(1)).status_code == 200
    assert "text-size.js" not in admin_client.get("/admin").text


def test_only_the_chat_has_a_rail_to_resize_and_applies_its_width_before_it_draws(admin_client):
    chat = admin_client.get("/").text
    script = re.search(r'<script src="(/assets/rail-width\.js\?v=\d+)"></script>', chat)
    assert script.start() < chat.index("<body")
    assert admin_client.get(script.group(1)).status_code == 200
    assert 'id="rail-resize" role="separator" tabindex="0"' in chat
    admin = admin_client.get("/admin").text
    assert "rail-width.js" not in admin and "rail-resize" not in admin


def test_every_channel_has_an_admin_channel_page_entry(admin_client):
    from pris.core.config import CHANNELS
    from pris.core.status import CHANNEL_NAMES

    js = admin_client.get("/admin/admin.js").text
    block = re.search(r"const CHANNEL_PAGES = \[(.*?)\];", js, re.S).group(1)
    names = set(re.findall(r'name:\s*"([^"]+)"', block))
    assert set(CHANNELS) <= names
    assert set(CHANNEL_NAMES) <= names


def test_removed_routes_are_gone(admin_client):
    assert admin_client.get("/api/admin/permissions").status_code == 404
    for path in ("/api/admin/memory", "/api/admin/memory/MEMORY.md", "/api/admin/brain/commits"):
        assert admin_client.get(path).status_code == 404, path
    for path in ("/api/admin/skills/x/approve", "/api/admin/skills/x/archive", "/api/admin/skills/x/proposal/accept", "/api/admin/approvals/x/decide"):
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
    write("skills/knowledge/topic/SKILL.md", "---\nname: topic\ndescription: A topic.\n---\n# topic\n")
    append("SOUL.md", "\ngarbage\n")
    assert [f["path"] for f in admin_client.get("/api/admin/inbox").json()["files"]] == ["MEMORY.md", "SOUL.md", "skills/knowledge/topic/SKILL.md"]
    assert admin_client.get("/api/admin/inbox/file", params={"path": "MEMORY.md"}).json()["status"] == "modified"
    assert admin_client.get("/api/admin/inbox/file", params={"path": "../config.json"}).status_code == 404
    assert admin_client.post("/api/admin/inbox/commit", json={"paths": []}).status_code == 400
    assert admin_client.post("/api/admin/inbox/commit", json={"paths": ["IDENTITY.md"]}).status_code == 404
    committed = admin_client.post("/api/admin/inbox/commit", json={"paths": ["MEMORY.md"]})
    assert committed.status_code == 200 and committed.json()["files"] == ["MEMORY.md"]
    trimmed = "---\nname: topic\ndescription: Trimmed.\n---\n"
    edited = admin_client.put("/api/admin/inbox/file", json={"path": "skills/knowledge/topic/SKILL.md", "content": trimmed})
    assert edited.status_code == 200 and (BRAIN_DIR / "skills/knowledge/topic/SKILL.md").read_text() == trimmed
    discarded = admin_client.post("/api/admin/inbox/discard", json={"paths": ["SOUL.md"]})
    assert discarded.status_code == 200 and "garbage" not in (BRAIN_DIR / "SOUL.md").read_text()
    assert admin_client.get("/api/admin/inbox").json() == {"files": []}


def test_an_editor_save_commits_only_its_own_file(admin_client):
    append("SOUL.md", "\npending from a turn\n")
    memory = admin_client.get("/api/admin/persona/MEMORY.md").json()["content"]
    saved = admin_client.put("/api/admin/persona/MEMORY.md", json={"content": memory + "\n- saved in the editor\n"})
    assert saved.status_code == 200 and saved.json()["commit"] == brain.head(BRAIN_DIR)
    assert [f["path"] for f in admin_client.get("/api/admin/inbox").json()["files"]] == ["SOUL.md"]
    assert len(admin_client.get("/api/admin/file-history", params={"kind": "persona", "name": "MEMORY.md"}).json()["entries"]) >= 1
    assert admin_client.get("/api/admin/file-history", params={"kind": "memory", "name": "MEMORY.md"}).status_code == 400


def test_skills_are_categorized_and_editable(admin_client):
    write("skills/actions/probe/SKILL.md", "---\nname: probe\ndescription: A probe.\n---\nSteps.\n")
    brain.approve(BRAIN_DIR, ["skills/actions/probe/SKILL.md"])
    names = skills.sync_workspace_skills()
    assert "probe" in names and "pris-development" in names
    assert (WORKSPACE_SKILLS_DIR / "probe").resolve() == (SKILLS_DIR / "actions" / "probe").resolve()
    listed = {s["name"]: s for s in admin_client.get("/api/admin/skills").json()["skills"]}
    assert listed["probe"]["origin"] is not None and listed["pris-development"]["shipped"] and "tier" not in listed["probe"]
    assert listed["probe"]["category"] == "actions" and listed["pris-development"]["category"] == "actions"
    write("skills/knowledge/lore/SKILL.md", "---\nname: lore\ndescription: Facts.\n---\n")
    assert admin_client.get("/api/admin/skills/lore").json()["category"] == "knowledge"
    (SKILLS_DIR / "knowledge" / "lore" / "SKILL.md").unlink()
    assert admin_client.put("/api/admin/skills/probe", json={"content": "---\nname: probe\ndescription: Edited.\n---\n"}).status_code == 200
    assert admin_client.post("/api/admin/skills/probe/enabled", json={"enabled": False}).json()["skill"]["enabled"] is False
    assert (SKILLS_DIR / "actions" / "probe" / "SKILL.md.disabled").is_file()
    assert admin_client.post("/api/admin/skills/probe/enabled", json={"enabled": True}).json()["skill"]["enabled"] is True
    assert len(admin_client.get("/api/admin/file-history", params={"kind": "skill", "name": "probe"}).json()["entries"]) == 4
    write("skills/actions/SKILL.md", "---\nname: actions\ndescription: Not a skill.\n---\n")
    assert "probe" in skills.sync_workspace_skills() and "actions" not in skills.sync_workspace_skills()
    write("skills/knowledge/probe/SKILL.md", "---\nname: probe\ndescription: Twin.\n---\n")
    with pytest.raises(FileExistsError, match="defined more than once"):
        skills.sync_workspace_skills()


def test_shipped_skills_are_overridden_and_reset(admin_client, tmp_path, monkeypatch):
    from pris.core import config

    shipped = tmp_path / "skills"
    (shipped / "kit" / "references").mkdir(parents=True)
    (shipped / "kit" / "__pycache__").mkdir()
    (shipped / "kit" / "SKILL.md").write_text("---\nname: kit\ndescription: Built in.\n---\nShipped steps.\n")
    (shipped / "kit" / "references" / "notes.md").write_text("notes\n")
    (shipped / "kit" / "__pycache__" / "x.pyc").write_bytes(b"\0")
    monkeypatch.setattr(config, "SHIPPED_SKILLS_DIR", shipped)
    skills.sync_workspace_skills()
    assert (WORKSPACE_SKILLS_DIR / "kit").resolve() == (shipped / "kit").resolve()

    view = admin_client.get("/api/admin/skills/kit").json()
    assert view["shipped"] and not view["override"] and view["shipped_content"] == view["content"]
    assert admin_client.post("/api/admin/skills/kit/enabled", json={"enabled": False}).status_code == 400
    assert admin_client.delete("/api/admin/skills/kit").status_code == 404

    saved = admin_client.put("/api/admin/skills/kit", json={"content": "---\nname: kit\ndescription: Mine.\n---\nMy steps.\n"}).json()
    override = SKILLS_DIR / "actions" / "kit"
    assert saved["skill"]["override"] and not saved["skill"]["shipped"] and "Shipped steps" in saved["skill"]["shipped_content"]
    assert (override / "references" / "notes.md").read_text() == "notes\n" and not (override / "__pycache__").exists()
    assert (WORKSPACE_SKILLS_DIR / "kit").resolve() == override.resolve()
    assert brain.git(BRAIN_DIR, "log", "-1", "--format=%s").strip() == "admin: override skill kit" and not brain.pending(BRAIN_DIR)
    listed = {s["name"]: s for s in admin_client.get("/api/admin/skills").json()["skills"]}
    assert listed["kit"]["override"] and listed["kit"]["description"] == "Mine."
    assert admin_client.post("/api/admin/skills/kit/enabled", json={"enabled": False}).json()["skill"]["enabled"] is False
    assert not brain.is_reflect_allowed("skills/actions/kit/SKILL.md")

    reset = admin_client.delete("/api/admin/skills/kit").json()
    assert reset["skill"]["shipped"] and reset["skill"]["enabled"] and not override.exists()
    assert brain.git(BRAIN_DIR, "log", "-1", "--format=%s").strip() == "admin: reset skill kit" and not brain.pending(BRAIN_DIR)
    assert (WORKSPACE_SKILLS_DIR / "kit").resolve() == (shipped / "kit").resolve()

    write("skills/actions/probe/SKILL.md", "---\nname: probe\ndescription: A probe.\n---\n")
    assert admin_client.delete("/api/admin/skills/probe").status_code == 400
    monkeypatch.undo()
    skills.sync_workspace_skills()
    assert not (WORKSPACE_SKILLS_DIR / "kit").exists()


def test_meta_does_not_expose_the_brain_inbox(admin_client):
    from fastapi.testclient import TestClient

    from pris.channels.web.app import web_app
    append("SOUL.md", "\npending\n")
    meta = TestClient(web_app).get("/api/meta")
    assert meta.status_code == 200 and "pending_brain" not in meta.json()
    assert len(admin_client.get("/api/admin/inbox").json()["files"]) == 1


def test_role_sampling_keeps_integer_top_k_and_rejects_non_numbers(admin_client, pristine_config):
    models = admin_client.get("/api/admin/roles").json()["models"]
    saved = admin_client.put("/api/admin/roles", json={"models": models | {"main": models["main"] | {"sampling": {"top_k": 40, "temperature": 0.7}}}})
    assert saved.status_code == 200
    top_k = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))["models"]["main"]["sampling"]["top_k"]
    assert type(top_k) is int and type(load_config().models["main"].sampling["top_k"]) is int
    for bad in ({"temperature": True}, {"temperature": "0.7"}, {"top_k": 40.5}, {"top_k": 40.0}, {"temperature": float("nan")}, {"top_p": float("inf")}):
        # json.dumps writes NaN/Infinity tokens, which the server's JSON parser accepts.
        body = json.dumps({"models": models | {"main": models["main"] | {"sampling": bad}}})
        rejected = admin_client.put("/api/admin/roles", content=body, headers={"Content-Type": "application/json"})
        assert rejected.status_code == 400, bad
    assert load_config().models["main"].sampling == {"top_k": 40, "temperature": 0.7}


def test_a_page_saves_its_channel_and_its_section_in_one_write(admin_client, pristine_config):
    before = admin_client.get("/api/admin/roles").json()
    web = before["channels"]["web"] | {"main": {"role": "fast", "effort": "low"}}
    section = admin_client.get("/api/admin/config").json()["web"] | {"title": "Renamed"}
    saved = admin_client.put("/api/admin/config", json={"web": section, "channels": {"web": web}})
    assert saved.status_code == 200 and saved.json()["web"]["title"] == "Renamed"
    after = admin_client.get("/api/admin/roles").json()
    assert after["channels"]["web"]["main"] == {"role": "fast", "effort": "low"}
    assert {k: v for k, v in after["channels"].items() if k != "web"} == {k: v for k, v in before["channels"].items() if k != "web"}
    # A refused channel leaves the section of the same save unwritten.
    refused = admin_client.put("/api/admin/config", json={"web": section | {"title": "Again"}, "channels": {"web": web | {"main": {"role": "nope", "effort": "low"}}}})
    assert refused.status_code == 400 and load_config().web.title == "Renamed"
    assert admin_client.put("/api/admin/config", json={"channels": {"fax": web}}).status_code == 400
    models = before["models"] | {"spare": {"model": "spare-1", "sampling": None}}
    assert admin_client.put("/api/admin/config", json={"models": models}).status_code == 200
    assert load_config().models["spare"].model == "spare-1"


def test_voice_working_webhook_is_shown_masked_and_saved(admin_client, pristine_config):
    hook = {"url": "http://ha.test/working", "headers": {"Authorization": "Bearer secret"}, "body": {"state": "{{message}}"}}
    voice = {"enabled": True, "host": "127.0.0.1", "port": 8645, "api_key": "k", "wait_seconds": 12, "openers": ["Sure."], "working": hook}
    saved = admin_client.put("/api/admin/config", json={"voice": voice})
    assert saved.status_code == 200, saved.text
    view = saved.json()["voice"]
    assert view["working"]["url"] == hook["url"] and "secret" not in json.dumps(view)
    assert load_config().voice.working.headers == hook["headers"]
    # The mask keeps the stored header; a save without the hook removes it.
    assert admin_client.put("/api/admin/config", json={"voice": view}).status_code == 200
    assert load_config().voice.working.headers == hook["headers"]
    assert admin_client.put("/api/admin/config", json={"voice": view | {"working": None}}).status_code == 200
    assert load_config().voice.working is None


def test_telegram_has_no_stale_topic_setting_and_ignores_a_leftover_one(admin_client, pristine_config):
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    raw["telegram"]["stale_topic_days"] = 7
    CONFIG_PATH.write_text(json.dumps(raw), encoding="utf-8")
    assert not hasattr(load_config().telegram, "stale_topic_days")
    view = admin_client.get("/api/admin/config").json()["telegram"]
    assert view["enabled"] is True and "stale_topic_days" not in view
    assert admin_client.put("/api/admin/config", json={"telegram": view}).status_code == 200
    assert "stale_topic_days" not in json.loads(CONFIG_PATH.read_text(encoding="utf-8"))["telegram"]


def test_reflection_run_needs_the_loop(admin_client):
    assert admin_client.get("/api/admin/reflection").json() == {"running": False}
    assert admin_client.post("/api/admin/reflection/run").status_code == 409


def _seed_conversation(user_id: str, turns: list[tuple[str, str | None, list[str]]], source: str = "web") -> tuple[str, list[int]]:
    """Seeds a conversation with (user_text, assistant_msg_id, side_effect_tools) turns. Returns (cid, user_seqs)."""
    cid = str(uuid.uuid4())
    db.create_conversation(cid, source, user_id, turns[0][0][:120], "m")
    for text, msg_id, tools in turns:
        db.append_event(cid, {"type": "user", "text": text, "images": [], "files": [], "at": time.time()})
        for name in tools:
            db.append_event(cid, {"type": "tool_use", "agent": None, "id": uuid.uuid4().hex[:8], "name": name, "input": {}})
        if msg_id is not None:
            db.append_event(cid, {"type": "text", "agent": None, "text": f"reply to {text}", "msg_id": msg_id})
        db.append_event(cid, {"type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "", "duration_ms": 1, "num_turns": 1, "interrupted": False})
    user_seqs = [seq for seq, ev in db.conversation_events_with_seq(cid) if ev["type"] == "user"]
    return cid, user_seqs


def test_rewind_conversation_any_turn_and_rejections(admin):
    cid, seqs = _seed_conversation(admin.id, [
        ("first", "msg-1", []),
        ("second", "msg-2", ["Bash"]),
        ("third", "msg-3", ["Edit"]),
    ])
    orig_session = db.get_conversation(cid)["session_id"]

    # Non-user seq and unknown seq fail loudly.
    with pytest.raises(ValueError, match="not a user message"):
        runtime.rewind_conversation(cid, seqs[0] + 1)
    with pytest.raises(KeyError):
        runtime.rewind_conversation(cid, 9999)

    # Rewind to turn 2 discards turns 2 and 3 and sets resume_at to turn 1's msg_id.
    rewound = runtime.rewind_conversation(cid, seqs[1])
    assert rewound.from_seq == seqs[1] and rewound.user_event["text"] == "second" and not rewound.is_first_turn
    assert "turns did" in rewound.note and "Bash" in rewound.note and "Edit" in rewound.note
    conv = db.get_conversation(cid)
    assert conv["session_id"] == orig_session and conv["resume_at"] == "msg-1"
    assert [ev["type"] for ev in db.conversation_events(cid)] == ["user", "text", "result"]

    # Rewind to turn 1 rotates session_id and clears resume_at.
    rewound1 = runtime.rewind_conversation(cid, seqs[0])
    assert rewound1.is_first_turn and rewound1.note == ""
    conv1 = db.get_conversation(cid)
    assert conv1["session_id"] != orig_session and conv1["resume_at"] is None
    assert db.conversation_events(cid) == []

    # An earlier turn without any answer stays, in a fresh CLI session that is told what it asked.
    cid2, seqs2 = _seed_conversation(admin.id, [("first", None, []), ("second", "msg-2", [])])
    session2 = db.get_conversation(cid2)["session_id"]
    rewound2 = runtime.rewind_conversation(cid2, seqs2[1])
    assert rewound2.unanswered == "first" and not rewound2.is_first_turn
    conv2 = db.get_conversation(cid2)
    assert conv2["session_id"] != session2 and conv2["resume_at"] is None
    assert [ev["type"] for ev in db.conversation_events(cid2)] == ["user", "result"]


def test_retry_command_supports_new_text_and_preserves_attachments(admin):
    cid, _ = _seed_conversation(admin.id, [("old prompt", "msg-1", [])])
    uploads = runtime.ensure_conv_dirs(cid) / "uploads"
    (uploads / "pic.png").write_bytes(b"PNGDATA")
    (uploads / "doc.txt").write_text("hello", encoding="utf-8")
    # Replace the seeded user event with one carrying an image and a file.
    db.delete_events_from(cid, 1)
    db.append_event(cid, {
        "type": "user",
        "text": "old prompt",
        "images": ["pic.png"],
        "files": [{"name": "notes.txt", "stored": "doc.txt"}],
        "at": time.time(),
    })
    db.append_event(cid, {"type": "text", "agent": None, "text": "ans", "msg_id": "msg-1"})

    res = asyncio.run(commands.execute_command(
        load_config(),
        "retry",
        '"edited prompt"',
        source="web",
        chat_key=f"web:{admin.id}",
        active_conversation_id=cid,
        actor=users.actor_for_user(admin),
    ))
    assert res.ok and res.turn is not None
    assert res.turn.undone and res.turn.edited
    assert res.turn.user_event["text"] == "edited prompt"
    assert res.turn.user_event["images"] == ["pic.png"]
    assert res.turn.user_event["files"] == [{"name": "notes.txt", "stored": "doc.txt"}]
    assert len(res.turn.images) == 1 and res.turn.images[0]["media_type"] == "image/png"
    assert "edited prompt" in res.turn.prompt and "notes.txt" in res.turn.prompt
    assert db.get_conversation(cid)["title"] == "edited prompt"


def test_web_edit_endpoint_rewinds_streams_and_enforces_auth(admin, member, admin_client, member_client, unlinked_client, monkeypatch):
    cid, seqs = _seed_conversation(admin.id, [
        ("turn one", "msg-1", []),
        ("turn two", "msg-2", ["Bash"]),
    ])

    # Conversation GET returns seq on every event.
    fetched = admin_client.get(f"/api/conversations/{cid}").json()
    assert [ev["seq"] for ev in fetched["events"]] == list(range(1, len(fetched["events"]) + 1))

    # Auth and validation rejections.
    assert unlinked_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[0], "message": "x"}).status_code == 403
    assert member_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[0], "message": "x"}).status_code == 404
    assert admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[0], "message": "   "}).status_code == 400
    assert admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[0] + 1, "message": "x"}).status_code == 400
    assert admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": 999, "message": "x"}).status_code == 404

    captured: list[dict] = []

    async def fake_start_or_steer(cfg, conversation_id, *, source, actor, own_chat, prompt, images, user_event, model, effort, title=None):
        after = db.event_count(conversation_id)
        db.append_event(conversation_id, user_event)
        db.append_event(conversation_id, {"type": "text", "agent": None, "text": f"new reply to {prompt}", "msg_id": "msg-new"})
        db.append_event(conversation_id, {"type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "", "duration_ms": 1, "num_turns": 1, "interrupted": False})
        captured.append({"prompt": prompt, "images": images, "user_event": user_event})
        return runtime.Started(conversation_id, after, False, {}, "m", "high")

    monkeypatch.setattr(web_app_mod, "start_or_steer", fake_start_or_steer)

    # Edit turn 2 -> keeps turn 1, emits side-effect notice and new events with seq.
    resp = admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[1], "message": "turn two fixed"})
    assert resp.status_code == 200
    frames = [json.loads(line.removeprefix("data: ")) for line in resp.text.splitlines() if line.startswith("data: ")]
    types_seen = [f["type"] for f in frames]
    assert types_seen == ["notice", "conversation", "user", "text", "result"]
    assert "Bash" in frames[0]["text"]
    assert frames[2]["text"] == "turn two fixed" and frames[2]["seq"] == seqs[1]
    assert db.get_conversation(cid)["title"] == "turn one"

    # Edit turn 1 -> updates conversation title and drops turn 2.
    resp1 = admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[0], "message": "brand new first"})
    assert resp1.status_code == 200
    assert db.get_conversation(cid)["title"] == "brand new first"
    stored_users = [ev["text"] for ev in db.conversation_events(cid) if ev["type"] == "user"]
    assert stored_users == ["brand new first"]


def test_web_edit_stops_running_turn_first(admin, admin_client, monkeypatch):
    cid, seqs = _seed_conversation(admin.id, [("first", "msg-1", [])])
    stopped = []

    async def fake_stop_and_wait(conversation_id: str) -> None:
        stopped.append(conversation_id)
        runtime.RUNS.pop(conversation_id, None)

    async def fake_start_or_steer(cfg, conversation_id, *, source, actor, own_chat, prompt, images, user_event, model, effort, title=None):
        after = db.event_count(conversation_id)
        db.append_event(conversation_id, user_event)
        db.append_event(conversation_id, {"type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "", "duration_ms": 1, "num_turns": 1, "interrupted": False})
        return runtime.Started(conversation_id, after, False, {}, "m", "high")

    runtime.RUNS[cid] = types.SimpleNamespace(turn=types.SimpleNamespace(channel="web", finished=False))
    monkeypatch.setattr(web_app_mod, "stop_and_wait", fake_stop_and_wait)
    monkeypatch.setattr(web_app_mod, "start_or_steer", fake_start_or_steer)

    resp = admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[0], "message": "fixed while running"})
    assert resp.status_code == 200 and stopped == [cid]
    assert [ev["text"] for ev in db.conversation_events(cid) if ev["type"] == "user"] == ["fixed while running"]


def test_telegram_edited_message_rewinds_and_reruns(admin, monkeypatch):
    cfg = load_config()
    cfg_with_tg = types.SimpleNamespace(
        **{
            **cfg.__dict__,
            "telegram": types.SimpleNamespace(bot_token="123456:TESTTOKEN", home_channel=111, topics=False),
            "decision": None,
            # No decision model, so no channel option asks one.
            "channels": {name: dataclasses.replace(ch, efforts=None) for name, ch in cfg.channels.items()},
        }
    )
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg_with_tg)
    _, dp = tg_bot.build_telegram_bot(cfg_with_tg)

    cid = str(uuid.uuid4())
    db.create_conversation(cid, "telegram", admin.id, "orig tg", "m")
    db.append_event(cid, {"type": "user", "text": "orig tg", "images": [], "files": [], "at": time.time(), "tg_message_id": 501})
    db.append_event(cid, {"type": "text", "agent": None, "text": "ans 1", "msg_id": "tg-msg-1"})
    db.append_event(cid, {"type": "user", "text": "second tg", "images": [], "files": [], "at": time.time(), "tg_message_id": 502})
    db.append_event(cid, {"type": "text", "agent": None, "text": "ans 2", "msg_id": "tg-msg-2"})
    db.add_telegram_message("111", 501, cid)
    db.add_telegram_message("111", 502, cid)

    delivered: list[dict] = []

    async def fake_start_or_steer(cur_cfg, conversation_id, *, source, actor, own_chat, prompt, images, user_event, model, effort, title=None):
        after = db.event_count(conversation_id)
        db.append_event(conversation_id, user_event)
        return runtime.Started(conversation_id, after, False, {}, "m", "high")

    async def fake_deliver(bot, cur_cfg, chat_id, topic_id, started, *, reply_to, session_number, new_session, switched_session):
        delivered.append({"reply_to": reply_to, "switched_session": switched_session, "cid": started.conversation_id})

    monkeypatch.setattr(tg_bot, "start_or_steer", fake_start_or_steer)
    monkeypatch.setattr(tg_bot, "deliver_turn_to_chat", fake_deliver)

    edited_handler = dp.edited_message.handlers[0].callback
    msg = types.SimpleNamespace(
        message_id=501,
        text="edited tg",
        caption=None,
        from_user=types.SimpleNamespace(id=int(admin.telegram_id)),
        chat=types.SimpleNamespace(id=111, type="private"),
        is_topic_message=False,
        message_thread_id=None,
        quote=None,
        reply_to_message=None,
        voice=None,
        audio=None,
    )
    asyncio.run(edited_handler(msg))

    assert len(delivered) == 1 and delivered[0] == {"reply_to": 501, "switched_session": True, "cid": cid}
    assert db.get_conversation(cid)["title"] == "edited tg"
    events = db.conversation_events(cid)
    assert len(events) == 1 and events[0]["text"] == "edited tg" and events[0]["tg_message_id"] == 501

    # Editing again with identical text is ignored.
    asyncio.run(edited_handler(msg))
    assert len(delivered) == 1

    # Editing an untracked message id is ignored.
    msg.message_id = 999
    msg.text = "something else"
    asyncio.run(edited_handler(msg))
    assert len(delivered) == 1


def test_web_edit_answers_409_when_another_turn_started_after_the_stop(admin, admin_client, monkeypatch):
    cid, seqs = _seed_conversation(admin.id, [("first", "msg-1", [])])

    async def fake_stop_and_wait(conversation_id: str) -> None:
        # A concurrent edit registered its run between this stop and the rewind.
        runtime.RUNS[conversation_id] = types.SimpleNamespace(turn=types.SimpleNamespace(finished=False))

    monkeypatch.setattr(web_app_mod, "stop_and_wait", fake_stop_and_wait)
    resp = admin_client.post(f"/api/conversations/{cid}/edit", json={"seq": seqs[0], "message": "late edit"})
    assert resp.status_code == 409
    assert [ev["text"] for ev in db.conversation_events(cid) if ev["type"] == "user"] == ["first"]


def test_admin_status_names_a_running_workflow_and_counts_its_agents(admin, admin_client):
    def task(phase: str, *, name: str | None = None, agents: list[dict] | None = None) -> dict:
        return {
            "type": "task", "phase": phase, "task_id": "k1", "task_type": "local_workflow" if phase == "started" else None,
            "tool_use_id": "w1", "description": "Review every prompt", "status": "running", "last_tool": None,
            "summary": None, "workflow_name": name, "workflow": agents,
        }

    def agent(index: int, state: str) -> dict:
        return {"index": index, "label": f"review:{index}", "state": state, "tool": None}

    turn = types.SimpleNamespace(
        channel="telegram", actor=users.Actor(admin.id, admin.name, True, None),
        profile=types.SimpleNamespace(model="m", effort="low"), started_at=time.time(),
        interrupting=False, finished=False, failed=None,
    )
    run = types.SimpleNamespace(turn=turn, stop_requested=False, active_tasks={})
    conversation_id = str(uuid.uuid4())
    runtime.RUNS[conversation_id] = run
    try:
        runtime._update_active_tasks(run.active_tasks, task("started", name="prompt-doctor"))
        runtime._update_active_tasks(run.active_tasks, task("progress", agents=[agent(1, "running"), agent(2, "queued")]))
        # Only the agents that changed come again.
        runtime._update_active_tasks(run.active_tasks, task("progress", agents=[agent(1, "failed"), agent(3, "done")]))
        turns = admin_client.get("/api/admin/status").json()["running_turns"]
    finally:
        del runtime.RUNS[conversation_id]
    (active,) = next(t for t in turns if t["conversation_id"] == conversation_id)["active_tasks"]
    assert (active["kind"], active["workflow_name"]) == ("workflow", "prompt-doctor")
    assert active["agents"] == {"running": 0, "queued": 1, "done": 1, "failed": 1}
