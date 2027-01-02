import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from pris.channels import cron as cron_channel
from pris.channels.web.auth import require_admin
from pris.channels.web.pages import page
from pris.core import (
    brain, bridge, db, decision, doctor, reflection_evals, restart, runtime, skill_evals, skills, status, tool_pins, users, websessions,
)
from pris.core.config import (
    BRAIN_ARCHIVE_DIR,
    BRAIN_DIR,
    CONVERSATIONS_DIR,
    CHANNELS,
    EFFORTS,
    REFLECT_OPTIONS,
    REQUIRED_ROLES,
    VOICE_OPTIONS,
    ChannelConfig,
    Config,
    delete_env_var,
    fetch_models,
    list_env_masked,
    load_config,
    load_prompt,
    masked_config_view,
    set_env_var,
    update_config_sections,
    update_models_and_channels,
)
from pris.core.users import User

STATIC_ADMIN = Path(__file__).parent / "static" / "admin"

class UserCreateIn(BaseModel):
    name: str
    is_admin: bool
    telegram_id: str | None


class UserUpdateIn(BaseModel):
    name: str
    is_admin: bool


class TelegramIn(BaseModel):
    telegram_id: str | None


class RolesIn(BaseModel):
    # Plain dicts so values reach config validation unchanged (no float coercion of top_k or bools).
    models: dict


class ChannelsIn(BaseModel):
    channels: dict


class ContentIn(BaseModel):
    content: str


class InboxPathsIn(BaseModel):
    paths: list[str]


class InboxFileIn(BaseModel):
    path: str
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
    skills: list[str] = []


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
    skills: list[str] | None = None


class SkillEnabledIn(BaseModel):
    enabled: bool


class EnvValueIn(BaseModel):
    value: str



class DoctorFindingPatchIn(BaseModel):
    status: str | None = None
    note: str | None = None
    suppress: bool | None = None


class DoctorBulkIn(BaseModel):
    finding_ids: list[str]
    status: str
    suppress: bool | None = None


class DoctorApplyIn(BaseModel):
    finding_ids: list[str] | None = None


log = logging.getLogger("pris.web.admin")
_doctor_audit_cid: str | None = None
_doctor_tasks: set[asyncio.Task] = set()


def _active_doctor_audit() -> str | None:
    global _doctor_audit_cid
    if _doctor_audit_cid is not None and not runtime.is_running(_doctor_audit_cid):
        _doctor_audit_cid = None
    return _doctor_audit_cid


async def _watch_doctor_batch(run_id: str, batch_id: str, started: runtime.Started, result_path: Path) -> None:
    try:
        out = await runtime.collect_turn_output(started)
        results = None
        if result_path.is_file():
            try:
                raw = json.loads(result_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("results"), dict):
                    results = raw["results"]
            except json.JSONDecodeError:
                log.warning("Doctor batch %s wrote malformed result json at %s", batch_id, result_path)
        if out.error is not None:
            doctor.finish_batch(run_id, batch_id, status="failed", error=out.error, results=results)
        elif out.interrupted:
            doctor.finish_batch(run_id, batch_id, status="interrupted", error="turn interrupted", results=results)
        else:
            doctor.finish_batch(run_id, batch_id, status="done", error=None, results=results)
    except Exception as exc:
        log.exception("Doctor batch watcher failed for %s/%s", run_id, batch_id)
        try:
            doctor.finish_batch(run_id, batch_id, status="failed", error=str(exc))
        except Exception:
            log.exception("Failed to mark doctor batch %s/%s failed", run_id, batch_id)


def _key_detail(err: KeyError) -> str:
    return err.args[0] if len(err.args) == 1 and isinstance(err.args[0], str) else str(err)


def _cron_job_view(row: dict, running: bool) -> dict:
    owner_id = row["owner_user_id"]
    return {**row, "running": running, "owner_name": None if owner_id is None else users.display_name(owner_id)}


def _user_view(user: User, last_activity: dict[str, float]) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "telegram_id": user.telegram_id,
        "is_admin": user.is_admin,
        "profile_path": user.profile_path,
        "created_at": user.created_at,
        "linked_at": user.linked_at,
        # A user with no conversation yet has no entry.
        "last_activity_at": last_activity[user.id] if user.id in last_activity else None,
    }


def _channel_view(name: str, ch: ChannelConfig) -> dict:
    view = {
        "main": {"role": ch.main.role, "effort": ch.main.effort},
        "subagent": {"role": ch.subagent.role, "effort": ch.subagent.effort},
        "efforts": None if ch.efforts is None else list(ch.efforts),
        "hide_tools": list(ch.hide_tools),
        "hide_skills": list(ch.hide_skills),
        "tools_on_demand": ch.tools_on_demand,
    }
    if name == "voice":
        view |= {
            "new_probability": ch.new_probability,
            "opener": None if ch.opener is None else {
                "silent_below_seconds": ch.opener.silent_below_seconds,
                "wait_up_to_seconds": ch.opener.wait_up_to_seconds,
                "long_openers": [{"up_to_seconds": o.up_to_seconds, "text": o.text} for o in ch.opener.long_openers],
                "delay_message": ch.opener.delay_message,
            },
            "follow_up_probability": ch.follow_up_probability,
        }
    if name == "reflect":
        view |= {"close_topic_probability": ch.close_topic_probability}
    return view


def _roles_view(cfg: Config) -> dict:
    """Models by role and what each channel does with them, as #models and the channel pages edit them."""
    return {
        "required_roles": list(REQUIRED_ROLES),
        "efforts": list(EFFORTS),
        "channel_names": list(CHANNELS),
        "voice_options": list(VOICE_OPTIONS),
        "reflect_options": list(REFLECT_OPTIONS),
        # Every channel option asks the decision model: without it the options cannot be switched on.
        "decision_on": cfg.decision is not None,
        "models": {name: {"model": role.model, "sampling": role.sampling} for name, role in cfg.models.items()},
        "channels": {name: _channel_view(name, cfg.channels[name]) for name in CHANNELS},
        # channel -> {tool: why it is in the prompt}, for the channels chosen for so far.
        "pinned_tools": tool_pins.load(),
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


def _skill_view(item: dict, origins: dict[str, dict]) -> dict:
    """SkillView: a brain.list_skills or brain.get_skill item plus its origin (None for a skill never committed)."""
    name = item["name"]
    return {**item, "origin": origins[name] if name in origins else None}


def _skill_detail(name: str) -> dict:
    """SkillView plus content of one skill. ValueError on a bad name, KeyError on an unknown skill."""
    return _skill_view(brain.get_skill(name, db.skill_usage()), skills.origins())


def install_admin_routes(app: FastAPI) -> None:
    """Installs the /admin static shell and /api/admin/* endpoints."""
    status.install_log_buffer()

    @app.get("/admin")
    def admin_index() -> HTMLResponse:
        return page(STATIC_ADMIN / "index.html")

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
            "chat_overrides": db.list_chat_overrides(),
            "recent_errors": status.LOG_BUFFER.recent_errors(secrets=cfg.secret_values()),
        }

    @app.get("/api/admin/usage")
    def admin_usage(days: int = 7, admin: User = Depends(require_admin)) -> dict:
        if days < 1 or days > 365:
            raise HTTPException(400, "days must be between 1 and 365")
        return db.usage_report(days)

    @app.get("/api/admin/browser")
    def admin_browser(admin: User = Depends(require_admin)) -> dict:
        browser = load_config().browser
        if browser is None:
            return {"configured": False}
        return {"configured": True, "url": browser.novnc_url, "password": browser.vnc_password}

    @app.post("/api/admin/restart", status_code=202)
    async def admin_restart(admin: User = Depends(require_admin)) -> dict:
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
    async def admin_cancel_restart(admin: User = Depends(require_admin)) -> dict:
        try:
            cancelled = restart.cancel_request()
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e
        if not cancelled:
            raise HTTPException(404, "no pending restart")
        return {"cancelled": True}

    @app.get("/api/admin/reflection")
    def admin_reflection(admin: User = Depends(require_admin)) -> dict:
        return {"running": cron_channel.is_reflection_running()}

    @app.post("/api/admin/reflection/run", status_code=202)
    async def admin_reflection_run(admin: User = Depends(require_admin)) -> dict:
        try:
            cron_channel.start_reflection_now()
        except (RuntimeError, FileExistsError) as e:
            raise HTTPException(409, str(e)) from e
        return {"status": "started"}

    @app.get("/api/admin/reflection/evals")
    def admin_reflection_evals(admin: User = Depends(require_admin)) -> dict:
        return {
            "cases": reflection_evals.list_cases(),
            "runs": db.list_reflection_eval_runs(None, 30),
            "reflections": db.list_conversations(20, source="reflect"),
        }

    @app.post("/api/admin/reflection/evals/seed", status_code=201)
    def admin_reflection_evals_seed(body: dict[str, Any] = Body(...), admin: User = Depends(require_admin)) -> dict:
        """body: {name, conversation_id} of a reflection run; the case gets that night's views rebuilt now."""
        cfg = load_config()
        conversation_id = body["conversation_id"]
        conv = db.get_conversation(conversation_id)
        if conv is None or conv["source"] != "reflect":
            raise HTTPException(400, f"{conversation_id} is not a reflection run")
        # A night that offered no topics wrote no topics.md.
        offered_path = CONVERSATIONS_DIR / conversation_id / "work" / "topics.md"
        offered = [] if not offered_path.is_file() else reflection_evals.topic_headers(offered_path.read_text(encoding="utf-8"))
        transcripts, topics = cron_channel.reflection_views(cfg, conversation_id, offered)
        try:
            case = reflection_evals.seed_case(body["name"], conversation_id, transcripts, topics)
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"name": case.name}

    @app.put("/api/admin/reflection/evals/{name}")
    def admin_reflection_evals_save(name: str, body: dict[str, Any] = Body(...), admin: User = Depends(require_admin)) -> dict:
        try:
            reflection_evals.save_case(name, body)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"name": name}

    @app.post("/api/admin/reflection/evals/{name}/run", status_code=202)
    def admin_reflection_evals_run(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            reflection_evals.load_case(name)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"run": db.queue_reflection_eval(name, admin.id)}

    @app.post("/api/admin/turns/{conversation_id}/stop")
    async def admin_stop_turn(conversation_id: str, admin: User = Depends(require_admin)) -> dict:
        if not await runtime.stop_turn(conversation_id):
            raise HTTPException(409, "turn is not running")
        return {"stopped": True, "conversation_id": conversation_id}

    @app.post("/api/admin/turns/{conversation_id}/tasks/{task_id}/stop")
    async def admin_stop_task(conversation_id: str, task_id: str, admin: User = Depends(require_admin)) -> dict:
        if not await runtime.stop_task(conversation_id, task_id):
            raise HTTPException(409, "task is not running")
        return {"stopped": True, "task_id": task_id}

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


    @app.get("/api/admin/user-names")
    def admin_user_names(admin: User = Depends(require_admin)) -> dict:
        return {"users": [{"id": u.id, "name": u.name} for u in users.list_users()]}

    @app.get("/api/admin/users")
    def admin_users(admin: User = Depends(require_admin)) -> dict:
        last_activity = db.last_activity_by_user()
        return {"users": [_user_view(u, last_activity) for u in users.list_users()]}

    @app.post("/api/admin/users", status_code=201)
    def admin_create_user(body: UserCreateIn, admin: User = Depends(require_admin)) -> dict:
        try:
            user = users.create_user(body.name, is_admin=body.is_admin, telegram_id=body.telegram_id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except FileExistsError as e:
            raise HTTPException(409, str(e)) from e
        return _user_view(user, db.last_activity_by_user())

    @app.get("/api/admin/users/{user_id}")
    def admin_get_user(user_id: str, admin: User = Depends(require_admin)) -> dict:
        try:
            user = users.get_user(user_id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        return _user_view(user, db.last_activity_by_user())

    @app.put("/api/admin/users/{user_id}")
    def admin_update_user(
        user_id: str,
        body: UserUpdateIn,
        admin: User = Depends(require_admin),
    ) -> dict:
        try:
            # The admin guards run first, so a rejected update leaves no rename behind.
            user = users.set_admin(user_id, body.is_admin, acting_user_id=admin.id)
            # The name is always sent; only a changed one is a rename.
            if body.name != user.name:
                user = users.rename_user(user_id, body.name)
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
        admin: User = Depends(require_admin),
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

    @app.delete("/api/admin/users/{user_id}")
    def admin_delete_user(user_id: str, admin: User = Depends(require_admin)) -> dict:
        try:
            users.delete_user(user_id, acting_user_id=admin.id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"deleted": user_id}

    def _profile_user(user_id: str) -> User:
        try:
            return users.get_user(user_id)
        except KeyError as e:
            raise HTTPException(404, "user not found") from e

    @app.get("/api/admin/users/{user_id}/profile")
    def admin_get_profile(user_id: str, admin: User = Depends(require_admin)) -> dict:
        user = _profile_user(user_id)
        path = BRAIN_DIR / user.profile_path
        # No file: a profile path set by hand, or a file somebody removed. The editor starts empty.
        return {"path": user.profile_path, "content": path.read_text(encoding="utf-8") if path.is_file() else ""}

    @app.put("/api/admin/users/{user_id}/profile")
    def admin_put_profile(
        user_id: str,
        body: ContentIn,
        admin: User = Depends(require_admin),
    ) -> dict:
        user = _profile_user(user_id)
        path = BRAIN_DIR / user.profile_path
        with brain.lock:
            path.parent.mkdir(exist_ok=True)
            path.write_text(body.content.replace("\r\n", "\n"), encoding="utf-8")
            committed = brain.commit_admin(BRAIN_DIR, f"update profile {user.name}", paths=(user.profile_path,))
        return {"path": user.profile_path, "commit": None if committed is None else committed.commit}

    @app.get("/api/admin/sessions")
    def admin_sessions(admin: User = Depends(require_admin)) -> dict:
        names = {u.id: u.name for u in users.list_users()}
        subscribed = db.push_session_ids()
        return {
            "sessions": [
                {
                    "id": s.id,
                    "display_name": s.display_name,
                    "user_id": s.user_id,
                    # user_id is None for a session that is not linked yet.
                    "user_name": None if s.user_id is None else names[s.user_id],
                    "created_at": s.created_at,
                    "last_seen_at": s.last_seen_at,
                    "notifications": s.id in subscribed,
                }
                for s in websessions.list_sessions()
            ]
        }

    @app.delete("/api/admin/sessions/{session_id}")
    def admin_delete_session(session_id: str, admin: User = Depends(require_admin)) -> dict:
        try:
            websessions.delete_session(session_id)
        except KeyError as e:
            raise HTTPException(404, "session not found") from e
        return {"deleted": session_id}

    @app.get("/api/admin/roles")
    def admin_roles(admin: User = Depends(require_admin)) -> dict:
        return _roles_view(load_config())

    @app.put("/api/admin/roles")
    def admin_update_roles(body: RolesIn, admin: User = Depends(require_admin)) -> dict:
        try:
            cfg = update_models_and_channels(models=body.models, channels=None)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return _roles_view(cfg)

    @app.put("/api/admin/channels")
    def admin_update_channels(body: ChannelsIn, admin: User = Depends(require_admin)) -> dict:
        try:
            cfg = update_models_and_channels(models=None, channels=body.channels)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return _roles_view(cfg)

    def _history_paths(kind: str, name: str) -> tuple[str, ...]:
        # The client names a page and a file; the path inside the brain is derived here.
        # A profile is named by its user's id.
        if kind == "profile":
            return (_profile_user(name).profile_path,)
        try:
            return brain.history_paths(kind, name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.get("/api/admin/file-history")
    def admin_file_history(kind: str, name: str, admin: User = Depends(require_admin)) -> dict:
        return {"entries": [asdict(c) for c in brain.file_history(BRAIN_DIR, _history_paths(kind, name))]}

    @app.get("/api/admin/file-history/{sha}")
    def admin_file_change(sha: str, kind: str, name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return brain.file_change(BRAIN_DIR, _history_paths(kind, name), sha)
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
        try:
            committed = brain.reset_prompt_override(name)
            prompt = brain.get_prompt(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except (KeyError, FileNotFoundError) as e:
            detail = _key_detail(e) if isinstance(e, KeyError) else str(e)
            raise HTTPException(404, detail) from e
        return {"prompt": prompt, "commit": None if committed is None else committed.commit}

    @app.put("/api/admin/prompts/{name}/{kind}")
    def admin_save_prompt_addition(name: str, kind: str, body: ContentIn, admin: User = Depends(require_admin)) -> dict:
        try:
            committed = brain.save_prompt_addition(name, kind, body.content)
            prompt = brain.get_prompt(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {"prompt": prompt, "commit": None if committed is None else committed.commit}

    @app.delete("/api/admin/prompts/{name}/{kind}")
    def admin_delete_prompt_addition(name: str, kind: str, admin: User = Depends(require_admin)) -> dict:
        try:
            committed = brain.delete_prompt_addition(name, kind)
            prompt = brain.get_prompt(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except (KeyError, FileNotFoundError) as e:
            detail = _key_detail(e) if isinstance(e, KeyError) else str(e)
            raise HTTPException(404, detail) from e
        return {"prompt": prompt, "commit": None if committed is None else committed.commit}

    @app.post("/api/admin/prompts/{name}/command/run")
    def admin_run_prompt_command(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return {"output": brain.prompt_command_output(name)}
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(502, str(e)) from e

    @app.get("/api/admin/persona/{name}")
    def admin_get_persona(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return brain.get_persona_file(name)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.put("/api/admin/persona/{name}")
    def admin_save_persona(name: str, body: ContentIn, admin: User = Depends(require_admin)) -> dict:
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
            "events": [ev | {"seq": seq} for seq, ev in db.conversation_events_with_seq(conversation_id)],
            "running": runtime.is_running(conversation_id),
        }
        return Response(json.dumps(body), media_type="application/json")

    @app.get("/api/admin/history/{conversation_id}/prompt/{seq}")
    def admin_history_prompt(conversation_id: str, seq: int, admin: User = Depends(require_admin)) -> Response:
        if db.get_conversation(conversation_id) is None:
            raise HTTPException(404, "conversation not found")
        try:
            body = runtime.full_prompt(conversation_id, seq)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return Response(json.dumps(body), media_type="application/json")

    @app.get("/api/admin/cron")
    async def admin_cron_list(admin: User = Depends(require_admin)) -> dict:
        cfg = load_config()
        running_ids = cron_channel.running_job_ids()
        return {
            "enabled": cfg.cron_enabled,
            "scheduler_running": cron_channel.is_scheduler_running(),
            "default_model": cfg.models[cfg.channels["cron"].main.role].model,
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
            skills.require_job_skills(body.skills)
            job = db.add_cron_job(
                name=body.name.strip(),
                kind=body.kind,
                prompt=body.prompt,
                deliver_chat_id=target,
                schedule_expr=body.schedule_expr if body.schedule_expr else None,
                run_at=body.run_at if body.run_at else None,
                model=body.model,
                owner_user_id=owner_id,
                skills=body.skills,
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
            if body.skills is not None:
                skills.require_job_skills(body.skills)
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
                skills=body.skills,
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

    @app.get("/api/admin/inbox")
    def admin_inbox(admin: User = Depends(require_admin)) -> dict:
        return {"files": brain.pending(BRAIN_DIR)}

    @app.get("/api/admin/inbox/file")
    def admin_inbox_file(path: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return brain.pending_file(BRAIN_DIR, path)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.put("/api/admin/inbox/file")
    def admin_inbox_approve_edited(body: InboxFileIn, admin: User = Depends(require_admin)) -> dict:
        try:
            committed = brain.approve_edited(BRAIN_DIR, body.path, body.content)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        skills.sync_workspace_skills()
        return {"commit": committed.commit, "files": list(committed.files)}

    @app.post("/api/admin/inbox/commit")
    def admin_inbox_commit(body: InboxPathsIn, admin: User = Depends(require_admin)) -> dict:
        try:
            committed = brain.approve(BRAIN_DIR, body.paths)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"commit": committed.commit, "files": list(committed.files)}

    @app.post("/api/admin/inbox/discard")
    def admin_inbox_discard(body: InboxPathsIn, admin: User = Depends(require_admin)) -> dict:
        try:
            patch_path = brain.discard(BRAIN_DIR, body.paths, BRAIN_ARCHIVE_DIR)
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        skills.sync_workspace_skills()
        return {"discarded": body.paths, "archive": str(patch_path)}

    @app.get("/api/admin/doctor")
    def admin_doctor_list(admin: User = Depends(require_admin)) -> dict:
        runs = doctor.list_runs()
        reconciled = False
        for summary in runs:
            if any(b["status"] == "running" for b in summary["batches"]):
                doctor.reconcile_run(summary["id"], is_running_fn=runtime.is_running)
                reconciled = True
        if reconciled:
            runs = doctor.list_runs()
        return {
            "runs": runs,
            "suppressions_count": len(doctor.load_suppressions()),
            "audit_running": _active_doctor_audit(),
        }

    @app.get("/api/admin/doctor/runs/{run_id}")
    def admin_doctor_run_detail(run_id: str, admin: User = Depends(require_admin)) -> dict:
        try:
            run = doctor.reconcile_run(run_id, is_running_fn=runtime.is_running)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        return {
            "run": run,
            "counts": doctor.count_findings(run["findings"]),
            "suppressions_count": len(doctor.load_suppressions()),
            "audit_running": _active_doctor_audit(),
        }

    @app.patch("/api/admin/doctor/runs/{run_id}/findings/{finding_id}")
    def admin_doctor_patch_finding(
        run_id: str,
        finding_id: str,
        body: DoctorFindingPatchIn,
        admin: User = Depends(require_admin),
    ) -> dict:
        try:
            return doctor.update_finding(
                run_id,
                finding_id,
                status=body.status,
                note=body.note,
                suppress=body.suppress,
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.post("/api/admin/doctor/runs/{run_id}/findings/bulk")
    def admin_doctor_bulk_findings(
        run_id: str,
        body: DoctorBulkIn,
        admin: User = Depends(require_admin),
    ) -> dict:
        try:
            return doctor.bulk_update_findings(run_id, body.finding_ids, status=body.status, suppress=body.suppress)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.post("/api/admin/doctor/runs/{run_id}/apply", status_code=202)
    async def admin_doctor_apply(
        run_id: str,
        body: DoctorApplyIn = Body(default_factory=DoctorApplyIn),
        admin: User = Depends(require_admin),
    ) -> dict:
        try:
            doctor.reconcile_run(run_id, is_running_fn=runtime.is_running)
            conversation_id = str(uuid.uuid4())
            batch, selected = doctor.start_batch(run_id, body.finding_ids, conversation_id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

        conv_dir = runtime.ensure_conv_dirs(conversation_id)
        batch_path = conv_dir / "work" / "doctor-batch.json"
        result_path = conv_dir / "work" / "doctor-batch-result.json"
        try:
            cfg = load_config()
            run_data = doctor.load_run(run_id)
            prompt = doctor.format_batch_prompt(run_data, batch, selected, batch_path, result_path)
            actor = users.actor_for_user(admin)
            effort = await decision.turn_effort(cfg, "web", conversation_id, prompt, model=None, effort=None)
            started = await runtime.start_or_steer(
                cfg,
                conversation_id,
                source="web",
                actor=actor,
                prompt=prompt,
                images=[],
                user_event={
                    "type": "user",
                    "text": f"Doctor apply ({len(selected)} findings)",
                    "images": [],
                    "files": [],
                    "at": time.time(),
                },
                model=None,
                effort=effort,
                title=f"Doctor apply ({len(selected)} findings)",
            )
        except Exception as e:
            doctor.finish_batch(run_id, batch["id"], status="failed", error=str(e))
            raise HTTPException(500, f"failed to start doctor apply batch: {e}") from e

        task = asyncio.create_task(_watch_doctor_batch(run_id, batch["id"], started, result_path))
        _doctor_tasks.add(task)
        task.add_done_callback(_doctor_tasks.discard)
        refreshed = doctor.load_run(run_id)
        return {
            "batch": batch,
            "conversation_id": conversation_id,
            "counts": doctor.count_findings(refreshed["findings"]),
        }

    @app.post("/api/admin/doctor/run", status_code=202)
    async def admin_doctor_run_audit(admin: User = Depends(require_admin)) -> dict:
        global _doctor_audit_cid
        if _active_doctor_audit() is not None:
            raise HTTPException(409, "prompt doctor audit is already running")
        cfg = load_config()
        conversation_id = str(uuid.uuid4())
        prompt = load_prompt("doctor-run")
        actor = users.actor_for_user(admin)
        effort = await decision.turn_effort(cfg, "web", conversation_id, prompt, model=None, effort=None)
        await runtime.start_or_steer(
            cfg,
            conversation_id,
            source="web",
            actor=actor,
            prompt=prompt,
            images=[],
            user_event={"type": "user", "text": "Run prompt doctor audit", "images": [], "files": [], "at": time.time()},
            model=None,
            effort=effort,
            title="Prompt doctor",
        )
        _doctor_audit_cid = conversation_id
        return {"status": "started", "conversation_id": conversation_id}

    @app.get("/api/admin/doctor/context")
    def admin_doctor_context(file: str, line: int | None = None, admin: User = Depends(require_admin)) -> dict:
        try:
            return doctor.read_file_context(file, line)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/admin/doctor/suppressions")
    def admin_doctor_suppressions(admin: User = Depends(require_admin)) -> dict:
        return {"suppressions": doctor.load_suppressions()}

    @app.delete("/api/admin/doctor/suppressions/{fingerprint}")
    def admin_doctor_delete_suppression(fingerprint: str, admin: User = Depends(require_admin)) -> dict:
        try:
            removed = doctor.remove_suppression(fingerprint)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if not removed:
            raise HTTPException(404, f"unknown suppression: {fingerprint}")
        return {"removed": fingerprint}

    @app.get("/api/admin/skills")
    def admin_skills(admin: User = Depends(require_admin)) -> dict:
        origins = skills.origins()
        return {"skills": [_skill_view(item, origins) for item in brain.list_skills(db.skill_usage())]}

    @app.get("/api/admin/skills/{name}")
    def admin_get_skill(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            return _skill_detail(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e

    @app.put("/api/admin/skills/{name}")
    def admin_save_skill(name: str, body: ContentIn, admin: User = Depends(require_admin)) -> dict:
        try:
            committed = brain.save_skill(name, body.content)
            skill = _skill_detail(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        # Saving a shipped skill creates its override, which the workspace link must point to.
        skills.sync_workspace_skills()
        return {"skill": skill, "commit": None if committed is None else committed.commit}

    @app.delete("/api/admin/skills/{name}")
    def admin_reset_skill(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            committed = brain.reset_skill_override(name)
            skills.sync_workspace_skills()
            skill = _skill_detail(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except (KeyError, FileNotFoundError) as e:
            detail = _key_detail(e) if isinstance(e, KeyError) else str(e)
            raise HTTPException(404, detail) from e
        return {"skill": skill, "commit": None if committed is None else committed.commit}

    @app.get("/api/admin/skill-evals")
    def admin_skill_eval_runs(admin: User = Depends(require_admin)) -> dict:
        return {"runs": db.list_skill_eval_runs()}

    @app.get("/api/admin/skills/{name}/evals")
    def admin_skill_evals(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            brain.get_skill(name, {})
            path = skill_evals.evals_path(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, _key_detail(e)) from e
        cases, cases_error = None, None
        if path.is_file():
            try:
                cases = [asdict(c) for c in skill_evals.load_cases(name)]
            except ValueError as e:
                cases_error = str(e)
        return {"path": str(path), "cases": cases, "cases_error": cases_error, "runs": db.list_skill_eval_runs(name)}

    @app.post("/api/admin/skills/{name}/evals/run", status_code=202)
    def admin_skill_evals_run(name: str, admin: User = Depends(require_admin)) -> dict:
        try:
            skill_evals.require_runnable(name)
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e)) from e
        return {"run": db.queue_skill_eval(name, "admin", admin.id)}

    @app.post("/api/admin/skills/{name}/enabled")
    def admin_set_skill_enabled(name: str, body: SkillEnabledIn, admin: User = Depends(require_admin)) -> dict:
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

    # Device sign-ins of the decision model in progress: login id -> (device code, monotonic expiry).
    decision_logins: dict[str, tuple[str, float]] = {}

    def _prune_decision_logins() -> None:
        now = time.monotonic()
        for expired_id in [k for k, (_, exp) in decision_logins.items() if exp <= now]:
            del decision_logins[expired_id]

    @app.post("/api/admin/decision/login")
    async def admin_decision_login(admin: User = Depends(require_admin)) -> dict:
        _prune_decision_logins()
        dec = load_config().decision
        if dec is None or dec.refresh is None:
            raise HTTPException(400, "the decision model has no refresh settings to sign in with")
        login = await decision.start_login(dec)
        login_id = uuid.uuid4().hex
        decision_logins[login_id] = (login.pop("device_code"), time.monotonic() + login["expires_in"])
        return {"id": login_id} | login

    @app.post("/api/admin/decision/login/{login_id}/poll")
    async def admin_decision_login_poll(login_id: str, admin: User = Depends(require_admin)) -> dict:
        _prune_decision_logins()
        if login_id not in decision_logins:
            raise HTTPException(404, "unknown sign-in")
        dec = load_config().decision
        if dec is None or dec.refresh is None:
            del decision_logins[login_id]
            raise HTTPException(400, "the decision model has no refresh settings to sign in with")
        # Taken out across the await so a concurrent prune cannot remove it underneath; put back while pending.
        device_code, expiry = decision_logins.pop(login_id)
        try:
            poll_status = await decision.poll_login(dec, device_code)
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from e
        if poll_status != "approved":
            decision_logins[login_id] = (device_code, expiry)
        return {"approved": poll_status == "approved", "slow_down": poll_status == "slow_down"}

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

    @app.get("/api/admin/bridge")
    def admin_bridge(admin: User = Depends(require_admin)) -> dict:
        cfg = load_config()
        return {
            # The bridge section is optional; requests made while it was on stay listed.
            "helpers": [] if cfg.bridge is None else bridge.helpers(cfg),
            "requests": [
                {key: row[key] for key in ("id", "helper", "conversation_id", "action", "parameters", "reason", "status",
                                           "created_at", "decided_via", "summary")}
                | {"requester": users.display_name(row["requester_user_id"]), "owner": users.display_name(row["owner_user_id"]),
                   "open": row["status"] in bridge.OPEN}
                for row in db.list_bridge_requests()
            ],
        }

    @app.post("/api/admin/bridge/requests/{request_id}/cancel")
    async def admin_cancel_bridge_request(request_id: str, admin: User = Depends(require_admin)) -> dict:
        row = db.get_bridge_request(request_id)
        if row is None:
            raise HTTPException(404, "request not found")
        if not bridge.cancel(request_id, "cancelled by an admin"):
            raise HTTPException(409, "the request is closed")
        runtime.notify_conversation(row["conversation_id"])
        return {"cancelled": True, "id": request_id}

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
