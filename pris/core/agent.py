import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    fork_session,
)

from pris.core import db, skills, speculation, status, tool_pins, users
from pris.core.speculation import READ_ONLY_TOOLS
from pris.core.config import (
    BRAIN_DIR,
    CLAUDE_CONFIG_DIR,
    CONFIG_PATH,
    PRIS_ROOT,
    SCRIPTS_DIR,
    SKILL_EVAL_CHANNEL,
    SKILLS_DIR,
    WORKSPACE_DIR,
    Config,
    TurnProfile,
    load_config,
    load_prompt,
)
from pris.core.users import Actor

SRC_DIR = Path(__file__).resolve().parents[2]
TOOL_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
TOOLS = ["Bash", "Read", "Write", "Edit", "Grep", "Glob", "Agent", "Workflow", "WebSearch", "WebFetch", "Skill"]
# What a /btw side question may call: tools that only read. A hook and the permission callback refuse every other
# one, subagents, skills (loading one can run its shell commands) and external MCP servers included.
SIDE_TOOLS = frozenset({"Read", "Grep", "Glob", "WebSearch", "WebFetch", "ToolSearch", "mcp__pris__session_search", "mcp__pris__cron_list"})

log = logging.getLogger("pris.agent")

# Run by path and isolated (-I), so that no module next to it shadows a library.
RELAY = Path(__file__).resolve().parents[1] / "tools" / "relay.py"


def _relayed(name: str, spec: dict, pins: Sequence[str], conversation: Path) -> dict:
    """An MCP server through the relay, which marks its pinned tools, or offers only the tool that opens the server when
    it has an open_when. alwaysLoad makes the CLI wait for the server
    when some are, so that they are in the first request; it then applies only to the tools the relay marks."""
    prefix = f"mcp__{name}__"
    mine = [p.removeprefix(prefix) for p in pins if p.startswith(prefix)]
    door = None
    if "open_when" in spec:
        door = {
            "description": load_prompt("mcp-door", server=name, when=spec["open_when"]),
            "opened": load_prompt("mcp-opened", server=name),
            "marker": str(conversation / f"open-{name}"),
        }
    job = {
        "door": door,
        "server": {k: v for k, v in spec.items() if k not in ("timeout", "open_when")},
        "pinned": mine,
        "catalog": str(tool_pins.CATALOG_DIR / f"{name}.json"),
    }
    relayed = {"command": sys.executable, "args": ["-I", str(RELAY), json.dumps(job)], "alwaysLoad": bool(mine) or door is not None}
    return relayed | ({"timeout": spec["timeout"]} if "timeout" in spec else {})


_GIT_WRITE_RE = re.compile(
    r"\bgit\b[^|;&\n]*?\s(commit|add|rm|mv|reset|checkout|restore|switch|clean|stash|revert|rebase|merge|"
    r"cherry-pick|am|apply|branch|tag|push|pull|fetch|gc|update-ref|update-index|read-tree|filter-branch|init)\b"
)
# How a command can name the brain directory. The CLI starts in WORKSPACE_DIR, next to it.
_BRAIN_REFS = (str(BRAIN_DIR), "../brain", "PRIS_ROOT/brain", "PRIS_ROOT}/brain")


def brain_git_write(command: str) -> bool:
    """Whether a shell command looks like a git command that changes the brain repository."""
    return _GIT_WRITE_RE.search(command) is not None and any(ref in command for ref in _BRAIN_REFS)


def _transcript(session_id: str) -> Path:
    """Where the CLI keeps a session. The directory name is its own encoding of the working directory."""
    project = re.sub(r"[^a-zA-Z0-9]", "-", str(WORKSPACE_DIR))
    return CLAUDE_CONFIG_DIR / "projects" / project / f"{session_id}.jsonl"


def cli_session_exists(session_id: str) -> bool:
    """Whether the CLI has a transcript for this id, which is what its --resume needs."""
    return _transcript(session_id).is_file()


# The SDK's session functions run in this process and find the transcripts through the CLI's own variable.
os.environ["CLAUDE_CONFIG_DIR"] = str(CLAUDE_CONFIG_DIR)


def fork_cli_session(session_id: str, resume_at: str | None, moved: dict[str, str]) -> tuple[str, dict[str, str]]:
    """Copies a CLI session, as it is on disk now, into a new one of its own; resume_at cuts it where a pending
    rewind would. `moved` maps path fragments to what they are in the copy: the session's own directory is added
    to it, and the new transcript is rewritten by it. Returns the new session id and the new uuid of every copied
    message by its old one."""
    source = _transcript(session_id).with_suffix("")
    fork_id = fork_session(session_id, up_to_message_id=resume_at).session_id
    path = _transcript(fork_id)
    # Subagent transcripts, workflow runs and saved tool outputs are in a directory beside the transcript, made
    # only by a session that has any.
    if source.is_dir():
        shutil.copytree(source, path.with_suffix(""), symlinks=True)
    moved[f"{source.parent.name}/{session_id}"] = f"{source.parent.name}/{fork_id}"
    text = path.read_text(encoding="utf-8")
    for old, new in moved.items():
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")
    entries = map(json.loads, text.strip().split("\n"))
    return fork_id, {e["forkedFrom"]["messageUuid"]: e["uuid"] for e in entries if "forkedFrom" in e}


def _replace_file(path: Path, data: bytes) -> None:
    """Puts data in place of the file's content in one step: a reader sees the old content or the new."""
    new = path.with_name(f"{path.name}.new")
    new.touch(mode=0o600)
    new.write_bytes(data)
    new.replace(path)


def _reply_row(lines: list[str], msg_id: str, texts: list[str]) -> tuple[int, dict]:
    """The line number and entry of the assistant message `msg_id`, when its text blocks are `texts` and the model
    still reads it. RuntimeError when not."""
    rows = {number: json.loads(line) for number, line in enumerate(lines) if line}
    found = [number for number, row in rows.items() if "uuid" in row and row["uuid"] == msg_id]
    if len(found) != 1:
        raise RuntimeError(f"cannot edit: the saved session has {len(found)} messages with this answer's id")
    row = rows[found[0]]
    # The CLI's own report of a failed API call reads like an answer and is never sent back to the model.
    if row["type"] != "assistant" or ("isApiErrorMessage" in row and row["isApiErrorMessage"]):
        raise RuntimeError("cannot edit: this is not an answer the model reads")
    if [block["text"] for block in row["message"]["content"] if block["type"] == "text"] != texts:
        raise RuntimeError("cannot edit: the saved session holds a different text for this answer")
    boundaries = [n for n, r in rows.items() if r["type"] == "system" and r["subtype"] == "compact_boundary"]
    if boundaries and boundaries[-1] > found[0]:
        # A summary stands for what came before a compaction, except the messages it names as kept.
        compaction = rows[boundaries[-1]]["compactMetadata"]
        if "preservedMessages" not in compaction or msg_id not in compaction["preservedMessages"]["uuids"]:
            raise RuntimeError("cannot edit: the conversation was compacted and the model no longer reads this answer")
    return found[0], row


@contextlib.contextmanager
def rewritten_cli_reply(session_id: str, msg_id: str, texts: list[str], index: int, text: str) -> Iterator[None]:
    """Gives text block `index` of an assistant message in a CLI session a new text, every other line untouched.
    The session is put back when the block raises. `texts` are the message's text blocks as they are known here:
    RuntimeError, with nothing written, when the session does not hold exactly them or the model no longer reads
    the message. No CLI may hold the session open."""
    if not cli_session_exists(session_id):
        raise RuntimeError("cannot edit: this conversation has no saved session")
    path = _transcript(session_id)
    original = path.read_bytes()
    try:
        # Not splitlines(): a message can hold U+2028 unescaped.
        lines = original.decode("utf-8").split("\n")
        number, row = _reply_row(lines, msg_id, texts)
    except (ValueError, KeyError, TypeError) as e:
        # A layout this does not know (a half-written line, a field gone) is a refusal, not a bad request.
        raise RuntimeError("cannot edit: the saved session is not in the expected format") from e
    [block for block in row["message"]["content"] if block["type"] == "text"][index]["text"] = text
    lines[number] = json.dumps(row, separators=(",", ":"))
    _replace_file(path, "\n".join(lines).encode("utf-8"))
    try:
        yield
    except BaseException:
        _replace_file(path, original)
        raise


def sent_prompt(session_id: str, msg_id: str, message: str) -> dict | None:
    """What the CLI sent to the model with a user message, read from its transcript. msg_id: the first reply of the
    main agent after the message. "system" is the system prompt, "reminders" the texts the CLI added to the message,
    in order, and "tools" the tool definitions, None in the part of a session copied by a fork or a rewind, which
    keeps no requests. None when the transcript is gone or does not hold the message."""
    if not cli_session_exists(session_id):
        return None
    rows = []
    with _transcript(session_id).open(encoding="utf-8") as lines:
        for line in lines:
            # A running CLI may be in the middle of writing its last line.
            if line.endswith("\n"):
                rows.append(json.loads(line))
    numbers = {row["uuid"]: number for number, row in enumerate(rows) if "uuid" in row}
    if msg_id not in numbers:
        return None

    reply = number = numbers[msg_id]
    reminders: list[str] = []
    while not _is_typed(rows[number]):
        row = rows[number]
        if row["type"] == "attachment" and "rendered" in row:
            reminders[:0] = [part["content"] for part in row["rendered"]]
        # A compaction starts a new chain and names the message it followed.
        parent = row["parentUuid"]
        if parent is None and "logicalParentUuid" in row:
            parent = row["logicalParentUuid"]
        if parent not in numbers:
            return None
        number = numbers[parent]
    content = rows[number]["message"]["content"]
    texts = [content] if isinstance(content, str) else [b["text"] for b in content if b["type"] == "text"]
    # The reply answers another message when the turn of this one died without a trace.
    if not any(message.strip() in text for text in texts):
        return None

    shapes = {row["shapeHash"]: row["shape"] for row in rows[:reply] if row["type"] == "api-request-shape"}
    requests = [row for row in rows[number:reply] if row["type"] == "api-request"]
    if requests:
        shape = shapes[requests[-1]["shapeHash"]]
        system, tools = [block["text"] for block in shape["system"]], shape["tools"]
    else:
        snapshots = [
            row["attachment"]["systemPrompt"] for row in rows[:reply]
            if row["type"] == "attachment" and row["attachment"]["type"] == "prompt_snapshot"
        ]
        if not snapshots:
            return None
        system, tools = snapshots[-1], None
    return {"system": "\n\n".join(system), "reminders": reminders, "tools": tools}


def _is_typed(row: dict) -> bool:
    """Whether a transcript row is a message given to the CLI: not a tool result, a loaded skill or a summary."""
    if row["type"] != "user" or ("isMeta" in row and row["isMeta"]) or "isCompactSummary" in row:
        return False
    content = row["message"]["content"]
    return isinstance(content, str) or all(block["type"] != "tool_result" for block in content)


def _saved_cost(session_id: str) -> float:
    """What a CLI that resumes the session starts its total_cost_usd at: the total saved in the transcript by
    the last process that closed it, 0 when none has closed yet."""
    cost = 0.0
    with _transcript(session_id).open(encoding="utf-8") as lines:
        for line in lines:
            if '"cost-state"' not in line:
                continue
            entry = json.loads(line)
            if entry["type"] == "cost-state":
                cost = entry["totalCostUSD"]
    return cost


def _tool_result_text(content: str | list[dict] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # A screenshot is megabytes of base64: every part that is not text is stored as its type only.
    return "\n".join(part["text"] if part["type"] == "text" else f"[{part['type']}]" for part in content)


SUGGEST_FLAG = "prompt-suggestions"


def _options(
    cfg: Config,
    conversation_id: str,
    session_id: str,
    resume_at: str | None,
    actor: Actor,
    channel: str,
    profile: TurnProfile,
    conversation: Path,
    switch_model: Callable[[str], Awaitable[None]],
    own_chat: bool = False,
) -> ClaudeAgentOptions:
    async def pre_tool_use(hook_input, tool_use_id, context):
        # Voice turns may be superseded by a newer request: side effects wait until it is certain none follows.
        if hook_input["tool_name"] in READ_ONLY_TOOLS:
            return {}
        if await speculation.wait_confirmed(conversation_id, cfg.voice.confirm_seconds):
            return {}
        # A newer request superseded this turn: the tool must not run even if the turn's stop did not abort this hook.
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "superseded by a newer voice request",
        }}

    async def guard_brain_git(hook_input, tool_use_id, context):
        # Only the admin panel commits, reverts or discards in the brain. This stops the accidental command; a
        # commit made some other way is reported at the end of the turn (runtime._settle_brain).
        if not brain_git_write(hook_input["tool_input"]["command"]):
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "git commands that change the brain repository are not allowed: brain changes stay uncommitted for an admin to review",
        }}

    # agent_id is sent only for a call made inside a subagent, duration_ms only when the CLI timed the call.
    async def post_tool_use(hook_input, tool_use_id, context):
        response = hook_input["tool_response"]
        if isinstance(response, list):
            # An MCP tool answers with content parts (built-in tools with a dict or a string): same reduction
            # as the tool_result event.
            response = _tool_result_text(response)
        db.audit(
            conversation_id,
            actor.user_id,
            hook_input.get("agent_id"),
            hook_input["tool_name"],
            hook_input["tool_input"],
            response,
            None,
            hook_input.get("duration_ms"),
        )
        # agent_id is sent only for a call made inside a subagent, and set_model changes the main loop only.
        # The CLI puts "model" in the Skill response only for an inline skill whose frontmatter has model:.
        if hook_input["tool_name"] == "Skill" and "agent_id" not in hook_input and "model" in hook_input["tool_response"]:
            model = hook_input["tool_response"]["model"]
            log.info(
                "Skill %s switches conversation %s to model %s",
                hook_input["tool_input"]["skill"], conversation_id, model,
            )
            try:
                await switch_model(model)
            except Exception:
                # The SDK answers the CLI with the error and logs nothing itself.
                log.exception("Model switch to %s failed in conversation %s", model, conversation_id)
                raise
        return {}

    async def record_effort(hook_input, tool_use_id, context):
        # A skill's frontmatter changes the effort inside the CLI, so only the hooks see what the turn runs on. They
        # carry it only for a model that takes an effort; a subagent's (agent_id) is its own.
        if "agent_id" not in hook_input and "effort" in hook_input:
            db.update_turn_profile(conversation_id, effort=hook_input["effort"]["level"])
        return {}

    async def post_tool_use_failure(hook_input, tool_use_id, context):
        db.audit(
            conversation_id,
            actor.user_id,
            hook_input.get("agent_id"),
            hook_input["tool_name"],
            hook_input["tool_input"],
            None,
            hook_input["error"],
            hook_input.get("duration_ms"),
        )
        return {}

    out_dir = conversation / "out"
    # Everything in the mcp_servers dict and a system prompt given as a string end up on the CLI's command
    # line, which any local user can read: the prompt goes by file, and the pris server is started through
    # "env -i" with only the non-secret variables it needs (it reads config.json itself).
    mcp_servers: dict[str, dict] = {
        "pris": {
            "command": "/usr/bin/env",
            "args": [
                "-i",
                f"PRIS_ROOT={PRIS_ROOT}",
                f"PRIS_OUT_DIR={out_dir}",
                f"PRIS_WORK_DIR={conversation / 'work'}",
                f"PYTHONPATH={SRC_DIR}",
                f"TZ={cfg.timezone.key}",
                f"PRIS_USER_ID={actor.user_id}",
                f"PRIS_USER_NAME={actor.name}",
                f"PRIS_IS_ADMIN={int(actor.is_admin)}",
                f"PRIS_CONVERSATION_ID={conversation_id}",
                f"PRIS_CHANNEL={channel}",
                f"PRIS_OWN_CHAT={int(own_chat)}",
                sys.executable,
                "-m",
                "pris.tools.server",
            ],
        },
    }
    if channel == "web":
        # ask_user waits for as long as the person takes: the CLI must not give up on a silent call. The most its timer takes.
        mcp_servers["pris"]["timeout"] = 2**31 - 1
    subagent_mcp_tools: list[str] = ["mcp__pris__*"]
    # A skill eval turn is a test run: no external server (devices, services) is attached.
    external_servers = {} if channel == SKILL_EVAL_CHANNEL else cfg.mcp_servers
    for name, spec in external_servers.items():
        if name == "pris":
            raise ValueError("mcp_servers cannot override the built-in 'pris' server")
        # "private" is an optional Pris-only bool (default False): only an admin, and only in a chat nobody else reads.
        if "private" in spec and spec["private"] and not (actor.is_admin and own_chat):
            continue
        # "subagent" is an optional Pris-only bool (default True) controlling worker access to this server.
        include_in_subagent = spec["subagent"] if "subagent" in spec else True
        mcp_servers[name] = {k: v for k, v in spec.items() if k not in ("subagent", "private")}
        if include_in_subagent:
            subagent_mcp_tools.append(f"mcp__{name}__*")

    external_names = sorted(name for name in mcp_servers if name != "pris")

    if resume_at is not None:
        # Rewind after /undo: fork the CLI transcript at the last message of the kept turn.
        if not cli_session_exists(session_id):
            raise RuntimeError(f"CLI session {session_id} not found for rewind")
        opt_resume: str | None = session_id
        opt_resume_at: str | None = resume_at
        opt_fork = True
        opt_session_id: str | None = None
    elif cli_session_exists(session_id):
        opt_resume = session_id
        opt_resume_at = None
        opt_fork = False
        opt_session_id = None
    else:
        # Fresh conversation, a cleaned-up transcript, or a conversation after undoing turn 1.
        opt_resume = None
        opt_resume_at = None
        opt_fork = False
        opt_session_id = session_id

    # Whether this conversation loads its MCP tools on demand, and which are pinned, is settled when it starts: a
    # change would start its prompt cache over. One that started without the file keeps every tool in its prompt.
    pins_path = conversation / "tool-pins.json"
    if opt_resume is None and profile.tools_on_demand:
        pins_path.write_text(json.dumps(tool_pins.pinned(channel)), encoding="utf-8")
    on_demand = pins_path.exists()
    builtin_tools = [*TOOLS, "ToolSearch"] if on_demand else TOOLS
    if on_demand:
        pins = json.loads(pins_path.read_text(encoding="utf-8"))
        mcp_servers = {name: _relayed(name, spec, pins, conversation) for name, spec in mcp_servers.items()}
    else:
        mcp_servers = {
            name: _relayed(name, spec, (), conversation) if "open_when" in spec else spec for name, spec in mcp_servers.items()
        }

    # Freeze system_prompt.md per conversation so edits to MEMORY.md, profiles or prompt extras do not
    # invalidate the prompt cache mid-conversation. Rebuild on a fresh session or when actor/role/channel/MCPs change.
    prompt_path = conversation / "system_prompt.md"
    prompt_meta_path = conversation / "system_prompt.meta.json"
    prompt_meta = {
        "user_id": actor.user_id,
        "is_admin": actor.is_admin,
        "channel": channel,
        "external_names": external_names,
    }
    reuse_prompt = (
        opt_resume is not None
        and prompt_path.exists()
        and prompt_meta_path.exists()
        and json.loads(prompt_meta_path.read_text(encoding="utf-8")) == prompt_meta
    )
    if reuse_prompt:
        sys_prompt = prompt_path.read_text(encoding="utf-8")
    else:
        parts: list[str] = []
        # Who Pris is. SOUL.md is required; IDENTITY.md is optional so a fresh instance can boot with only SOUL.md.
        identity = BRAIN_DIR / "IDENTITY.md"
        if identity.exists():
            parts.append(identity.read_text(encoding="utf-8").strip())
        parts.append((BRAIN_DIR / "SOUL.md").read_text(encoding="utf-8").strip())
        # Household memory. The file is optional so a fresh instance can boot with only SOUL.md.
        memory_file = BRAIN_DIR / "MEMORY.md"
        if memory_file.exists():
            parts.append(memory_file.read_text(encoding="utf-8").strip())
        # This person's profile. None: system actors have none. The file exists once the account
        # was created or the profile was saved.
        profile_file = None if actor.profile_path is None else BRAIN_DIR / actor.profile_path
        if profile_file is not None and profile_file.exists():
            parts.append(profile_file.read_text(encoding="utf-8").strip())

        extra_tools = ", ".join(external_names) if external_names else "none"
        parts.append(load_prompt(
            # Voice has its own, short: a speaker shows no files or Markdown, and every request waits on its size.
            "harness-voice" if channel == "voice" else "harness",
            root=str(PRIS_ROOT),
            brain=str(BRAIN_DIR),
            skills=str(SKILLS_DIR),
            scripts=str(SCRIPTS_DIR),
            config=str(CONFIG_PATH),
            workspace=str(WORKSPACE_DIR),
            channel=channel,
            user_name=actor.name,
            profile="none" if profile_file is None else str(profile_file),
            extra_tools=extra_tools,
            background=load_prompt("background-web" if channel == "web" else "background"),
        ))
        # What is specific to a deployment (its host, a device map for voice) comes in as the extras of these prompts.
        if channel == "voice":
            parts.append(load_prompt("voice"))
            if actor.is_admin:
                parts.append(load_prompt("voice-admin", owners=", ".join(f"`{i}`" for i in users.voice_history_ids(cfg))))
        if not actor.is_admin:
            parts.append(load_prompt("non-admin", name=actor.name))
        sys_prompt = "\n\n---\n\n".join(parts)
        for target, text in (
            (prompt_path, sys_prompt),
            (prompt_meta_path, json.dumps(prompt_meta, sort_keys=True)),
        ):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    fd = -1
                    f.write(text)
            finally:
                if fd != -1:
                    os.close(fd)

    external_mcp_tools = [f"mcp__{name}__*" for name in external_names]
    # The pris server registers only the tools this person may use, so its whole namespace is allowed.
    # No "Skill" in allowed_tools: the SDK adds it from skills="all".
    allowed_tools = [t for t in builtin_tools if t != "Skill"] + ["mcp__pris__*"] + external_mcp_tools
    agents = {
        "worker": AgentDefinition(
            description=load_prompt("worker-description"),
            prompt=sys_prompt + "\n\n" + load_prompt("worker"),
            tools=[t for t in builtin_tools if t not in ("Agent", "Workflow")] + subagent_mcp_tools,
            model=profile.subagent.model,
            effort=profile.subagent.effort,
        )
    }

    hooks = {
        "PreToolUse": [HookMatcher(matcher="Bash", hooks=[guard_brain_git])],
        "PostToolUse": [HookMatcher(hooks=[post_tool_use, record_effort])],
        "PostToolUseFailure": [HookMatcher(hooks=[post_tool_use_failure])],
        # A skill that only answers calls no tool after it: the turn's end still reports its effort.
        "Stop": [HookMatcher(hooks=[record_effort])],
    }
    if channel == "voice":
        hooks["PreToolUse"].append(HookMatcher(hooks=[pre_tool_use], timeout=cfg.voice.confirm_seconds + 30))
    # A skill eval turn gets no $PRIS_ROOT/.env: its scripts reach no external service.
    base_env = cfg.harness_env() if channel == SKILL_EVAL_CHANNEL else cfg.child_env()
    env = base_env | {"PRIS_OUT_DIR": str(out_dir), "PRIS_WORK_DIR": str(conversation / "work")}
    if channel == "web":
        # With it the CLI reports no Bash task, so the chat could neither stop one nor send it to the background.
        del env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"]
    if channel == "voice":
        # The project's CLAUDE.md and the commit rules are for work on files, which voice hands to other channels.
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
        env["CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS"] = "1"
    if on_demand:
        env["ENABLE_TOOL_SEARCH"] = "true"
    if profile.sampling is not None:
        # The CLI merges this object into every request body of the process: main agent, subagent and side queries.
        env["CLAUDE_CODE_EXTRA_BODY"] = json.dumps(profile.sampling)
    return ClaudeAgentOptions(
        model=profile.model,
        effort=profile.effort,
        system_prompt={"type": "file", "path": str(prompt_path)},
        tools=builtin_tools,
        allowed_tools=allowed_tools,
        # A tool named here is not in the request at all.
        disallowed_tools=list(profile.hide_tools),
        mcp_servers=mcp_servers,
        permission_mode="dontAsk",
        cwd=str(WORKSPACE_DIR),
        setting_sources=["project"],
        # A channel that hides skills, or a skill eval's run without the skill, lists every other active one by name.
        skills="all" if not profile.exclude_skills else [
            name for name in skills.active_skill_names() if name not in profile.exclude_skills
        ],
        strict_mcp_config=True,
        env=env,
        agents=agents,
        hooks=hooks,
        # Only the web chat has a field to show one in.
        extra_args={SUGGEST_FLAG: "true"} if channel == "web" and cfg.web.suggestions else {},
        # Voice speaks the reply while it is generated, so it needs the raw text deltas.
        include_partial_messages=channel == "voice",
        resume=opt_resume,
        resume_session_at=opt_resume_at,
        fork_session=opt_fork,
        session_id=opt_session_id,
        # The CLI writes an inline screenshot twice on one stdout line, which passes the SDK's 1 MB default.
        max_buffer_size=16 * 1024 * 1024,
    )


async def _user_message(text: str, images: list[dict]) -> AsyncIterable[dict]:
    content = [{"type": "image", "source": {"type": "base64", **image}} for image in images]
    content.append({"type": "text", "text": text})
    message = {
        "type": "user",
        "session_id": "",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }
    if text.startswith("/"):
        # Without this mark the CLI runs a leading "/word" as one of its own commands (/compact, /clear)
        # instead of giving the text to the model.
        message["client_composed"] = True
    yield message


async def side_query(
    cfg: Config,
    conversation_id: str,
    session_id: str,
    resume_at: str | None,
    actor: Actor,
    channel: str,
    profile: TurnProfile,
    prompt: str,
    conversation: Path,
    own_chat: bool,
    stop: asyncio.Event,
    images: Sequence[dict],
    files: Sequence[tuple[str, bytes]],
) -> AsyncIterator[dict]:
    """One read-only query on a fork of the conversation's CLI session that is never saved. images go with the
    prompt as a turn's do; files (name, content) are written for the query to read, and named in it. Yields the
    main agent's "delta", "thinking", "tool_use" (refused calls too) and "tool_result" events, the images of a
    result as data: URLs, and the "result", whose total_cost_usd is this query's alone. A show_image result has
    "shown": {filename, caption, url}. Setting stop interrupts it. The tools, system prompt and history are a
    turn's, so that the request reads the turn's prompt cache."""
    # Telegram's /btw replies in text alone: a picture shown there would reach nobody.
    tools = SIDE_TOOLS | {"mcp__pris__show_image"} if channel == "web" else SIDE_TOOLS
    refusal = load_prompt("btw-denied", tools=", ".join(sorted(tools)))

    async def permit(tool_name, tool_input, context):
        return PermissionResultAllow() if tool_name in tools else PermissionResultDeny(message=refusal)

    # The hook sees every call, the permission callback only one that no permission rule already allows.
    async def refuse_writes(hook_input, tool_use_id, context):
        if hook_input["tool_name"] in tools:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": refusal,
        }}

    async def no_switch(model: str) -> None:
        raise RuntimeError("a side question loads no skill, so nothing switches its model")

    with tempfile.TemporaryDirectory(prefix="pris-btw-") as scratch_dir:
        scratch = Path(scratch_dir)
        (scratch / "tool-images").mkdir()
        (scratch / "out").mkdir()  # where show_image puts its copy
        if files:
            (scratch / "uploads").mkdir()
            named = []
            for name, data in files:
                suffix = Path(name).suffix
                path = scratch / "uploads" / (
                    uuid.uuid4().hex + (suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix) else "")
                )
                path.write_bytes(data)
                named.append(load_prompt("attached-file", path=str(path), name=name))
            prompt = load_prompt("attached-files", text=prompt, files="\n".join(named))
        # The frozen system prompt of the conversation's turns. One that has to be rebuilt (another person or
        # channel asks) is written to the scratch copy, never over the conversation's. A conversation whose turns
        # have not built one yet has none.
        for name in ("system_prompt.md", "system_prompt.meta.json", "tool-pins.json"):
            if (conversation / name).exists():
                shutil.copy(conversation / name, scratch / name)
        for marker in conversation.glob("open-*"):
            shutil.copy(marker, scratch / marker.name)
        options = _options(
            cfg, conversation_id, session_id, resume_at, actor, channel, profile, scratch, no_switch, own_chat
        )
        options = replace(
            options,
            fork_session=True,
            permission_mode="default",
            # No allow rule, the Skill one that skills="all" adds included: every call that is not a plain read
            # asks the callback. The request lists the same skills either way.
            allowed_tools=[],
            skills=None,
            can_use_tool=permit,
            hooks=options.hooks | {"PreToolUse": [HookMatcher(hooks=[refuse_writes])]},
            include_partial_messages=True,
            extra_args={"no-session-persistence": None},
        )
        saved_cost = _saved_cost(session_id)
        async with ClaudeSDKClient(options) as client:
            if stop.is_set():
                return
            await client.query(_user_message(prompt, list(images)))

            async def interrupt() -> None:
                await stop.wait()
                await client.interrupt()

            interrupter = asyncio.create_task(interrupt())
            answer = _Answer()
            calls: dict[str, str] = {}  # the main agent's tool calls: id -> name
            try:
                async for message in client.receive_response():
                    for event in map(answer.take, _browser_events(message, scratch)):
                        if event["type"] == "delta":
                            yield event
                        elif event["type"] == "thinking" and event["agent"] is None:
                            yield event
                        elif event["type"] == "tool_use" and event["agent"] is None:
                            calls[event["id"]] = event["name"]
                            yield event
                        # Only of a call made here: the history the query resumes has calls of its own.
                        elif event["type"] == "tool_result" and event["tool_use_id"] in calls:
                            # The image files go with the scratch directory: the images travel inline.
                            event["images"] = [_data_url(scratch / "tool-images" / n) for n in event["images"]]
                            if calls[event["tool_use_id"]] == "mcp__pris__show_image" and not event["is_error"]:
                                shown = json.loads(event["content"])
                                event["shown"] = shown | {"url": _data_url(scratch / "out" / shown["filename"])}
                            yield event
                        elif event["type"] == "result":
                            cost = event["total_cost_usd"]
                            yield event | {"total_cost_usd": None if cost is None else cost - saved_cost}
            finally:
                interrupter.cancel()


def _data_url(path: Path) -> str:
    """An image file as a data: URL, its type by its extension."""
    kind = path.suffix[1:].lower().replace("jpg", "jpeg")
    return f"data:image/{kind};base64,{base64.b64encode(path.read_bytes()).decode()}"


def _workflow_agents(data: dict) -> list[dict] | None:
    """The agents a workflow task reports: all it has queued so far, each time. None when the message lists
    none (a task that is not a workflow, or a progress message that only counts tool calls)."""
    if "workflow_progress" not in data:
        return None
    agents = []
    for row in data["workflow_progress"]:
        # The list also names the workflow's phases and carries its log lines.
        if row["type"] != "workflow_agent":
            continue
        if row["state"] == "error":
            state = "failed"
        elif row["state"] == "done":
            state = "done"
        elif "startedAt" in row:
            state = "running"
        else:
            # Listed when the script asks for the agent, started when the workflow has a free slot for it.
            state = "queued"
        agents.append({
            "index": row["index"],
            "label": row["label"],
            "state": state,
            # Set once the agent has called a tool.
            "tool": row["lastToolName"] if "lastToolName" in row else None,
        })
    return agents


def _tool_result_images(content: str | list[dict] | None, conversation: Path) -> list[str]:
    """Writes the image parts of a tool result to the conversation's tool-images directory, which the chat
    shows under the tool's step. Returns the file names in order."""
    if not isinstance(content, list):
        return []
    names = []
    for part in content:
        if part["type"] != "image":
            continue
        source = part["source"]
        name = f"{uuid.uuid4().hex}.{TOOL_IMAGE_EXTENSIONS[source['media_type']]}"
        (conversation / "tool-images" / name).write_bytes(base64.b64decode(source["data"]))
        names.append(name)
    return names


class _Answer:
    """Puts the whole answer in a result event. The model can end a turn with several text blocks, and the
    CLI's result repeats only the last one."""

    def __init__(self) -> None:
        self._blocks: list[str] = []

    def take(self, event: dict) -> dict:
        """Takes each event of the main stream in order; returns it, a result with its full text."""
        if event["type"] == "result":
            blocks, self._blocks = self._blocks, []
            # Any other result (an error, a stop) is not the text of these blocks.
            if blocks and blocks[-1] == event["result"]:
                return event | {"result": "".join(blocks)}
        elif event["type"] in ("text", "tool_use", "tool_result", "prompt") and event["agent"] is None:
            if event["type"] == "text":
                self._blocks.append(event["text"])
            else:
                self._blocks.clear()
        return event


def _browser_events(message, conversation: Path) -> list[dict]:
    if isinstance(message, AssistantMessage):
        agent = message.parent_tool_use_id
        # Only top-level messages have transcript UUIDs valid for resume_session_at.
        extra = {"msg_id": message.uuid} if agent is None and message.uuid is not None else {}
        events = []
        for block in message.content:
            if isinstance(block, TextBlock):
                events.append({"type": "text", "agent": agent, "text": block.text} | extra)
            elif isinstance(block, ThinkingBlock):
                events.append({"type": "thinking", "agent": agent, "text": block.thinking} | extra)
            elif isinstance(block, ToolUseBlock):
                events.append({"type": "tool_use", "agent": agent, "id": block.id, "name": block.name, "input": block.input} | extra)
            else:
                events.append({"type": "other", "agent": agent, "kind": type(block).__name__} | extra)
        return events
    if isinstance(message, UserMessage):
        agent = message.parent_tool_use_id
        extra = {"msg_id": message.uuid} if agent is None and message.uuid is not None else {}
        if isinstance(message.content, str):
            if message.content.startswith("<local-command-stdout>"):
                # The CLI's echo of a control request (set_model), not a prompt.
                return []
            return [{"type": "prompt", "agent": agent, "text": message.content} | extra]
        events = []
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                events.append({
                    "type": "tool_result",
                    "agent": agent,
                    "tool_use_id": block.tool_use_id,
                    "is_error": bool(block.is_error),
                    "content": _tool_result_text(block.content),
                    "images": _tool_result_images(block.content, conversation),
                } | extra)
            elif isinstance(block, TextBlock):
                events.append({"type": "prompt", "agent": agent, "text": block.text} | extra)
            else:
                events.append({"type": "other", "agent": agent, "kind": type(block).__name__} | extra)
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
            "usage": message.usage,
            "total_cost_usd": message.total_cost_usd,
        }]
    if isinstance(message, TaskStartedMessage):
        return [{
            "type": "task",
            "phase": "started",
            "task_id": message.task_id,
            "task_type": message.task_type,
            "tool_use_id": message.tool_use_id,
            "description": message.description,
            "status": "running",
            "last_tool": None,
            "summary": None,
            # The CLI sets workflow_name only on the task of a workflow.
            "workflow_name": message.data["workflow_name"] if message.task_type == "local_workflow" else None,
            "workflow": None,
        }]
    if isinstance(message, TaskProgressMessage):
        return [{
            "type": "task",
            "phase": "progress",
            "task_id": message.task_id,
            "task_type": None,
            "tool_use_id": message.tool_use_id,
            "description": message.description,
            "status": "running",
            "last_tool": message.last_tool_name,
            "summary": None,
            "workflow_name": None,
            "workflow": _workflow_agents(message.data),
        }]
    if isinstance(message, TaskUpdatedMessage):
        # TaskUpdatedMessage.patch is a delta dict containing only fields changed in this update.
        patch = message.patch
        phase = "done" if message.status in TERMINAL_TASK_STATUSES else "updated"
        task_type = patch["task_type"] if "task_type" in patch and isinstance(patch["task_type"], str) else None
        tool_use_id = patch["tool_use_id"] if "tool_use_id" in patch and isinstance(patch["tool_use_id"], str) else None
        description = patch["description"] if "description" in patch and isinstance(patch["description"], str) else None
        last_tool = patch["last_tool_name"] if "last_tool_name" in patch and isinstance(patch["last_tool_name"], str) else None
        summary = patch["summary"] if "summary" in patch and isinstance(patch["summary"], str) else None
        if summary is None and "error" in patch and isinstance(patch["error"], str):
            summary = patch["error"]
        return [{
            "type": "task",
            "phase": phase,
            "task_id": message.task_id,
            "task_type": task_type,
            "tool_use_id": tool_use_id,
            "description": description,
            "status": message.status,
            "last_tool": last_tool,
            "summary": summary,
            "workflow_name": None,
            "workflow": None,
        }]
    if isinstance(message, TaskNotificationMessage):
        return [{
            "type": "task",
            "phase": "done",
            "task_id": message.task_id,
            "task_type": None,
            "tool_use_id": message.tool_use_id,
            "description": None,
            "status": message.status,
            "last_tool": None,
            "summary": message.summary,
            "workflow_name": None,
            "workflow": None,
        }]
    if isinstance(message, StreamEvent):
        # Only produced when include_partial_messages is on (voice). Text deltas of the main agent only.
        if message.parent_tool_use_id is not None:
            return []
        ev = message.event
        if ev["type"] == "content_block_start" and ev["content_block"]["type"] == "text":
            return [{"type": "delta", "text": "", "new_block": True}]
        if ev["type"] == "content_block_delta" and ev["delta"]["type"] == "text_delta":
            return [{"type": "delta", "text": ev["delta"]["text"], "new_block": False}]
        return []
    if isinstance(message, SystemMessage):
        return _system_events(message)
    if isinstance(message, RateLimitEvent):
        text = _limit_text(message.rate_limit_info)
        return [] if text is None else [{"type": "note", "text": text}]
    return [{"type": "other", "agent": None, "kind": type(message).__name__}]


def _system_events(message: SystemMessage) -> list[dict]:
    data = message.data
    if message.subtype == "api_retry":
        # usage_limit is set only while the CLI waits for the account's limit to reset.
        if "usage_limit" in data:
            return [{"type": "retry", "text": f"Waiting for the usage limit to reset{_reset_time(data['usage_limit']['resets_at'])}"}]
        # null for a request that got no answer at all.
        cause = "no connection" if data["error_status"] is None else f"error {data['error_status']}"
        return [{"type": "retry", "text": f"Retrying, attempt {data['attempt']} of {data['max_retries']} ({cause})"}]
    if message.subtype == "compact_boundary":
        meta = data["compact_metadata"]
        before = _token_count(meta["pre_tokens"])
        # The CLI does not always count what is left.
        text = f"from {before} to {_token_count(meta['post_tokens'])}" if "post_tokens" in meta else f"at {before}"
        return [{"type": "note", "text": f"Conversation compacted {text} tokens"}]
    if message.subtype == "model_refusal_fallback":
        return [{"type": "note", "text": data["content"]}]
    return []


def _token_count(count: int) -> str:
    return str(count) if count < 1000 else f"{round(count / 1000)}k"


def _reset_time(at: int) -> str:
    return datetime.fromtimestamp(at, load_config().timezone).strftime(" on %b %d at %H:%M")


_LIMIT_NAMES = {"five_hour": "5-hour ", "seven_day": "weekly ", "seven_day_opus": "weekly Opus ", "seven_day_sonnet": "weekly Sonnet "}


def _limit_text(info: RateLimitInfo) -> str | None:
    if info.status == "allowed":
        return None
    # The CLI does not always name the limit, and can name new ones.
    name = f"{_LIMIT_NAMES[info.rate_limit_type]}usage limit" if info.rate_limit_type in _LIMIT_NAMES else "usage limit"
    resets = "" if info.resets_at is None else f" It resets{_reset_time(info.resets_at)}."
    return f"The account {'is close to' if info.status == 'allowed_warning' else 'has reached'} its {name}.{resets}"


WARM_CHANNELS: frozenset[str] = frozenset({"voice", "telegram", "web"})
WARM_IDLE_SECONDS = 900.0
WARM_MAX_CLIENTS = 4
# The CLI sends the suggestion about 2 s after the result, and none at all when it has no idea.
SUGGESTION_SECONDS = 20.0


@dataclass
class _WarmClient:
    conversation_id: str
    client: ClaudeSDKClient
    key: tuple
    active_turn: list["Turn"]
    idle_task: asyncio.Task
    # Reads the message the CLI expects next; None where nothing shows it.
    suggestion: asyncio.Task[str | None] | None = None


# Ordered oldest-used first (LRU); capped at WARM_MAX_CLIENTS.
_warm_clients: dict[str, _WarmClient] = {}


def _warm_key(
    conversation_id: str,
    session_id: str,
    profile: TurnProfile,
    options: ClaudeAgentOptions,
    prompt_path: Path,
) -> tuple:
    prompt_sha = hashlib.sha256(prompt_path.read_bytes()).hexdigest()
    mcp_json = json.dumps(options.mcp_servers, sort_keys=True)
    env_json = json.dumps(options.env, sort_keys=True)
    return (conversation_id, session_id, profile, prompt_sha, mcp_json, env_json, SUGGEST_FLAG in options.extra_args)


def _client_alive(client: ClaudeSDKClient) -> bool:
    transport = getattr(client, "_transport", None)
    proc = getattr(transport, "_process", None)
    return proc is None or proc.returncode is None


async def _read_suggestion(client: ClaudeSDKClient) -> str | None:
    try:
        async with asyncio.timeout(SUGGESTION_SECONDS):
            # The raw stream: the SDK's parser drops the message types it does not know, this one among them.
            async for message in client._query.receive_messages():
                if message["type"] == "prompt_suggestion":
                    return message["suggestion"]
    except TimeoutError:
        pass
    return None


async def _stop_suggestion(slot: _WarmClient) -> None:
    """Ends the read before anything else reads the client's stream."""
    if slot.suggestion is not None and not slot.suggestion.done():
        slot.suggestion.cancel()
        await asyncio.wait({slot.suggestion})


async def suggestion(conversation_id: str) -> str | None:
    """The message the CLI expects next in a conversation, waiting while it may still come. None once another turn has
    started, when the idle client is gone, and when the CLI had no idea."""
    slot = _warm_clients.get(conversation_id)
    if slot is None or slot.suggestion is None:
        return None
    # Not awaited itself: a page that goes away must not cancel it for the others.
    await asyncio.wait({slot.suggestion})
    return None if slot.suggestion.cancelled() else slot.suggestion.result()


async def _disconnect_slot(slot: _WarmClient) -> None:
    await _stop_suggestion(slot)
    cur = asyncio.current_task()
    if slot.idle_task is not cur and not slot.idle_task.done():
        slot.idle_task.cancel()
    try:
        await slot.client.disconnect()
    except Exception:
        log.exception("Failed to disconnect warm client for %s", slot.conversation_id)


async def _park_warm(slot: _WarmClient) -> None:
    prev = _warm_clients.pop(slot.conversation_id, None)
    if prev is not None:
        await _disconnect_slot(prev)
    _warm_clients[slot.conversation_id] = slot
    while len(_warm_clients) > WARM_MAX_CLIENTS:
        oldest_id = next(iter(_warm_clients))
        await _disconnect_slot(_warm_clients.pop(oldest_id))


async def close_warm_client(conversation_id: str) -> bool:
    """Closes the idle CLI client kept for a conversation, which holds its history in memory. False: none was."""
    slot = _warm_clients.pop(conversation_id, None)
    if slot is None:
        return False
    await _disconnect_slot(slot)
    return True


async def close_warm_clients() -> None:
    """Closes all idle warm CLI clients (called on service shutdown)."""
    slots = list(_warm_clients.values())
    _warm_clients.clear()
    for slot in slots:
        await _disconnect_slot(slot)


async def _warm_idle_expire(slot: _WarmClient) -> None:
    await asyncio.sleep(WARM_IDLE_SECONDS)
    if _warm_clients.get(slot.conversation_id) is slot:
        _warm_clients.pop(slot.conversation_id, None)
        await _disconnect_slot(slot)


class Turn:
    def __init__(
        self,
        cfg: Config,
        conversation_id: str,
        session_id: str,
        resume_at: str | None,
        actor: Actor,
        channel: str,
        profile: TurnProfile,
        prompt: str,
        images: list[dict],
        conversation: Path,
        own_chat: bool = False,
    ) -> None:
        self.cfg = cfg
        self.conversation_id = conversation_id
        self.session_id = session_id
        self.resume_at = resume_at
        self.actor = actor
        self.channel = channel
        self.profile = profile
        self.prompt = prompt
        self.images = images
        self.conversation = conversation
        self.own_chat = own_chat
        self.started_at: float = time.time()
        self.client: ClaudeSDKClient | None = None
        self.ready = asyncio.Event()
        self.pending: list[tuple[str, list[dict], dict]] = []
        self.in_flight = False
        self.interrupting = False
        self.stopping = False
        # Ids of the CLI's background tasks (a Workflow; on web also a shell command or a worker) that are still
        # running. The CLI wakes the model when one finishes and answers again, so the turn ends only at a result that
        # leaves none running, or when a person stops the last one (silent).
        self.background: set[str] = set()
        # True from a result that left tasks running until the CLI wakes the model or a message is steered in.
        self.waiting = False
        # Ids of subagent tasks; of the tasks a person stopped; and of those whose stop does not wake the model: the
        # CLI answers the stop of a subagent, not that of a shell command or a workflow.
        self.subagents: set[str] = set()
        self.stopped: set[str] = set()
        self.silent: set[str] = set()
        # What each workflow last reported of its agents, by task id and agent index. The CLI lists all of them
        # in every progress message; an event keeps only the ones that changed.
        self.workflow_agents: dict[str, dict[int, dict]] = {}
        # User events of messages steered in while the turn waited for background tasks; stored at the next message.
        self.taken: list[dict] = []
        self.finished = False
        self.failed: BaseException | None = None

    async def _switch_model(self, model: str) -> None:
        # Sticky for the rest of the conversation so steered messages and follow-up turns do not bounce back
        # and invalidate the prompt cache.
        await self.client.set_model(model)
        self.profile = replace(self.profile, model=model, sampling=None)
        db.set_conversation_model(self.conversation_id, model)
        db.update_turn_profile(self.conversation_id, model=model, served_model=None)
        db.touch_conversation(self.conversation_id, model)

    async def events(self) -> AsyncIterator[dict]:
        try:
            CLAUDE_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            active_turn: list[Turn] = [self]

            async def _dispatch_switch(model: str) -> None:
                await active_turn[0]._switch_model(model)

            options = _options(
                self.cfg,
                self.conversation_id,
                self.session_id,
                self.resume_at,
                self.actor,
                self.channel,
                self.profile,
                self.conversation,
                _dispatch_switch,
                self.own_chat,
            )
            prompt_path = self.conversation / "system_prompt.md"
            warm_channel = self.channel in WARM_CHANNELS
            can_reuse = warm_channel and self.resume_at is None
            key = _warm_key(self.conversation_id, self.session_id, self.profile, options, prompt_path) if warm_channel else None

            slot = _warm_clients.pop(self.conversation_id, None)
            if slot is not None and can_reuse and slot.key == key and _client_alive(slot.client):
                if not slot.idle_task.done():
                    slot.idle_task.cancel()
                await _stop_suggestion(slot)
                slot.active_turn[0] = self
                active_turn = slot.active_turn
                client = slot.client
            else:
                if slot is not None:
                    await _disconnect_slot(slot)
                client = ClaudeSDKClient(options)
                await client.connect()

            self.client = client
            parked = False
            try:
                if self.stopping:
                    self.finished = True
                    yield {
                        "type": "result",
                        "subtype": "interrupted",
                        "is_error": False,
                        "errors": None,
                        "result": "",
                        "duration_ms": int((time.time() - self.started_at) * 1000),
                        "num_turns": 0,
                        "usage": None,
                        "total_cost_usd": None,
                        "interrupted": True,
                        "waiting": False,
                    }
                    return
                await client.query(_user_message(self.prompt, self.images))
                self.in_flight = True
                self.ready.set()
                answer = _Answer()
                if self.stopping:
                    await client.interrupt()
                try:
                    async for message in client.receive_messages():
                        taken, self.taken = self.taken, []
                        for user_event in taken:
                            yield user_event
                        if isinstance(message, SystemMessage) and message.subtype == "background_tasks_changed":
                            # "ambient" is set only on tasks that are not work, such as live-update watchers.
                            left = {task["task_id"] for task in message.data["tasks"] if not task.get("ambient")}
                            ended, self.background = self.background - left, left
                            if self.waiting and ended and not left and ended <= self.silent:
                                # No result comes after this, and the last one already gave the answer.
                                self.finished = True
                                return
                        if isinstance(message, TaskStartedMessage) and message.task_type == "local_agent":
                            self.subagents.add(message.task_id)
                        if (isinstance(message, TaskNotificationMessage) and message.status == "stopped"
                                and message.task_id in self.stopped - self.subagents):
                            self.silent.add(message.task_id)
                        if isinstance(message, SystemMessage) and message.subtype == "init":
                            self.waiting = False
                            new_session_id = message.data["session_id"]
                            if new_session_id != self.session_id or self.resume_at is not None:
                                self.session_id = new_session_id
                                self.resume_at = None
                                db.set_conversation_session(self.conversation_id, new_session_id, resume_at=None)
                            status.record_mcp_servers(message.data["mcp_servers"])
                            # Init can still list a server as pending and never carries the failure reason.
                            if any(server["status"] != "connected" for server in message.data["mcp_servers"]):
                                detailed = (await client.get_mcp_status())["mcpServers"]
                                status.record_mcp_servers(detailed)
                                for server in detailed:
                                    if server["status"] != "connected":
                                        # The SDK sets "error" only on a failed server.
                                        log.error(
                                            "MCP server %s is %s in conversation %s: %s",
                                            server["name"], server["status"], self.conversation_id, server.get("error"),
                                        )
                        # The gateway can serve a model under another name than the one asked for. "<synthetic>"
                        # marks the CLI's own error rows, which no model wrote.
                        if (isinstance(message, AssistantMessage) and message.parent_tool_use_id is None
                                and message.model != "<synthetic>"):
                            db.update_turn_profile(self.conversation_id, served_model=message.model)
                        events = [answer.take(event) for event in _browser_events(message, self.conversation)]
                        if not isinstance(message, ResultMessage):
                            for event in events:
                                if event["type"] == "task" and event["workflow"] is not None:
                                    known = self.workflow_agents.setdefault(event["task_id"], {})
                                    event["workflow"] = [a for a in event["workflow"] if known.get(a["index"]) != a]
                                    known.update((a["index"], a) for a in event["workflow"])
                                yield event
                            continue
                        self.in_flight = False
                        # The turn stays open after this result for a background task, and answers again
                        # when the task ends.
                        self.waiting = not self.stopping and not self.pending and bool(self.background)
                        yield events[0] | {
                            "interrupted": self.interrupting or self.stopping,
                            "waiting": self.waiting,
                        }
                        self.interrupting = False
                        if self.stopping:
                            self.pending = []
                            self.finished = True
                            return
                        if not self.pending and self.background:
                            continue
                        if self.stopping or not self.pending:
                            self.pending = []
                            self.finished = True
                            if warm_channel and not message.is_error and not db.is_resume_search(self.conversation_id):
                                final_key = _warm_key(
                                    self.conversation_id, self.session_id, self.profile, options, prompt_path
                                )
                                slot = _WarmClient(
                                    conversation_id=self.conversation_id,
                                    client=client,
                                    key=final_key,
                                    active_turn=active_turn,
                                    idle_task=None,  # type: ignore[arg-type]
                                    suggestion=asyncio.create_task(_read_suggestion(client)) if SUGGEST_FLAG in options.extra_args else None,
                                )
                                slot.idle_task = asyncio.create_task(_warm_idle_expire(slot))
                                await _park_warm(slot)
                                parked = True
                            return
                        steered, self.pending = self.pending, []
                        for _, _, user_event in steered:
                            yield user_event
                        # Set before the write, so a stop that lands during it still sends its interrupt.
                        self.in_flight = True
                        await client.query(_user_message(
                            "\n\n".join(prompt for prompt, _, _ in steered),
                            [image for _, images, _ in steered for image in images],
                        ))
                    raise RuntimeError("CLI stream ended without a result")
                except BaseException as e:
                    # Recorded before disconnect so nothing steers into the dying turn during teardown.
                    self.failed = e
                    raise
                finally:
                    # Once the stream is over there is no query left to interrupt: a stop does nothing and a
                    # steered message stays in pending, which the caller of events() stores with the failure.
                    self.in_flight = False
            finally:
                if not parked:
                    await client.disconnect()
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
        self.stopping = True
        if not self.ready.is_set():
            self.interrupting = True
            return
        await self._interrupt()

    async def stop_task(self, task_id: str) -> None:
        # Before the request: the CLI reports the end of the task ahead of its answer.
        self.stopped.add(task_id)
        await self.client.stop_task(task_id)

    async def background_task(self, tool_use_id: str) -> bool:
        """Moves the task the call waits on to the background. False when the call waits on none."""
        # The Python SDK has no method for this request; the TypeScript one has backgroundTasks().
        response = await self.client._query._send_control_request(
            {"subtype": "background_tasks", "tool_use_id": tool_use_id}
        )
        return response["backgrounded"]

    def terminate(self) -> None:
        """Sends SIGTERM to the CLI subprocess so disconnect() does not wait 5s for stdin EOF."""
        # client, _transport, and _process are None before connect() spawns the CLI or after disconnect().
        client = self.client
        if client is None:
            return
        transport = client._transport
        if transport is None:
            return
        proc = transport._process
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

    async def steer(self, prompt: str, images: list[dict], user_event: dict) -> None:
        await self.ready.wait()
        if self.failed is not None:
            # The turn died while starting: the message is not queued, so it is neither delivered nor stored.
            raise RuntimeError("the turn died before the message could be steered into it") from self.failed
        self.pending.append((prompt, images, user_event))
        if self.in_flight or not self.background:
            await self._interrupt()
            return
        # Between answers while a background task runs: the CLI is idle, so the message is sent now instead of
        # waiting at a result that comes only when the task ends.
        steered, self.pending = self.pending, []
        self.taken.extend(event for _, _, event in steered)
        self.in_flight = True
        self.waiting = False
        await self.client.query(_user_message(
            "\n\n".join(text for text, _, _ in steered),
            [image for _, batch, _ in steered for image in batch],
        ))
