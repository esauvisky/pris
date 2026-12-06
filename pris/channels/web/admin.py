import json
import os
import re
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

from pris.channels import cron as cron_channel
from pris.channels.web.auth import require_admin, require_permission, set_admin_cookie
from pris.core import brain, db, permissions, restart, runtime, skills, status, users, websessions
from pris.core.brain import BrainRevertError
from pris.core.config import (
    AGENT_NAMES,
    BRAIN_DIR,
    EFFORTS,
    Config,
    delete_env_var,
    fetch_models,
    list_env_masked,
    load_config,
    masked_config_view,
    set_env_var,
    update_agents,
    update_config_sections,
)
from pris.core.users import User

STATIC_ADMIN = Path(__file__).parent / "static" / "admin"

_MEMORY_ROOT_FILES = ("MEMORY.md", "USER.md")
_MEMORY_FILE_RE = re.compile(r"memory/[A-Za-z0-9][A-Za-z0-9._-]*\.md")


def _memory_path(name: str) -> Path:
    if name not in _MEMORY_ROOT_FILES and _MEMORY_FILE_RE.fullmatch(name) is None:
        raise HTTPException(400, f"invalid memory file name: {name!r}")
    path = BRAIN_DIR / name
    if path.is_symlink():
        raise HTTPException(400, f"memory file is a symlink: {name}")
    if not path.resolve().is_relative_to(BRAIN_DIR.resolve()):
        raise HTTPException(400, f"memory path escapes the brain: {name}")
    return path


def _memory_entry(path: Path) -> dict:
    st = path.stat()
    return {"name": path.relative_to(BRAIN_DIR).as_posix(), "size": st.st_size, "mtime": st.st_mtime}


class UserCreateIn(BaseModel):
    name: str
    preset: str
    telegram_id: str | None


class UserUpdateIn(BaseModel):
    name: str
    # Checked by permissions.validate and permissions.validate_skills, which name the problem in a 400.
    permissions: dict[str, Any]
    skills: Any


class TelegramIn(BaseModel):
    telegram_id: str | None


class PasswordIn(BaseModel):
    password: str


class SubagentIn(BaseModel):
    model: str
    effort: str


class AgentProfileIn(BaseModel):
    model: str
    effort: str
    subagent: SubagentIn


class AgentsIn(BaseModel):
    agents: dict[str, AgentProfileIn]


class ContentIn(BaseModel):
    content: str


class CronCreateIn(BaseModel):
    name: str
    kind: str
    prompt: str
    schedule_expr: str | None = None
    run_at: str | None = None
    deliver_chat_id: str | None = None
    model: str | None = None
    owner_user_id: str | None = None


class CronUpdateIn(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    kind: str | None = None
    schedule_expr: str | None = None
    run_at: str | None = None
    prompt: str | None = None
    deliver_chat_id: str | None = None
    model: str | None = None
    owner_user_id: str | None = None


class SkillEnabledIn(BaseModel):
    enabled: bool


class EnvValueIn(BaseModel):
    value: str


class ApprovalDecideIn(BaseModel):
    approve: bool


def _key_detail(err: KeyError) -> str:
    return err.args[0] if len(err.args) == 1 and isinstance(err.args[0], str) else str(err)


def _cron_job_view(row: dict, running: bool) -> dict:
    owner_id = row["owner_user_id"]
    return {**row, "running": running, "owner_name": None if owner_id is None else users.display_name(owner_id)}


def _user_view(user: User, last_activity: dict[str, float]) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "kind": user.kind,
        "label": users.BUILTIN_LABELS[user.id] if user.kind == "builtin" else user.name,
        "telegram_id": user.telegram_id,
        "has_password": user.password_hash is not None,
        "permissions": user.permissions,
        "skills": user.skills,
        "profile_path": user.profile_path,
        "created_at": user.created_at,
        "linked_at": user.linked_at,
        # A user with no conversation yet has no entry.
        "last_activity_at": last_activity[user.id] if user.id in last_activity else None,
    }


def _require_brain_edit(admin: User, rel_path: str) -> None:
    """The check a turn's brain edits get, applied to an admin panel save of rel_path."""
    key = permissions.brain_path_permission(rel_path, admin.profile_path)
    # None: a path only the harness writes.
    if key is None:
        raise HTTPException(403, "this path is not editable")
    if not permissions.allows(admin.permissions, key):
        raise HTTPException(403, f"missing permission: {key}")


def _agents_view(cfg: Config) -> dict:
    return {
        "agent_names": list(AGENT_NAMES),
        "efforts": list(EFFORTS),
        "agents": {
            name: {
                "model": cfg.agents[name].model,
                "effort": cfg.agents[name].effort,
                "subagent": {
                    "model": cfg.agents[name].subagent.model,
                    "effort": cfg.agents[name].subagent.effort,
                },
            }
            for name in AGENT_NAMES
        },
    }


def _config_view(cfg: Config) -> dict:
    view = masked_config_view(cfg)
    states_by_name = {entry["name"]: entry for entry in status.get_mcp_states(cfg)}
    mcp_view: dict[str, dict] = {}
    for name, masked_spec in view["mcp_servers"].items():
        st = states_by_name[name]
        mcp_view[name] = {
            "spec": masked_spec,
            "state": st["state"],
            "error": st["error"],
            "checked_at": st["checked_at"],
        }
    view["mcp_servers"] = mcp_view
    return view


def _skill_view(item: dict, origin: dict | None, has_proposal: bool) -> dict:
    """SkillView: a brain.list_skills or brain.get_skill item plus its tier, origin and has_proposal."""
    return {**item, "tier": skills.tier(item["name"]), "origin": origin, "has_proposal": has_proposal}


def _skill_detail(name: str) -> dict:
    """SkillView plus content of one skill. ValueError on a bad name, KeyError on an unknown skill."""
    return _skill_view(brain.get_skill(name, db.skill_usage()), skills.origin(name), name in skills.proposal_names())


def install_admin_routes(app: FastAPI) -> None:
    """Installs the /admin static shell and /api/admin/* endpoints."""
    status.install_log_buffer()

    @app.get("/admin")
    def admin_index() -> FileResponse:
        return FileResponse(STATIC_ADMIN / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/admin/admin.css")
    def admin_stylesheet() -> FileResponse:
        return FileResponse(STATIC_ADMIN / "admin.css")

    @app.get("/admin/admin.js")
    def admin_script() -> FileResponse:
        return FileResponse(STATIC_ADMIN / "admin.js")

    @app.get("/api/admin/models")
    async def admin_models(admin: User = Depends(require_admin)) -> dict:
        try:
            models = await fetch_models(load_config())
        except httpx.HTTPError as e:
            raise HTTPException(502, f"failed to fetch models from proxy: {e}") from e
        return {"models": models}

    @app.get("/api/admin/status")
    async def admin_status(admin: User = Depends(require_admin)) -> dict:
        cfg = load_config()
        return {
            "started_at": status.STARTED_AT,
            "running_commit": restart.running_commit(),
            "restart": restart.status_view(),
            "channels": status.get_channel_states(cfg),
            "mcp_servers": status.get_mcp_states(cfg),
            "running_turns": runtime.list_running_turns(),
            "pending_questions": db.list_pending_questions(),
            "pending_approvals": [
                {
                    "id": row["id"],
                    "conversation_id": row["conversation_id"],
                    "user_id": row["user_id"],
                    "user_name": users.display_name(row["user_id"]),
                    "summary": row["summary"],
                    "amount": row["amount"],
                    "created_at": row["created_at"],
                }
                for row in db.list_pending_purchase_approvals()
            ],
            "chat_overrides": db.list_chat_overrides(),
            "recent_errors": status.LOG_BUFFER.recent_errors(secrets=cfg.secret_values()),
        }

    @app.get("/api/admin/usage")
    def admin_usage(days: int = 7, admin: User = Depends(require_admin)) -> dict:
        if days < 1 or days > 365:
            raise HTTPException(400, "days must be between 1 and 365")
        return db.usage_report(days)

    @app.get("/api/admin/browser")
    def admin_browser(admin: User = Depends(require_permission("logged_in_browser"))) -> dict:
        browser = load_config().browser
        if browser is None:
            return {"configured": False}
        return {"configured": True, "url": browser.novnc_url, "password": browser.vnc_password}

    @app.get("/api/admin/memory")
    def admin_memory_list(admin: User = Depends(require_admin)) -> dict:
        files = [BRAIN_DIR / n for n in _MEMORY_ROOT_FILES if (BRAIN_DIR / n).is_file()]
        files += sorted((BRAIN_DIR / "memory").glob("*.md"), key=lambda p: p.name)
        return {"files": [_memory_entry(p) for p in files]}

    @app.get("/api/admin/memory/{name:path}")
    def admin_memory_get(name: str, admin: User = Depends(require_admin)) -> dict:
        path = _memory_path(name)
        if not path.is_file():
            raise HTTPException(404, f"memory file not found: {name}")
        return {"name": name, "content": path.read_text(encoding="utf-8")}

    @app.put("/api/admin/memory/{name:path}")
    def admin_memory_put(name: str, body: ContentIn, admin: User = Depends(require_admin)) -> dict:
        _require_brain_edit(admin, name)
        path = _memory_path(name)
        with brain.lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".part")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(body.content)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except BaseException:
                os.unlink(tmp)
                raise
            committed = brain.commit_admin(BRAIN_DIR, f"update {name}", paths=(name,))
            size = path.stat().st_size
        return {"name": name, "size": size, "commit": None if committed is None else committed.commit}

    @app.delete("/api/admin/memory/{name:path}", status_code=204)
    def admin_memory_delete(name: str, admin: User = Depends(require_admin)) -> Response:
        _require_brain_edit(admin, name)
        path = _memory_path(name)
        if name in _MEMORY_ROOT_FILES:
            raise HTTPException(400, f"{name} cannot be deleted")
        with brain.lock:
            if not path.is_file():
                raise HTTPException(404, f"memory file not found: {name}")
            path.unlink()
            brain.commit_admin(BRAIN_DIR, f"delete {name}", paths=(name,))
        return Response(status_code=204)

    @app.post("/api/admin/restart", status_code=202)
    async def admin_restart(admin: User = Depends(require_permission("restart"))) -> dict:
        try:
            restart.request_restart(requested_by=admin.name)
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        return {
            "status": "pending",
            "running_turns": len(runtime.list_running_turns()),
            "restart": restart.status_view(),
        }

    @app.delete("/api/admin/restart")
    async def admin_cancel_restart(admin: User = Depends(require_permission("restart"))) -> dict:
        try:
            cancelled = restart.cancel_request()
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e
        if not cancelled:
            raise HTTPException(404, "no pending restart")
        return {"cancelled": True}

    @app.post("/api/admin/reflection/run", status_code=202)
    async def admin_reflection_run(admin: User = Depends(require_admin)) -> dict:
        try:
            cron_channel.start_reflection_now()
        except (RuntimeError, FileExistsError) as e:
            raise HTTPException(409, str(e)) from e
        return {"status": "started"}

    @app.post("/api/admin/turns/{conversation_id}/stop")
    async def admin_stop_turn(conversation_id: str, admin: User = Depends(require_admin)) -> dict:
        if not await runtime.stop_turn(conversation_id):
            raise HTTPException(409, "turn is not running")
        return {"stopped": True, "conversation_id": conversation_id}

    @app.post("/api/admin/questions/{question_id}/cancel")
    async def admin_cancel_question(question_id: str, admin: User = Depends(require_admin)) -> dict:
        try:
            row = db.cancel_pending_question(question_id)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        runtime.notify_conversation(row["conversation_id"])
        return {"cancelled": True, "id": question_id, "conversation_id": row["conversation_id"]}

    @app.post("/api/admin/approvals/{approval_id}/decide")
    async def admin_decide_approval(
        approval_id: str,
        body: ApprovalDecideIn,
        admin: User = Depends(require_permission("manage_users")),
    ) -> dict:
        try:
            row = db.decide_purchase_approval(
                approval_id, "approved" if body.approve else "denied", admin.id, admin.name)
        except KeyError as e:
            raise HTTPException(404, "approval not found") from e
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        runtime.notify_conversation(row["conversation_id"])
        return {"id": row["id"], "status": row["status"], "decided_by": admin.name}

    @app.get("/api/admin/permissions")
    def admin_permissions(admin: User = Depends(require_admin)) -> dict:
        return permissions.catalog_view()

    @app.get("/api/admin/user-names")
    def admin_user_names(admin: User = Depends(require_admin)) -> dict:
        return {"users": [{"id": u.id, "name": u.name, "kind": u.kind} for u in users.list_users()]}

    @app.get("/api/admin/users")
    def admin_users(admin: User = Depends(require_permission("manage_users"))) -> dict:
        last_activity = db.last_activity_by_user()
        return {"users": [_user_view(u, last_activity) for u in users.list_users()]}

    @app.post("/api/admin/users", status_code=201)
    def admin_create_user(body: UserCreateIn, admin: User = Depends(require_permission("manage_users"))) -> dict:
        try:
            user = users.create_user(body.name, preset=body.preset, telegram_id=body.telegram_id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        return _user_view(user, db.last_activity_by_user())

    @app.get("/api/admin/users/{user_id}")
    def admin_get_user(user_id: str, admin: User = Depends(require_permission("manage_users"))) -> dict:
        try:
            user = users.get_user(user_id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        return _user_view(user, db.last_activity_by_user())

    @app.put("/api/admin/users/{user_id}")
    def admin_update_user(
        user_id: str,
        body: UserUpdateIn,
        admin: User = Depends(require_permission("manage_users")),
    ) -> dict:
        try:
            user = users.get_user(user_id)
            # Check permissions, skills and admin guards before renaming so a rejected update leaves nothing behind.
            perms = permissions.validate(body.permissions)
            skills = permissions.validate_skills(body.skills)
            if (
                user.kind == "account"
                and permissions.allows(user.permissions, "manage_users")
                and not permissions.allows(perms, "manage_users")
            ):
                if admin.id == user_id:
                    raise ValueError("cannot remove your own admin permissions")
                if not any(
                    u.kind == "account" and permissions.allows(u.permissions, "manage_users")
                    for u in users.list_users()
                    if u.id != user_id
                ):
                    raise ValueError("cannot remove the last admin")
            # The name is always sent; only a changed one is a rename.
            if body.name != user.name:
                users.rename_user(user_id, body.name)
            user = users.update_user(user_id, permissions=perms, skills=skills, acting_user_id=admin.id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        return _user_view(user, db.last_activity_by_user())

    @app.put("/api/admin/users/{user_id}/telegram")
    def admin_set_user_telegram(
        user_id: str,
        body: TelegramIn,
        admin: User = Depends(require_permission("manage_users")),
    ) -> dict:
        try:
            user = users.set_telegram_id(user_id, body.telegram_id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        return _user_view(user, db.last_activity_by_user())

    @app.post("/api/admin/users/{user_id}/password")
    def admin_set_user_password(
        user_id: str,
        body: PasswordIn,
        request: Request,
        response: Response,
        admin: User = Depends(require_permission("manage_users")),
    ) -> dict:
        try:
            users.set_password(user_id, body.password)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        # An admin changed their own password: the cookie carries its fingerprint and is signed again.
        if user_id == admin.id:
            set_admin_cookie(response, request, load_config(), users.get_user(user_id))
        return {"ok": True, "id": user_id, "has_password": True}

    @app.delete("/api/admin/users/{user_id}")
    def admin_delete_user(user_id: str, admin: User = Depends(require_permission("manage_users"))) -> dict:
        try:
            users.delete_user(user_id, acting_user_id=admin.id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"deleted": user_id}

    def _profile_user(user_id: str) -> User:
        try:
            user = users.get_user(user_id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        # Built-ins have no profile file.
        if user.profile_path is None:
            raise HTTPException(400, "a built-in user has no profile")
        return user

    @app.get("/api/admin/users/{user_id}/profile")
    def admin_get_profile(user_id: str, admin: User = Depends(require_permission("manage_users"))) -> dict:
        user = _profile_user(user_id)
        path = BRAIN_DIR / user.profile_path
        # No file: a profile path set by hand, or a file somebody removed. The editor starts empty.
        return {"path": user.profile_path, "content": path.read_text(encoding="utf-8") if path.is_file() else ""}

    @app.put("/api/admin/users/{user_id}/profile")
    def admin_put_profile(
        user_id: str,
        body: ContentIn,
        admin: User = Depends(require_permission("manage_users")),
    ) -> dict:
        user = _profile_user(user_id)
        _require_brain_edit(admin, user.profile_path)
        path = BRAIN_DIR / user.profile_path
        with brain.lock:
            path.parent.mkdir(exist_ok=True)
            path.write_text(body.content.replace("\r\n", "\n"), encoding="utf-8")
            committed = brain.commit_admin(BRAIN_DIR, f"update profile {user.name}", paths=(user.profile_path,))
        return {"path": user.profile_path, "commit": None if committed is None else committed.commit}

    @app.get("/api/admin/sessions")
    def admin_sessions(admin: User = Depends(require_permission("manage_users"))) -> dict:
        names = {u.id: u.name for u in users.list_users()}
        return {
            "sessions": [
                {
                    "id": s.id,
                    "display_name": s.display_name,
                    "user_id": s.user_id,
                    # user_id is None for an unlinked guest session.
                    "user_name": None if s.user_id is None else names[s.user_id],
                    "created_at": s.created_at,
                    "last_seen_at": s.last_seen_at,
                }
                for s in websessions.list_sessions()
            ]
        }

    @app.delete("/api/admin/sessions/{session_id}")
    def admin_delete_session(session_id: str, admin: User = Depends(require_permission("manage_users"))) -> dict:
        try:
            websessions.delete_session(session_id)
        except KeyError as e:
            raise HTTPException(404, "session not found") from e
        return {"deleted": session_id}

    @app.get("/api/admin/agents")
    def admin_agents(admin: User = Depends(require_admin)) -> dict:
        return _agents_view(load_config())

    @app.put("/api/admin/agents")
    def admin_update_agents(body: AgentsIn, admin: User = Depends(require_admin)) -> dict:
        try:
            cfg = update_agents({name: profile.model_dump() for name, profile in body.agents.items()})
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return _agents_view(cfg)

    def _history_paths(kind: str, name: str, admin: User) -> tuple[str, ...]:
        # The client names a page and a file; the path inside the brain is derived here.
        if kind == "memory":
            _memory_path(name)
            return (name,)
        # A profile is named by its user's id. It belongs to the Users page, which needs manage_users.
        if kind == "profile":
            if not permissions.allows(admin.permissions, "manage_users"):
                raise HTTPException(403, "missing permission: manage_users")
            return (_profile_user(name).profile_path,)
        try:
            return brain.history_paths(kind, name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.get("/api/admin/file-history")
    def admin_file_history(kind: str, name: str, admin: User = Depends(require_admin)) -> dict:
        return {"entries": [asdict(c) for c in brain.file_history(BRAIN_DIR, _history_paths(kind, name, admin))]}

    @app.get("/api/admin/file-history/{sha}")
    def admin_file_change(sha: str, kind: str, name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return brain.file_change(BRAIN_DIR, _history_paths(kind, name, admin), sha)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, f"unknown commit: {_key_detail(e)}") from e

    @app.get("/api/admin/prompts")
    def admin_prompts(admin: User = Depends(require_admin)) -> dict:
        return {
            "prompts": brain.list_prompts(),
            "persona": brain.list_persona_files(),
        }

    @app.get("/api/admin/prompts/{name}")
    def admin_get_prompt(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return brain.get_prompt(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.put("/api/admin/prompts/{name}")
    def admin_save_prompt(name: str, body: ContentIn, admin: User = Depends(require_admin)) -> dict:
        _require_brain_edit(admin, f"prompts/{name}.md")
        try:
            committed = brain.save_prompt_override(name, body.content)
            prompt = brain.get_prompt(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {"prompt": prompt, "commit": None if committed is None else committed.commit}

    @app.delete("/api/admin/prompts/{name}")
    def admin_reset_prompt(name: str, admin: User = Depends(require_admin)) -> dict:
        _require_brain_edit(admin, f"prompts/{name}.md")
        try:
            committed = brain.reset_prompt_override(name)
            prompt = brain.get_prompt(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except (KeyError, FileNotFoundError) as e:
            detail = _key_detail(e) if isinstance(e, KeyError) else str(e)
            raise HTTPException(404, detail) from e
        return {"prompt": prompt, "commit": None if committed is None else committed.commit}

    @app.get("/api/admin/persona/{name}")
    def admin_get_persona(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return brain.get_persona_file(name)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.put("/api/admin/persona/{name}")
    def admin_save_persona(name: str, body: ContentIn, admin: User = Depends(require_admin)) -> dict:
        _require_brain_edit(admin, name)
        try:
            committed = brain.save_persona_file(name, body.content)
            persona = brain.get_persona_file(name)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"persona": persona, "commit": None if committed is None else committed.commit}

    @app.get("/api/admin/history")
    def admin_history(
        source: str | None = None,
        user: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
        admin: User = Depends(require_admin),
    ) -> dict:
        if limit < 1 or offset < 0:
            raise HTTPException(400, "invalid limit or offset")
        # Empty query params from UI filter controls mean unfiltered.
        source_filter = source if source else None
        user_filter = user if user else None
        query = q.strip() if q is not None else ""
        facets = db.list_conversation_facets()
        if query:
            rows = db.search_conversations(query, source=source_filter, user_id=user_filter, limit=limit)
        else:
            rows = [
                row | {"snippet": None}
                for row in db.list_conversations(limit=limit, source=source_filter, user_id=user_filter, offset=offset)
            ]
        return {
            "sources": facets["sources"],
            # A stored user id is a users.id, a system id, or an id nobody has any more: display_name covers all.
            "users": [{"id": user_id, "name": users.display_name(user_id)} for user_id in facets["users"]],
            "conversations": [
                {**row, "user_name": users.display_name(row["user_id"]), "running": runtime.is_running(row["id"])}
                for row in rows
            ],
        }

    @app.get("/api/admin/history/{conversation_id}")
    def admin_history_detail(conversation_id: str, admin: User = Depends(require_admin)) -> Response:
        conv = db.get_conversation(conversation_id)
        if conv is None:
            raise HTTPException(404, "conversation not found")
        # json.dumps escapes lone surrogates (tool output can carry one); FastAPI's UTF-8 serializer raises on them.
        body = {
            "conversation": conv | {"user_name": users.display_name(conv["user_id"])},
            "events": db.conversation_events(conversation_id),
            "running": runtime.is_running(conversation_id),
        }
        return Response(json.dumps(body), media_type="application/json")

    @app.get("/api/admin/cron")
    async def admin_cron_list(admin: User = Depends(require_admin)) -> dict:
        cfg = load_config()
        running_ids = cron_channel.running_job_ids()
        return {
            "enabled": cfg.cron_enabled,
            "scheduler_running": cron_channel.is_scheduler_running(),
            "default_model": cfg.agents["cron"].model,
            "default_target": None if cfg.telegram is None else cfg.telegram.home_channel,
            "jobs": [_cron_job_view(row, row["id"] in running_ids) for row in db.list_cron_jobs()],
        }

    @app.post("/api/admin/cron", status_code=201)
    def admin_cron_create(body: CronCreateIn, admin: User = Depends(require_admin)) -> dict:
        if not body.name.strip():
            raise HTTPException(400, "name must not be empty")
        if not body.prompt.strip():
            raise HTTPException(400, "prompt must not be empty")
        # No owner in the body: the job belongs to the admin who creates it.
        owner_id = admin.id if body.owner_user_id is None else body.owner_user_id
        try:
            users.get_user(owner_id)
        except KeyError as e:
            raise HTTPException(400, f"unknown owner: {owner_id}") from e
        try:
            # Blank form fields mean unset (use default target / unused schedule field).
            raw_target = body.deliver_chat_id if body.deliver_chat_id else None
            target = users.resolve_cron_deliver_target(load_config(), raw_target)
            job = db.add_cron_job(
                name=body.name.strip(),
                kind=body.kind,
                prompt=body.prompt,
                deliver_chat_id=target,
                schedule_expr=body.schedule_expr if body.schedule_expr else None,
                run_at=body.run_at if body.run_at else None,
                model=body.model,
                owner_user_id=owner_id,
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return _cron_job_view(job, False)

    @app.put("/api/admin/cron/{job_id}")
    async def admin_cron_update(job_id: str, body: CronUpdateIn, admin: User = Depends(require_admin)) -> dict:
        name = None
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise HTTPException(400, "name must not be empty")
        if body.prompt is not None and not body.prompt.strip():
            raise HTTPException(400, "prompt must not be empty")
        # None leaves the owner unchanged and "" clears it; any other value has to be a user.
        if body.owner_user_id is not None and body.owner_user_id != "":
            try:
                users.get_user(body.owner_user_id)
            except KeyError as e:
                raise HTTPException(400, f"unknown owner: {body.owner_user_id}") from e
        try:
            target = None
            if body.deliver_chat_id is not None:
                # Empty string resets to default target (home_channel); None leaves existing target unchanged.
                raw_target = body.deliver_chat_id if body.deliver_chat_id else None
                target = users.resolve_cron_deliver_target(load_config(), raw_target)
            job = db.update_cron_job(
                job_id,
                name=name,
                enabled=body.enabled,
                kind=body.kind,
                schedule_expr=body.schedule_expr,
                run_at=body.run_at,
                prompt=body.prompt,
                deliver_chat_id=target,
                model=body.model,
                owner_user_id=body.owner_user_id,
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if job is None:
            raise HTTPException(404, "cron job not found")
        return _cron_job_view(job, job["id"] in cron_channel.running_job_ids())

    @app.post("/api/admin/cron/{job_id}/run", status_code=202)
    async def admin_cron_run(job_id: str, admin: User = Depends(require_admin)) -> dict:
        try:
            cron_channel.run_job_now(job_id)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except (RuntimeError, FileExistsError) as e:
            raise HTTPException(409, str(e)) from e
        return {"status": "started", "job_id": job_id}

    @app.delete("/api/admin/cron/{job_id}")
    def admin_cron_delete(job_id: str, admin: User = Depends(require_admin)) -> dict:
        if not db.delete_cron_job(job_id):
            raise HTTPException(404, "cron job not found")
        return {"deleted": job_id}

    @app.get("/api/admin/brain/commits")
    def admin_brain_commits(
        limit: int = 50,
        offset: int = 0,
        admin: User = Depends(require_admin),
    ) -> dict:
        if limit < 1 or offset < 0:
            raise HTTPException(400, "invalid limit or offset")
        entries = brain.log_commits(BRAIN_DIR, limit=limit, offset=offset)
        return {
            "commits": [
                {
                    "commit": entry.commit,
                    "short": entry.short,
                    "subject": entry.subject,
                    "timestamp": entry.timestamp,
                    "files": list(entry.files),
                }
                for entry in entries
            ]
        }

    @app.get("/api/admin/brain/commits/{sha}")
    def admin_brain_commit(sha: str, admin: User = Depends(require_admin)) -> dict:
        try:
            detail = brain.show_commit(BRAIN_DIR, sha)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {
            "commit": detail.commit,
            "short": detail.short,
            "subject": detail.subject,
            "timestamp": detail.timestamp,
            "files": list(detail.files),
            "diff": detail.diff,
        }

    @app.post("/api/admin/brain/commits/{sha}/revert")
    def admin_brain_revert(sha: str, admin: User = Depends(require_admin)) -> dict:
        try:
            detail = brain.show_commit(BRAIN_DIR, sha)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        # Reverting a commit writes every file it touched.
        for rel_path in detail.files:
            _require_brain_edit(admin, rel_path)
        try:
            reverted = brain.revert_commits(BRAIN_DIR, [detail.commit], prefix="admin")
        except BrainRevertError as e:
            raise HTTPException(409, str(e)) from e
        return {
            "reverted": detail.commit,
            "commit": None if reverted is None else reverted.commit,
            "files": [] if reverted is None else list(reverted.files),
            "diff": "" if reverted is None else reverted.diff,
        }

    @app.get("/api/admin/skills")
    def admin_skills(admin: User = Depends(require_admin)) -> dict:
        origins = skills.origins()
        proposals = skills.proposal_names()
        return {
            "skills": [
                # A skill that was never committed has no origin.
                _skill_view(item, origins[item["name"]] if item["name"] in origins else None, item["name"] in proposals)
                for item in brain.list_skills(db.skill_usage())
            ],
            "archived": skills.archived_names(),
        }

    @app.get("/api/admin/skills/{name}")
    def admin_get_skill(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return _skill_detail(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.post("/api/admin/skills/{name}/approve")
    def admin_approve_skill(name: str, admin: User = Depends(require_permission("edit_skills"))) -> dict:
        try:
            committed = skills.approve(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {"skill": _skill_detail(name), "commit": committed.commit}

    @app.post("/api/admin/skills/{name}/archive")
    def admin_archive_skill(name: str, admin: User = Depends(require_permission("edit_skills"))) -> dict:
        try:
            committed = skills.archive(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        return {"archived": name, "commit": committed.commit}

    @app.get("/api/admin/skills/{name}/proposal")
    def admin_get_proposal(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return skills.get_proposal(name)
        except KeyError as e:
            raise HTTPException(404, f"no proposal for skill: {_key_detail(e)}") from e

    @app.post("/api/admin/skills/{name}/proposal/accept")
    def admin_accept_proposal(name: str, admin: User = Depends(require_permission("edit_skills"))) -> dict:
        try:
            committed = skills.accept_proposal(name)
        except KeyError as e:
            raise HTTPException(404, f"no proposal for skill: {_key_detail(e)}") from e
        return {"skill": _skill_detail(name), "commit": committed.commit}

    @app.post("/api/admin/skills/{name}/proposal/discard")
    def admin_discard_proposal(name: str, admin: User = Depends(require_permission("edit_skills"))) -> dict:
        try:
            committed = skills.discard_proposal(name)
        except KeyError as e:
            raise HTTPException(404, f"no proposal for skill: {_key_detail(e)}") from e
        return {"discarded": name, "commit": committed.commit}

    @app.put("/api/admin/skills/{name}")
    def admin_save_skill(name: str, body: ContentIn, admin: User = Depends(require_admin)) -> dict:
        _require_brain_edit(admin, f"skills/{name}/SKILL.md")
        try:
            committed = brain.save_skill(name, body.content)
            skill = _skill_detail(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {"skill": skill, "commit": None if committed is None else committed.commit}

    @app.post("/api/admin/skills/{name}/enabled")
    def admin_set_skill_enabled(name: str, body: SkillEnabledIn, admin: User = Depends(require_admin)) -> dict:
        _require_brain_edit(admin, f"skills/{name}/SKILL.md")
        try:
            committed = brain.set_skill_enabled(name, body.enabled)
            skill = _skill_detail(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {"skill": skill, "commit": None if committed is None else committed.commit}

    @app.get("/api/admin/config")
    def admin_config(admin: User = Depends(require_admin)) -> dict:
        return _config_view(load_config())

    @app.put("/api/admin/config")
    def admin_update_config(patch: dict[str, Any] = Body(...), admin: User = Depends(require_admin)) -> dict:
        # A hook runs as its user, so the user has to exist when the hook is saved. Only a well-formed
        # enabled webhook patch is read here: update_config_sections rejects every other shape and
        # drops the section when enabled is false.
        if (
            "webhook" in patch
            and isinstance(patch["webhook"], dict)
            and not ("enabled" in patch["webhook"] and not patch["webhook"]["enabled"])
            and "hooks" in patch["webhook"]
        ):
            hooks = patch["webhook"]["hooks"]
            if isinstance(hooks, dict):
                for name, hook in hooks.items():
                    if isinstance(hook, dict) and "user" in hook:
                        if not isinstance(hook["user"], str) or users.user_by_name(hook["user"]) is None:
                            raise HTTPException(400, f"webhook.hooks.{name}.user {hook['user']!r} is not a user")
        try:
            cfg = update_config_sections(patch)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return _config_view(cfg)

    @app.get("/api/admin/env")
    def admin_env_list(admin: User = Depends(require_admin)) -> dict:
        return {"entries": list_env_masked()}

    @app.put("/api/admin/env/{key}")
    def admin_env_set(key: str, body: EnvValueIn, admin: User = Depends(require_admin)) -> dict:
        try:
            return set_env_var(key, body.value)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.delete("/api/admin/env/{key}")
    def admin_env_delete(key: str, admin: User = Depends(require_admin)) -> dict:
        try:
            delete_env_var(key)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {"deleted": key}

    @app.get("/api/admin/logs")
    def admin_logs(
        level: str = "INFO",
        after: int = 0,
        limit: int = 500,
        admin: User = Depends(require_admin),
    ) -> dict:
        if limit < 1 or after < 0:
            raise HTTPException(400, "invalid after or limit")
        cfg = load_config()
        try:
            entries, last_seq = status.LOG_BUFFER.entries(
                min_level=level,
                after=after,
                limit=limit,
                secrets=cfg.secret_values(),
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"level": level.upper(), "last_seq": last_seq, "entries": entries}

    @app.get("/api/admin/logs/stream")
    def admin_logs_stream(
        level: str = "INFO",
        after: int = 0,
        admin: User = Depends(require_admin),
    ) -> StreamingResponse:
        if after < 0:
            raise HTTPException(400, "invalid after")
        if level.upper() not in status.LOG_LEVELS:
            raise HTTPException(400, f"unknown log level: {level!r}")

        async def frames():
            async for event in status.LOG_BUFFER.stream(min_level=level, after=after):
                yield f"data: {json.dumps(event)}\n\n"

        # X-Accel-Buffering keeps a reverse proxy from holding frames back.
        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
