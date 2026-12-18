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


def options_for(actor, channel: str):
    cfg = load_config()
    conversation_id = str(uuid.uuid4())
    conversation = runtime.ensure_conv_dirs(conversation_id)
    ch = cfg.channels[channel]
    profile = TurnProfile(
        model=cfg.models[ch.main.role].model,
        effort=ch.main.effort,
        subagent=SubagentProfile(model=cfg.models[ch.subagent.role].model, effort=ch.subagent.effort),
        sampling=None,
    )
    options = agent._options(cfg, conversation_id, conversation_id, None, actor, channel, profile, conversation, _no_switch)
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


@pytest.mark.parametrize("is_admin,has,lacks", [
    (True, "restart_when_idle", "request_purchase_approval"),
    (False, "request_purchase_approval", "restart_when_idle"),
])
def test_tool_server_tools_by_role(admin, member, is_admin, has, lacks):
    options, _ = options_for(users.actor_for_user(admin if is_admin else member), "telegram")
    code = "import asyncio; from pris.tools.server import build_server; print(sorted(t.name for t in asyncio.run(build_server().list_tools())))"
    result = subprocess.run([sys.executable, "-c", code], env=pris_env(options), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-800:]
    assert has in result.stdout and lacks not in result.stdout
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
