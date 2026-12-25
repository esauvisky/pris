import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import decision
from pris.core.config import Config, load_prompt, scrub_secrets


def register(mcp: MCPServer, cfg: Config) -> None:
    if cfg.decision is None:
        raise RuntimeError("decision is not configured")

    @mcp.tool(description=load_prompt("tool-classify"))
    async def classify(state: str, options: dict[str, str]) -> str:
        if len(options) < 2:
            raise ToolError("options needs two or more choices")
        secrets = cfg.secret_values()
        try:
            probabilities = await decision.choose(
                scrub_secrets(state, secrets),
                {name: scrub_secrets(meaning, secrets) for name, meaning in options.items()},
            )
        except decision.RateLimited as e:
            raise ToolError(str(e)) from e
        return json.dumps(probabilities, ensure_ascii=False)
