import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db, skills as job_skills, users
from pris.core.config import Config, load_config, load_prompt


def register(mcp: MCPServer, cfg: Config, *, user_id: str, is_admin: bool) -> None:
    # An admin manages every job and may set a job's model; anybody else only the jobs they own.
    manage_all = is_admin
    # A system turn (a job with no owner, reflection, voice) is not a user: the jobs it creates have no owner.
    owner_id = None if user_id in users.SYSTEM_IDS else user_id

    def view(job: dict) -> dict:
        job_owner = job["owner_user_id"]
        return job | {"owner_name": None if job_owner is None else users.display_name(job_owner)}

    @mcp.tool(description=load_prompt("tool-cron_list"))
    def cron_list() -> str:
        jobs = db.list_cron_jobs(None if manage_all else user_id)
        return json.dumps([view(job) for job in jobs], ensure_ascii=False)

    @mcp.tool(description=load_prompt("tool-cron_add"))
    def cron_add(
        name: str,
        kind: str,
        prompt: str,
        schedule_expr: str | None = None,
        run_at: str | None = None,
        deliver_chat_id: str | None = None,
        model: str | None = None,
        skills: list[str] | None = None,
    ) -> str:
        if model is not None and not is_admin:
            raise ToolError("only an admin sets a job's model")
        current = load_config()
        # skills is optional by design: a job without skills runs its prompt alone.
        names = [] if skills is None else skills
        try:
            job_skills.require_job_skills(names)
            if owner_id is None:
                # A job with no owner keeps the earlier rule: the home channel unless a target is named.
                target = users.resolve_cron_deliver_target(current, deliver_chat_id)
            else:
                own_chat = users.get_user(owner_id).telegram_id
                if deliver_chat_id is None:
                    # No chat: an account that never linked Telegram.
                    if own_chat is None:
                        raise ToolError("the owner has no Telegram chat: name a deliver_chat_id (admins only)")
                    target = own_chat
                else:
                    target = users.resolve_cron_deliver_target(current, deliver_chat_id)
                    if target != own_chat and not manage_all:
                        raise ToolError("only an admin delivers to another chat")
            job = db.add_cron_job(
                name=name,
                kind=kind,
                prompt=prompt,
                deliver_chat_id=target,
                schedule_expr=schedule_expr,
                run_at=run_at,
                model=model,
                owner_user_id=owner_id,
                skills=names,
            )
        except ValueError as e:
            raise ToolError(f"invalid cron job: {e}") from e
        return json.dumps(view(job), ensure_ascii=False)

    @mcp.tool(description=load_prompt("tool-cron_update"))
    def cron_update(
        job_id: str,
        name: str | None = None,
        enabled: bool | None = None,
        kind: str | None = None,
        schedule_expr: str | None = None,
        run_at: str | None = None,
        prompt: str | None = None,
        deliver_chat_id: str | None = None,
        model: str | None = None,
        skills: list[str] | None = None,
    ) -> str:
        existing = db.get_cron_job(job_id)
        # Somebody else's job reads as missing, so its id confirms nothing.
        if existing is None or (not manage_all and existing["owner_user_id"] != user_id):
            raise ToolError(f"cron job not found: {job_id}")
        if model is not None and not is_admin:
            raise ToolError("only an admin sets a job's model")
        try:
            # An omitted field (None) leaves the stored value unchanged.
            if skills is not None:
                job_skills.require_job_skills(skills)
            target = None
            if deliver_chat_id is not None:
                target = users.resolve_cron_deliver_target(load_config(), deliver_chat_id)
                # A non-admin's job is their own, and so must the chat be.
                if not manage_all and target != users.get_user(user_id).telegram_id:
                    raise ToolError("only an admin delivers to another chat")
            job = db.update_cron_job(
                job_id,
                name=name,
                enabled=enabled,
                kind=kind,
                schedule_expr=schedule_expr,
                run_at=run_at,
                prompt=prompt,
                deliver_chat_id=target,
                model=model,
                skills=skills,
            )
        except ValueError as e:
            raise ToolError(f"invalid cron job: {e}") from e
        # None here: the job was deleted between the lookup above and the update.
        if job is None:
            raise ToolError(f"cron job not found: {job_id}")
        return json.dumps(view(job), ensure_ascii=False)

    @mcp.tool(description=load_prompt("tool-cron_delete"))
    def cron_delete(job_id: str) -> str:
        existing = db.get_cron_job(job_id)
        # Somebody else's job reads as missing, so its id confirms nothing.
        if existing is None or (not manage_all and existing["owner_user_id"] != user_id):
            raise ToolError(f"cron job not found: {job_id}")
        if not db.delete_cron_job(job_id):
            # Deleted between the lookup above and this call.
            raise ToolError(f"cron job not found: {job_id}")
        return json.dumps({"deleted": job_id})
