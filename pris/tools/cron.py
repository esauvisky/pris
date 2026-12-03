import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db
from pris.core.config import Config, load_config, load_prompt


def _resolve_deliver_target(cfg: Config, deliver_chat_id: str | None) -> str:
    # telegram is optional by design: validate and default against it when configured, else store target directly.
    if cfg.telegram is not None:
        if deliver_chat_id is None:
            return cfg.telegram.home_channel
        chat_id, topic_id = cfg.resolve_telegram_target(deliver_chat_id)
        return str(chat_id) if topic_id is None else f"{chat_id}:{topic_id}"
    if deliver_chat_id is None:
        raise ValueError("deliver_chat_id is required when telegram is not configured")
    return deliver_chat_id


def register(mcp: MCPServer, cfg: Config) -> None:
    @mcp.tool(description=load_prompt("tool-cron_list"))
    def cron_list() -> str:
        return json.dumps(db.list_cron_jobs(), ensure_ascii=False)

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
        current = load_config()
        try:
            target = _resolve_deliver_target(current, deliver_chat_id)
            job = db.add_cron_job(
                name=name,
                kind=kind,
                prompt=prompt,
                deliver_chat_id=target,
                schedule_expr=schedule_expr,
                run_at=run_at,
                model=model,
            )
        except ValueError as e:
            raise ToolError(f"invalid cron job: {e}") from e
        return json.dumps(job, ensure_ascii=False)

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
        try:
            # An omitted field (None) leaves the stored value unchanged.
            target = None
            if deliver_chat_id is not None:
                target = _resolve_deliver_target(load_config(), deliver_chat_id)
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
        if job is None:
            raise ToolError(f"cron job not found: {job_id}")
        return json.dumps(job, ensure_ascii=False)

    @mcp.tool(description=load_prompt("tool-cron_delete"))
    def cron_delete(job_id: str) -> str:
        ok = db.delete_cron_job(job_id)
        if not ok:
            raise ToolError(f"cron job not found: {job_id}")
        return json.dumps({"deleted": job_id})
