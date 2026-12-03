import copy
import getpass
import sys

from pris.core.config import generate_session_secret, hash_password, load_config, save_raw_config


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

    pw_hash = hash_password(pw)
    raw = copy.deepcopy(cfg.raw)
    raw["users"][username]["password_hash"] = pw_hash
    # web.session_secret is optional until admin login is enabled; generate it on first password set.
    generated_secret = cfg.web.session_secret is None
    if generated_secret:
        raw["web"]["session_secret"] = generate_session_secret()
    save_raw_config(raw)

    print(f"Password updated for {username}.")
    if generated_secret:
        print("Generated web.session_secret.")
