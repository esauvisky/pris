import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db, permissions, users
from pris.core.config import Config, load_config, load_prompt


def register(mcp: MCPServer, cfg: Config, *, user_id: str, perms: dict) -> None:
    # With reminders_all the caller manages every job; without it only the jobs it owns.
    manage_all = permissions.allows(perms, "reminders_all")
    may_set_model = permissions.allows(perms, "choose_model")
    # A system turn (a job with no owner, reflection) is not a user: the jobs it creates have no owner.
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
    ) -> str:
        # An unlinked web session is not a row of users, so it cannot own a job.
        if user_id.startswith("session:"):
            raise ToolError("link Telegram before creating reminders")
        if model is not None and not may_set_model:
            raise ToolError("setting a job's model needs the choose_model permission")
        current = load_config()
        try:
            if owner_id is None:
                # A job with no owner keeps the earlier rule: the home channel unless a target is named.
                target = users.resolve_cron_deliver_target(current, deliver_chat_id)
            else:
                own_chat = users.get_user(owner_id).telegram_id
                if deliver_chat_id is None:
                    # No chat: an account that never linked Telegram, or a built-in user.
                    if own_chat is None:
                        raise ToolError("the owner has no Telegram chat: name a deliver_chat_id (needs reminders_all)")
                    target = own_chat
                else:
                    target = users.resolve_cron_deliver_target(current, deliver_chat_id)
                    if target != own_chat and not manage_all:
                        raise ToolError("delivering to another chat needs the reminders_all permission")
            job = db.add_cron_job(
                name=name,
                kind=kind,
                prompt=prompt,
                deliver_chat_id=target,
                schedule_expr=schedule_expr,
                run_at=run_at,
                model=model,
                owner_user_id=owner_id,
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
    ) -> str:
        existing = db.get_cron_job(job_id)
        # Somebody else's job reads as missing, so its id confirms nothing.
        if existing is None or (not manage_all and existing["owner_user_id"] != user_id):
            raise ToolError(f"cron job not found: {job_id}")
        if model is not None and not may_set_model:
            raise ToolError("setting a job's model needs the choose_model permission")
        try:
            # An omitted field (None) leaves the stored value unchanged.
            target = None
            if deliver_chat_id is not None:
                target = users.resolve_cron_deliver_target(load_config(), deliver_chat_id)
                # Without reminders_all the job is the caller's own, and so must the chat be.
                if not manage_all and target != users.get_user(user_id).telegram_id:
                    raise ToolError("delivering to another chat needs the reminders_all permission")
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
