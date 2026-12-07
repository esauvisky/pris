from pris.core import users


def add_user(name: str, preset: str, telegram_id: str | None) -> None:
    user = users.create_user(name, preset=preset, telegram_id=telegram_id)
    print(f"Created {user.name} ({user.id}) with the {preset} preset.")
