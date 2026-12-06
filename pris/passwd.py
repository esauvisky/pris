import getpass
import sys

from pris.core import users


def set_password(username: str, password: str | None = None) -> None:
    user = users.user_by_name(username)
    if user is None:
        raise KeyError(f"unknown user: {username}")

    # Interactive terminals prompt twice without echo; piped stdin reads one line for scripting.
    if password is not None:
        pw = password
    elif sys.stdin.isatty():
        pw = getpass.getpass(f"New password for {user.name}: ")
        confirm = getpass.getpass("Confirm password: ")
        if pw != confirm:
            raise ValueError("passwords do not match")
    else:
        pw = sys.stdin.readline().rstrip("\r\n")

    generated_secret = users.set_password(user.id, pw)

    print(f"Password updated for {user.name}.")
    if generated_secret:
        print("Generated web.session_secret.")


def add_user(name: str, preset: str, telegram_id: str | None) -> None:
    user = users.create_user(name, preset=preset, telegram_id=telegram_id)
    print(f"Created {user.name} ({user.id}) with the {preset} preset.")
