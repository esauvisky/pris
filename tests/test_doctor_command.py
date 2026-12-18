import asyncio

from pris.core import commands
from pris.core.config import load_config
from pris.core.users import Actor


def _actor(user, is_admin):
    return Actor(user.id, user.name, is_admin, user.profile_path)


def _run(actor):
    return asyncio.run(commands.execute_command(
        load_config(), "doctor", "", source="web", chat_key="web:doctor", active_conversation_id=None, actor=actor,
    ))


def test_doctor_starts_an_interactive_audit_in_a_new_session(admin):
    res = _run(_actor(admin, True))
    assert res.ok and res.turn is not None and res.turn.new_session
    assert "prompt-doctor" in res.turn.prompt and "interactive" in res.turn.prompt
    assert res.turn.user_event["text"] == "/doctor"


def test_doctor_is_admin_only(member):
    actor = _actor(member, False)
    assert "doctor" not in {name for name, _ in commands.commands_for(actor)}
    res = _run(actor)
    assert not res.ok and res.turn is None
