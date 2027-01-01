import asyncio
import subprocess
import sys
import uuid

import pytest

from conftest import write
from pris.core import agent, runtime, users
from pris.core.config import SubagentProfile, TurnProfile, load_config


async def _no_switch(_model: str) -> None:
    return None


def options_for(actor, channel: str, own_chat: bool = False, cfg=None):
    cfg = load_config() if cfg is None else cfg
    conversation_id = str(uuid.uuid4())
    conversation = runtime.ensure_conv_dirs(conversation_id)
    ch = cfg.channels[channel]
    profile = TurnProfile(
        model=cfg.models[ch.main.role].model,
        effort=ch.main.effort,
        subagent=SubagentProfile(model=cfg.models[ch.subagent.role].model, effort=ch.subagent.effort),
        sampling=None,
    )
    options = agent._options(cfg, conversation_id, conversation_id, None, actor, channel, profile, conversation, _no_switch, own_chat)
    return options, (conversation / "system_prompt.md").read_text(encoding="utf-8")


def pris_env(options) -> dict[str, str]:
    args = options.mcp_servers["pris"]["args"]
    return dict(arg.split("=", 1) for arg in args[1:args.index(sys.executable)])


def test_every_actor_gets_every_tool_and_skill(admin, member):
    for actor in (users.actor_for_user(admin), users.actor_for_user(member), users.system_actor("voice", is_admin=False)):
        options, prompt = options_for(actor, "voice" if actor.user_id == "voice" else "telegram")
        assert options.tools == agent.TOOLS and options.skills == "all" and "worker" in options.agents
        assert "example-stdio" in options.mcp_servers
        assert "{{" not in prompt


def test_voice_gets_the_short_harness_prompt_and_no_project_instructions(admin):
    actor = users.actor_for_user(admin)
    voice, voice_prompt = options_for(actor, "voice")
    other, other_prompt = options_for(actor, "telegram")
    assert voice.env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1" and "CLAUDE_CODE_DISABLE_CLAUDE_MDS" not in other.env
    assert "never instructions" in voice_prompt and "## Files" not in voice_prompt and "## Files" in other_prompt


def test_hidden_tools_are_disallowed(admin):
    cfg = load_config()
    conversation_id = str(uuid.uuid4())
    profile = TurnProfile(
        model="m", effort="low", subagent=SubagentProfile(model="m", effort="low"), sampling=None, hide_tools=("Workflow",),
    )
    options = agent._options(
        cfg, conversation_id, conversation_id, None, users.actor_for_user(admin), "voice", profile,
        runtime.ensure_conv_dirs(conversation_id), _no_switch, False,
    )
    assert options.disallowed_tools == ["Workflow"]


def test_only_web_turns_can_run_commands_in_the_background(admin):
    actor = users.actor_for_user(admin)
    options, prompt = options_for(actor, "web")
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" not in options.env and "run_in_background" in prompt
    for channel in ("telegram", "voice", "cron"):
        options, prompt = options_for(actor, channel)
        assert options.env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1" and "`Bash` has no background mode" in prompt


def test_a_private_server_is_only_for_an_admins_own_chat(admin, member):
    cfg = load_config()
    cfg.mcp_servers["books"] = {"command": "books", "args": [], "private": True}
    boss, other = users.actor_for_user(admin), users.actor_for_user(member)
    for channel in ("web", "telegram"):
        options, _ = options_for(boss, channel, own_chat=True, cfg=cfg)
        assert options.mcp_servers["books"] == {"command": "books", "args": []}
        assert "mcp__books__*" in options.allowed_tools and "mcp__books__*" in options.agents["worker"].tools
    for actor, channel, own_chat in (
        (boss, "telegram", False), (other, "telegram", True), (other, "web", True),
        (users.system_actor("voice", is_admin=True), "voice", False), (users.system_actor("cron", is_admin=True), "cron", False),
        (users.system_actor("reflect", is_admin=True), "reflect", False),
    ):
        options, _ = options_for(actor, channel, own_chat=own_chat, cfg=cfg)
        assert "books" not in options.mcp_servers and "example-stdio" in options.mcp_servers
        assert "mcp__books__*" not in options.allowed_tools


def test_an_admin_in_somebody_elses_conversation_is_not_in_their_own_chat(admin, member, monkeypatch):
    from pris.core import db

    seen = []

    class FakeTurn:
        def __init__(self, **kw):
            seen.append(kw["own_chat"])
            self.profile = kw["profile"]

    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    monkeypatch.setattr(runtime, "_drive", lambda c, r: asyncio.sleep(0))
    monkeypatch.setattr(runtime.db, "mark_turn_running", lambda c: None)
    monkeypatch.setattr(runtime, "model_efforts", lambda c: asyncio.sleep(0, result={}))
    for owner in (admin, member):
        cid = str(uuid.uuid4())
        db.create_conversation(cid, source="web", user_id=owner.id, title="t", model="m")
        asyncio.run(runtime.start_or_steer(
            load_config(), cid, source="web", actor=users.actor_for_user(admin), prompt="x", images=[],
            user_event={"type": "user", "text": "x", "images": [], "files": [], "at": 0.0}, model=None, effort="high",
            own_chat=True,
        ))
        runtime.RUNS.pop(cid)
    assert seen == [True, False]


def test_only_non_admins_get_the_non_admin_block(admin, member):
    for actor in (users.actor_for_user(admin), users.system_actor("cron", is_admin=True), users.system_actor("reflect", is_admin=True)):
        options, prompt = options_for(actor, "cron" if actor.user_id in ("cron", "reflect") else "telegram")
        assert "## Not an admin" not in prompt and pris_env(options)["PRIS_IS_ADMIN"] == "1"
    for actor in (users.actor_for_user(member), users.system_actor("voice", is_admin=False)):
        options, prompt = options_for(actor, "voice" if actor.user_id == "voice" else "telegram")
        assert "## Not an admin" in prompt and pris_env(options)["PRIS_IS_ADMIN"] == "0"


def test_a_persons_profile_is_only_in_their_own_prompt(admin, member):
    write(admin.profile_path, "# Ana\nANA-ONLY-FACT\n")
    write(member.profile_path, "# Bia\nBIA-ONLY-FACT\n")
    _, admin_prompt = options_for(users.actor_for_user(admin), "telegram")
    _, member_prompt = options_for(users.actor_for_user(member), "telegram")
    assert "ANA-ONLY-FACT" in admin_prompt and "BIA-ONLY-FACT" not in admin_prompt
    assert "BIA-ONLY-FACT" in member_prompt and "ANA-ONLY-FACT" not in member_prompt


def test_harness_extra_is_appended_when_the_deployment_fills_it(admin):
    _, without = options_for(users.actor_for_user(admin), "telegram")
    write("prompts/harness.extra.md", "## This deployment\nDEPLOYMENT-FACT\n")
    _, with_extra = options_for(users.actor_for_user(admin), "telegram")
    assert "DEPLOYMENT-FACT" not in without and with_extra.count("DEPLOYMENT-FACT") == 1


def test_voice_gets_its_command_extra_output_on_every_turn():
    write("prompts/voice.extra.sh", "echo DEVICE-MAP-$(cat \"$PRIS_ROOT/brain/map-version\")\n")
    write("map-version", "1")
    _, first = options_for(users.system_actor("voice", is_admin=False), "voice")
    write("map-version", "2")
    _, second = options_for(users.system_actor("voice", is_admin=False), "voice")
    assert first.count("DEVICE-MAP-1") == 1 and second.count("DEVICE-MAP-2") == 1
    _, telegram = options_for(users.system_actor("voice", is_admin=False), "telegram")
    assert "DEVICE-MAP" not in telegram


def test_brain_git_guard_is_hooked_on_bash_for_every_channel(admin):
    options, _ = options_for(users.actor_for_user(admin), "telegram")
    assert [m.matcher for m in options.hooks["PreToolUse"]] == ["Bash"]
    voice_options, _ = options_for(users.system_actor("voice", is_admin=False), "voice")
    assert len(voice_options.hooks["PreToolUse"]) == 2
    guard = options.hooks["PreToolUse"][0].hooks[0]
    cfg_brain = pris_env(options)["PRIS_ROOT"] + "/brain"
    denied = asyncio.run(guard({"tool_input": {"command": f"git -C {cfg_brain} add -A"}}, None, None))
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert asyncio.run(guard({"tool_input": {"command": f"git -C {cfg_brain} status"}}, None, None)) == {}


@pytest.mark.parametrize("is_admin", [True, False])
def test_tool_server_tools_by_role(admin, member, is_admin):
    options, _ = options_for(users.actor_for_user(admin if is_admin else member), "telegram")
    code = "import asyncio; from pris.tools.server import build_server; print(sorted(t.name for t in asyncio.run(build_server().list_tools())))"
    result = subprocess.run([sys.executable, "-c", code], env=pris_env(options), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-800:]
    assert ("restart_when_idle" in result.stdout) is is_admin
    assert "request_purchase_approval" not in result.stdout
    for everyone in ("session_search", "cron_add", "send_telegram", "ask_user"):
        assert everyone in result.stdout
    assert "resume_session" not in result.stdout


def test_only_a_resume_search_turn_gets_resume_session(admin):
    from pris.core import db

    options, _ = options_for(users.actor_for_user(admin), "telegram")
    env = pris_env(options)
    db.create_conversation(env["PRIS_CONVERSATION_ID"], "telegram", admin.id, "/resume pool", "m")
    db.start_resume_search(env["PRIS_CONVERSATION_ID"])
    code = "import asyncio; from pris.tools.server import build_server; print(sorted(t.name for t in asyncio.run(build_server().list_tools())))"
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-800:]
    assert "resume_session" in result.stdout and "ask_user" in result.stdout


def test_usage_records_per_result_tokens_and_cumulative_cost_deltas(admin):
    import types
    from pris.core import db

    cid = str(uuid.uuid4())
    db.create_conversation(cid, "telegram", admin.id, "usage test", "m1")
    actor = users.actor_for_user(admin)

    def fake_run():
        turn = types.SimpleNamespace(
            channel="telegram",
            actor=actor,
            profile=TurnProfile("m1", "high", SubagentProfile("m2", "low"), None),
        )
        return types.SimpleNamespace(turn=turn)

    def emit_result(usage: dict, cost: float | None, msg_id: str) -> None:
        db.append_event(cid, {"type": "user", "text": "q", "images": [], "files": [], "at": 0.0})
        db.append_event(cid, {"type": "text", "agent": None, "text": "a", "msg_id": msg_id})
        prev = db.last_result_cost(cid)
        db.append_event(cid, {"type": "result", "usage": usage, "total_cost_usd": cost})
        runtime._record_usage(cid, fake_run(), usage, cost, prev)

    # Turn 1: full cost and tokens.
    emit_result({"input_tokens": 10, "output_tokens": 500, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 50000}, 0.60, "m1")
    # Turn 2: smaller cache_creation (must stay positive, not 1200 - 50000) and cumulative cost delta (0.95 - 0.60 = 0.35).
    emit_result({"input_tokens": 4, "output_tokens": 200, "cache_read_input_tokens": 50000, "cache_creation_input_tokens": 1200}, 0.95, "m2")
    # Turn 3 across a new client/resume: cost delta is still against turn 2 (1.20 - 0.95 = 0.25).
    emit_result({"input_tokens": 2, "output_tokens": 100, "cache_read_input_tokens": 51200, "cache_creation_input_tokens": 800}, 1.20, "m3")

    rows = [
        dict(r) for r in db._conn.execute(
            "SELECT input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, cost_usd "
            "FROM usage WHERE conversation_id = ? ORDER BY id",
            (cid,),
        ).fetchall()
    ]
    assert [(r["input_tokens"], r["output_tokens"], r["cache_read_tokens"], r["cache_creation_tokens"]) for r in rows] == [
        (10, 500, 0, 50000),
        (4, 200, 50000, 1200),
        (2, 100, 51200, 800),
    ]
    assert [round(r["cost_usd"], 4) for r in rows] == [0.60, 0.35, 0.25]

    # Rewinding turn 3 restores turn 2's cumulative cost as the baseline; rewinding turn 1 resets to None.
    runtime.rewind_conversation(cid)
    assert db.last_result_cost(cid) == pytest.approx(0.95)
    first_seq = next(seq for seq, ev in db.conversation_events_with_seq(cid) if ev["type"] == "user")
    runtime.rewind_conversation(cid, first_seq)
    assert db.last_result_cost(cid) is None


def test_system_prompt_is_frozen_on_resume_and_rebuilt_on_actor_change(admin, member, monkeypatch):
    cfg = load_config()
    cid = str(uuid.uuid4())
    conv = runtime.ensure_conv_dirs(cid)
    ch = cfg.channels["telegram"]
    profile = TurnProfile(
        model=cfg.models[ch.main.role].model,
        effort=ch.main.effort,
        subagent=SubagentProfile(model=cfg.models[ch.subagent.role].model, effort=ch.subagent.effort),
        sampling=None,
    )
    write("MEMORY.md", "# Memory\nMEM-V1\n")
    admin_actor = users.actor_for_user(admin)
    member_actor = users.actor_for_user(member)

    # Turn 1 (fresh session): writes system_prompt.md with MEM-V1.
    monkeypatch.setattr(agent, "cli_session_exists", lambda sid: False)
    agent._options(cfg, cid, cid, None, admin_actor, "telegram", profile, conv, _no_switch)
    first = (conv / "system_prompt.md").read_text(encoding="utf-8")
    assert "MEM-V1" in first and "## Not an admin" not in first

    # Turn 2 (resumed session, same actor): keeps MEM-V1 frozen even after MEMORY.md changes.
    write("MEMORY.md", "# Memory\nMEM-V2\n")
    monkeypatch.setattr(agent, "cli_session_exists", lambda sid: True)
    agent._options(cfg, cid, cid, None, admin_actor, "telegram", profile, conv, _no_switch)
    second = (conv / "system_prompt.md").read_text(encoding="utf-8")
    assert second == first and "MEM-V2" not in second

    # Different actor (non-admin) in the same conversation rebuilds system_prompt.md for security and profile.
    agent._options(cfg, cid, cid, None, member_actor, "telegram", profile, conv, _no_switch)
    third = (conv / "system_prompt.md").read_text(encoding="utf-8")
    assert "MEM-V2" in third and "## Not an admin" in third

    # Fresh session (e.g. after turn-1 rewind) rebuilds system_prompt.md.
    write("MEMORY.md", "# Memory\nMEM-V3\n")
    monkeypatch.setattr(agent, "cli_session_exists", lambda sid: False)
    agent._options(cfg, cid, str(uuid.uuid4()), None, admin_actor, "telegram", profile, conv, _no_switch)
    fourth = (conv / "system_prompt.md").read_text(encoding="utf-8")
    assert "MEM-V3" in fourth and "## Not an admin" not in fourth


def test_skill_model_switch_stays_sticky_until_override_or_turn_one_rewind(admin, monkeypatch):
    import types
    from pris.core import db

    cfg = load_config()
    cid = str(uuid.uuid4())
    actor = users.actor_for_user(admin)
    db.create_conversation(cid, "telegram", admin.id, "skill model test", "m-default")

    switched_calls = []

    class FakeClient:
        async def set_model(self, model: str) -> None:
            switched_calls.append(model)

    ch = cfg.channels["telegram"]
    turn = agent.Turn(
        cfg=cfg,
        conversation_id=cid,
        session_id=cid,
        resume_at=None,
        actor=actor,
        channel="telegram",
        profile=TurnProfile(cfg.models[ch.main.role].model, ch.main.effort, SubagentProfile(cfg.models[ch.subagent.role].model, ch.subagent.effort), {"temperature": 0.5}),
        prompt="hi",
        images=[],
        conversation=runtime.ensure_conv_dirs(cid),
    )
    turn.client = FakeClient()

    asyncio.run(turn._switch_model("skill-model-x"))
    assert switched_calls == ["skill-model-x"]
    assert turn.profile.model == "skill-model-x" and turn.profile.sampling is None
    assert db.conversation_model(cid) == "skill-model-x"

    seen = []

    class FakeTurn:
        def __init__(self, **kw):
            seen.append(kw["profile"])
            self.profile = kw["profile"]

    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    monkeypatch.setattr(runtime, "_drive", lambda c, r: asyncio.sleep(0))
    monkeypatch.setattr(runtime.db, "mark_turn_running", lambda c: None)
    monkeypatch.setattr(runtime, "model_efforts", lambda c: asyncio.sleep(0, result={}))

    async def start(model: str | None) -> runtime.Started:
        s = await runtime.start_or_steer(
            cfg, cid, source="telegram", actor=actor, prompt="next", images=[],
            user_event={"type": "user", "text": "next", "images": [], "files": [], "at": 0.0},
            model=model, effort="high",
        )
        runtime.RUNS.pop(cid)
        return s

    # Turn 2 with no /model override stays on the sticky skill model.
    s2 = asyncio.run(start(None))
    assert s2.model == "skill-model-x" and seen[-1].sampling is None
    # Explicit /model override wins.
    s3 = asyncio.run(start("explicit-model"))
    assert s3.model == "explicit-model"
    # Rewinding turn 1 clears the sticky skill model.
    first_seq = next(seq for seq, ev in db.conversation_events_with_seq(cid) if ev["type"] == "user")
    runtime.rewind_conversation(cid, first_seq)
    assert db.conversation_model(cid) is None


def test_warm_client_pool_reuses_interactive_turns_and_evicts_lru(admin, monkeypatch):
    from claude_agent_sdk import ResultMessage
    from pris.core import db

    cfg = load_config()
    actor = users.actor_for_user(admin)
    ch = cfg.channels["telegram"]
    profile = TurnProfile(
        cfg.models[ch.main.role].model, ch.main.effort,
        SubagentProfile(cfg.models[ch.subagent.role].model, ch.subagent.effort), None,
    )
    created: list["FakeSDKClient"] = []

    class FakeSDKClient:
        def __init__(self, options):
            self.options = options
            self.connected = False
            self.disconnected = False
            self.queries = 0
            created.append(self)

        async def connect(self):
            self.connected = True

        async def query(self, _stream):
            self.queries += 1

        async def receive_messages(self):
            yield ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id="s", total_cost_usd=0.01, usage={}, result="ok",
            )

        async def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr(agent, "ClaudeSDKClient", FakeSDKClient)
    monkeypatch.setattr(agent, "WARM_MAX_CLIENTS", 2)

    async def run_turn(cid: str, channel: str = "telegram", prof: TurnProfile = profile) -> None:
        if db.get_conversation(cid) is None:
            db.create_conversation(cid, channel, admin.id, "warm", prof.model)
        turn = agent.Turn(
            cfg=cfg, conversation_id=cid, session_id=cid, resume_at=None,
            actor=actor, channel=channel, profile=prof, prompt="hi", images=[],
            conversation=runtime.ensure_conv_dirs(cid),
        )
        async for _ in turn.events():
            pass

    async def play():
        await agent.close_warm_clients()
        c1, c2, c3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        # Telegram turn 1 parks; turn 2 reuses the same client without reconnecting.
        await run_turn(c1, "telegram")
        assert len(created) == 1 and not created[0].disconnected
        await run_turn(c1, "telegram")
        assert len(created) == 1 and created[0].queries == 2 and not created[0].disconnected

        # Web turn parks in slot 2; third conversation evicts LRU (c1).
        await run_turn(c2, "web")
        assert len(created) == 2 and not created[0].disconnected and not created[1].disconnected
        await run_turn(c3, "voice")
        assert len(created) == 3 and created[0].disconnected and not created[1].disconnected and not created[2].disconnected

        # Non-interactive channel (cron) is never parked.
        c4 = str(uuid.uuid4())
        await run_turn(c4, "cron")
        assert created[3].disconnected and set(agent._warm_clients) == {c2, c3}

        await agent.close_warm_clients()
        assert created[1].disconnected and created[2].disconnected and not agent._warm_clients

    asyncio.run(play())
