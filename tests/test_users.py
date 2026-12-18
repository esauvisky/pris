import pytest

from pris.core import commands, users


def test_accounts_carry_one_admin_flag(admin, member):
    assert admin.is_admin and not member.is_admin
    assert admin.profile_path == "users/Ana.md"
    assert [u.name for u in users.list_users()] == ["Ana", "Bia"]


def test_system_actors():
    assert users.actor_for_id("cron").is_admin and users.actor_for_id("reflect").is_admin
    voice = users.actor_for_id("voice")
    assert not voice.is_admin and voice.profile_path is None
    with pytest.raises(ValueError):
        users.system_actor("somebody", is_admin=False)


@pytest.mark.parametrize("name", ["voice", "cron", "reflect", "", " x", "a/b", ".hidden"])
def test_reserved_and_bad_names_are_refused(name):
    with pytest.raises(ValueError):
        users.create_user(name, is_admin=False, telegram_id=None)


def test_last_admin_cannot_be_demoted_or_deleted(admin):
    with pytest.raises(ValueError, match="last admin"):
        users.set_admin(admin.id, False, acting_user_id=None)
    with pytest.raises(ValueError, match="last admin"):
        users.delete_user(admin.id, acting_user_id=None)


def test_admin_cannot_demote_or_delete_themselves(admin, member):
    users.set_admin(member.id, True, acting_user_id=admin.id)
    try:
        with pytest.raises(ValueError, match="your own"):
            users.set_admin(admin.id, False, acting_user_id=admin.id)
        with pytest.raises(ValueError, match="signed-in"):
            users.delete_user(admin.id, acting_user_id=admin.id)
    finally:
        users.set_admin(member.id, False, acting_user_id=admin.id)


def test_commands_by_role(admin, member):
    for_admin = {name for name, _ in commands.commands_for(users.actor_for_user(admin))}
    for_member = {name for name, _ in commands.commands_for(users.actor_for_user(member))}
    assert for_admin - for_member == {"model", "effort", "restart", "doctor"}
    assert "undo" not in for_admin and "retry" in for_member
