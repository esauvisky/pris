import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db, reflection_evals
from pris.core.config import Config, load_prompt

RESULT_RUNS = 5


def register_recording_close(mcp: MCPServer, run: dict) -> None:
    """close_topic for a reflection eval's turn: records the call against the run and closes nothing."""
    case = reflection_evals.load_case(run["case_name"])
    names = {t["conversation_id"]: t["name"] for t in case.topics}

    @mcp.tool(description=load_prompt("tool-close_topic"))
    def close_topic(conversation_id: str) -> str:
        if conversation_id not in names:
            raise ToolError(f"{conversation_id} is not an open Telegram topic")
        db.record_reflection_eval_close(run["id"], conversation_id)
        return json.dumps({"closed": names[conversation_id], "already_gone": False}, ensure_ascii=False)


def register(mcp: MCPServer, cfg: Config, *, user_id: str) -> None:
    @mcp.tool(description=load_prompt("tool-reflection_eval_run"))
    def reflection_eval_run(case: str) -> str:
        try:
            reflection_evals.load_case(case)
        except (ValueError, FileNotFoundError) as e:
            raise ToolError(str(e)) from None
        run = db.queue_reflection_eval(case, user_id)
        return json.dumps({"run_id": run["id"], "status": run["status"]}, ensure_ascii=False)

    @mcp.tool(description=load_prompt("tool-reflection_eval_results"))
    def reflection_eval_results(case: str | None = None) -> str:
        runs = db.list_reflection_eval_runs(case, RESULT_RUNS)
        return json.dumps({"cases": [c["name"] for c in reflection_evals.list_cases()], "runs": runs}, ensure_ascii=False)
