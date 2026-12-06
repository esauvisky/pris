import getpass
import sys

from pris.core import users
from pris.core.config import load_config, set_user_password


def set_password(username: str, password: str | None = None) -> None:
    cfg = load_config()
    user = cfg.user_by_name(username)
    if user is None:
        raise KeyError(f"unknown user: {username}")
    if user.role != "admin":
        raise ValueError(f"user {username!r} is not an admin (role: {user.role})")
    if cfg.web is None:
        raise ValueError("web is not configured")

    # Interactive terminals prompt twice without echo; piped stdin reads one line for scripting.
    if password is not None:
        pw = password
    elif sys.stdin.isatty():
        pw = getpass.getpass(f"New password for {username}: ")
        confirm = getpass.getpass("Confirm password: ")
        if pw != confirm:
            raise ValueError("passwords do not match")
    else:
        pw = sys.stdin.readline().rstrip("\r\n")
    if not pw:
        raise ValueError("password must not be empty")

    _, generated_secret = set_user_password(username, pw)

    print(f"Password updated for {username}.")
    if generated_secret:
        print("Generated web.session_secret.")


def add_user(name: str, preset: str, telegram_id: str | None) -> None:
    user = users.create_user(name, preset=preset, telegram_id=telegram_id)
    print(f"Created {user.name} ({user.id}) with the {preset} preset.")
