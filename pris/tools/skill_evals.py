import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db, skill_evals
from pris.core.config import Config, load_prompt

RESULT_RUNS = 5


def _run_view(run: dict) -> dict:
    """A run as a turn reads it: status, totals and each case's verdicts, without the token details."""
    result = run["result"]
    return {
        "run_id": run["id"],
        "status": run["status"],
        "trigger": run["trigger"],
        "created_at": run["created_at"],
        "finished_at": run["finished_at"],
        "error": run["error"],
        "summary": None if result is None else result["summary"],
        "cases": None if result is None else [
            {
                "name": case["name"],
                "skill_loaded": case["with_skill"]["skill_loaded"],
                "with_skill_error": case["with_skill"]["error"],
                "without_skill_error": case["without_skill"]["error"],
                "expectations": case["expectations"],
                "conversations": {part: case[part]["conversation_id"] for part in ("with_skill", "without_skill", "grader")},
            }
            for case in result["cases"]
        ],
    }


def register(mcp: MCPServer, cfg: Config, *, user_id: str) -> None:
    @mcp.tool(description=load_prompt("tool-skill_eval_run"))
    def skill_eval_run(skill: str) -> str:
        try:
            cases = skill_evals.require_runnable(skill)
        except (ValueError, FileNotFoundError) as e:
            raise ToolError(str(e)) from None
        run = db.queue_skill_eval(skill, "tool", user_id)
        return json.dumps({"run_id": run["id"], "status": run["status"], "cases": len(cases)}, ensure_ascii=False)

    @mcp.tool(description=load_prompt("tool-skill_eval_results"))
    def skill_eval_results(skill: str) -> str:
        runs = db.list_skill_eval_runs(skill, RESULT_RUNS)
        return json.dumps({"skill": skill, "runs": [_run_view(r) for r in runs]}, ensure_ascii=False)
