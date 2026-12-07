from pris.core import users


def add_user(name: str, role: str, telegram_id: str | None) -> None:
    if role not in ("admin", "user"):
        raise ValueError(f"role must be admin or user, found {role!r}")
    user = users.create_user(name, is_admin=role == "admin", telegram_id=telegram_id)
    print(f"Created {user.name} ({user.id}) as {role}.")
