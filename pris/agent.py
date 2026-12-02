import asyncio
import json
import logging
import sys
from collections.abc import AsyncIterable, AsyncIterator
from pathlib import Path

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from pris import db
from pris.config import (
    BRAIN_DIR,
    CLAUDE_CONFIG_DIR,
    CONFIG_PATH,
    MEMORY_DIR,
    PRIS_ROOT,
    SCRIPTS_DIR,
    SKILLS_DIR,
    WORKSPACE_DIR,
    Config,
    load_prompt,
)

TOOLS = ["Bash", "Read", "Write", "Edit", "Grep", "Glob", "WebSearch", "WebFetch", "Skill", "Agent"]
SUBAGENT_TOOLS = ["Bash", "Read", "Write", "Edit", "Grep", "Glob", "WebSearch", "WebFetch", "Skill"]

log = logging.getLogger("pris.agent")

PRIS_MCP_TOOLS = [
    "mcp__pris__ha_list_entities",
    "mcp__pris__ha_get_state",
    "mcp__pris__ha_call_service",
    "mcp__pris__ha_list_services",
    "mcp__pris__session_search",
    "mcp__pris__cron_list",
    "mcp__pris__cron_add",
    "mcp__pris__cron_update",
    "mcp__pris__cron_delete",
    "mcp__pris__send_telegram",
    "mcp__pris__speak_tts",
]


def _memory_topics() -> list[str]:
    if not MEMORY_DIR.is_dir():
        return []
    return sorted(p.name for p in MEMORY_DIR.glob("*.md"))


def build_system_prompt(cfg: Config, user_name: str, channel: str) -> str:
    parts = []
    for fname in ("IDENTITY.md", "SOUL.md", "USER.md", "MEMORY.md"):
        p = BRAIN_DIR / fname
        if p.is_file():
            parts.append(p.read_text(encoding="utf-8").strip())

    parts.append(load_prompt(
        "harness",
        root=str(PRIS_ROOT),
        brain=str(BRAIN_DIR),
        memory=str(MEMORY_DIR),
        memory_topics=", ".join(_memory_topics()),
        skills=str(SKILLS_DIR),
        scripts=str(SCRIPTS_DIR),
        config=str(CONFIG_PATH),
        workspace=str(WORKSPACE_DIR),
        cdp_url=cfg.browser_cdp_url,
        novnc_url=cfg.browser_novnc_url,
        channel=channel,
        user_name=user_name,
    ))
    return "\n\n---\n\n".join(parts)


def _tool_result_text(content: str | list[dict] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(part["text"] if part["type"] == "text" else json.dumps(part) for part in content)


def _options(
    cfg: Config,
    conversation_id: str,
    user_name: str,
    channel: str,
    model: str,
    conversation: Path,
    resume: bool,
    enable_browser: bool = True,
) -> ClaudeAgentOptions:
    async def post_tool_use(hook_input, tool_use_id, context):
        db.audit(
            conversation_id,
            user_name,
            hook_input.get("agent_id"),
            hook_input["tool_name"],
            hook_input["tool_input"],
            hook_input["tool_response"],
            None,
            hook_input.get("duration_ms"),
        )
        return {}

    async def post_tool_use_failure(hook_input, tool_use_id, context):
        db.audit(
            conversation_id,
            user_name,
            hook_input.get("agent_id"),
            hook_input["tool_name"],
            hook_input["tool_input"],
            None,
            hook_input["error"],
            hook_input.get("duration_ms"),
        )
        return {}

    env = cfg.child_env() | {
        "PRIS_OUT_DIR": str(conversation / "out"),
        "PRIS_WORK_DIR": str(conversation / "work"),
        "PYTHONPATH": str(PRIS_ROOT / "src"),
    }

    mcp_servers: dict = {
        "pris": {
            "command": sys.executable,
            "args": ["-m", "pris.mcp_server"],
            "env": env,
        }
    }
    allowed = TOOLS + PRIS_MCP_TOOLS
    if enable_browser:
        mcp_servers["chrome-devtools"] = {
            "command": "chrome-devtools-mcp",
            "args": ["--browserUrl", cfg.browser_cdp_url],
        }
        allowed = allowed + ["mcp__chrome-devtools__*"]

    sys_prompt = build_system_prompt(cfg, user_name, channel)

    return ClaudeAgentOptions(
        model=model,
        effort=cfg.voice_effort if channel == "voice" else cfg.effort,
        system_prompt=sys_prompt,
        tools=TOOLS,
        allowed_tools=allowed,
        mcp_servers=mcp_servers,
        permission_mode="dontAsk",
        cwd=str(WORKSPACE_DIR),
        setting_sources=["project"],
        skills="all",
        strict_mcp_config=True,
        env=env,
        agents={
            "worker": AgentDefinition(
                description=load_prompt("worker-description"),
                prompt=sys_prompt + "\n\n" + load_prompt("worker"),
                tools=SUBAGENT_TOOLS + PRIS_MCP_TOOLS,
                model=cfg.subagent_model,
            )
        },
        hooks={
            "PostToolUse": [HookMatcher(hooks=[post_tool_use])],
            "PostToolUseFailure": [HookMatcher(hooks=[post_tool_use_failure])],
        },
        resume=conversation_id if resume else None,
        session_id=None if resume else conversation_id,
        # The CLI writes an inline screenshot twice on one stdout line, which passes the SDK's 1 MB default.
        max_buffer_size=16 * 1024 * 1024,
    )


async def _user_message(text: str, images: list[dict]) -> AsyncIterable[dict]:
    content = [{"type": "image", "source": {"type": "base64", **image}} for image in images]
    content.append({"type": "text", "text": text})
    yield {
        "type": "user",
        "session_id": "",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }


def _browser_events(message) -> list[dict]:
    if isinstance(message, AssistantMessage):
        agent = message.parent_tool_use_id
        events = []
        for block in message.content:
            if isinstance(block, TextBlock):
                events.append({"type": "text", "agent": agent, "text": block.text})
            elif isinstance(block, ThinkingBlock):
                events.append({"type": "thinking", "agent": agent, "text": block.thinking})
            elif isinstance(block, ToolUseBlock):
                events.append({"type": "tool_use", "agent": agent, "id": block.id, "name": block.name, "input": block.input})
            else:
                events.append({"type": "other", "agent": agent, "kind": type(block).__name__})
        return events
    if isinstance(message, UserMessage):
        agent = message.parent_tool_use_id
        if isinstance(message.content, str):
            return [{"type": "prompt", "agent": agent, "text": message.content}]
        events = []
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                events.append({
                    "type": "tool_result",
                    "agent": agent,
                    "tool_use_id": block.tool_use_id,
                    "is_error": bool(block.is_error),
                    "content": _tool_result_text(block.content),
                })
            elif isinstance(block, TextBlock):
                events.append({"type": "prompt", "agent": agent, "text": block.text})
            else:
                events.append({"type": "other", "agent": agent, "kind": type(block).__name__})
        return events
    if isinstance(message, ResultMessage):
        return [{
            "type": "result",
            "subtype": message.subtype,
            "is_error": message.is_error,
            "errors": message.errors,
            "result": message.result,
            "duration_ms": message.duration_ms,
            "num_turns": message.num_turns,
        }]
    if isinstance(message, SystemMessage):
        return []
    return [{"type": "other", "agent": None, "kind": type(message).__name__}]


class Turn:
    def __init__(
        self,
        cfg: Config,
        conversation_id: str,
        user_name: str,
        channel: str,
        model: str,
        prompt: str,
        images: list[dict],
        conversation: Path,
        resume: bool,
        enable_browser: bool = True,
    ) -> None:
        self.cfg = cfg
        self.conversation_id = conversation_id
        self.user_name = user_name
        self.channel = channel
        self.model = model
        self.prompt = prompt
        self.images = images
        self.conversation = conversation
        self.resume = resume
        self.enable_browser = enable_browser
        self.client: ClaudeSDKClient | None = None
        self.ready = asyncio.Event()
        self.pending: list[tuple[str, list[dict], dict]] = []
        self.in_flight = False
        self.interrupting = False
        self.finished = False
        self.failed: BaseException | None = None

    async def events(self) -> AsyncIterator[dict]:
        try:
            CLAUDE_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            options = _options(
                self.cfg,
                self.conversation_id,
                self.user_name,
                self.channel,
                self.model,
                self.conversation,
                self.resume,
                enable_browser=self.enable_browser,
            )
            async with ClaudeSDKClient(options) as client:
                self.client = client
                await client.query(_user_message(self.prompt, self.images))
                self.in_flight = True
                self.ready.set()
                async for message in client.receive_messages():
                    if isinstance(message, SystemMessage) and message.subtype == "init":
                        # Init can still list a server as pending and never carries the failure reason.
                        if any(server["status"] != "connected" for server in message.data["mcp_servers"]):
                            for server in (await client.get_mcp_status())["mcpServers"]:
                                if server["status"] != "connected":
                                    # The SDK sets "error" only on a failed server.
                                    log.error(
                                        "MCP server %s is %s in conversation %s: %s",
                                        server["name"], server["status"], self.conversation_id, server.get("error"),
                                    )
                    events = _browser_events(message)
                    if not isinstance(message, ResultMessage):
                        for event in events:
                            yield event
                        continue
                    self.in_flight = False
                    yield events[0] | {"interrupted": self.interrupting}
                    self.interrupting = False
                    if not self.pending:
                        self.finished = True
                        return
                    steered, self.pending = self.pending, []
                    for _, _, user_event in steered:
                        yield user_event
                    await client.query(_user_message(
                        "\n\n".join(prompt for prompt, _, _ in steered),
                        [image for _, images, _ in steered for image in images],
                    ))
                    self.in_flight = True
        except BaseException as e:
            self.failed = e
            raise
        finally:
            # Wakes a stop or steer that arrived while the turn was still starting.
            self.ready.set()

    async def _interrupt(self) -> None:
        await self.ready.wait()
        if not self.in_flight or self.interrupting:
            return
        self.interrupting = True
        await self.client.interrupt()

    async def stop(self) -> None:
        self.pending = []
        await self._interrupt()

    async def steer(self, prompt: str, images: list[dict], user_event: dict) -> None:
        self.pending.append((prompt, images, user_event))
        await self._interrupt()
        if self.failed is not None:
            raise RuntimeError("the turn died before the message could be steered into it") from self.failed
