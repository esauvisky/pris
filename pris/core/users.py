"""Accounts: the people and built-in entries a turn can run as, stored in the users table."""
import json
import re
import time
import uuid
from dataclasses import dataclass

from pris.core import brain, db
from pris.core import permissions as catalog
from pris.core.config import BRAIN_DIR, Config, ensure_session_secret, hash_password, load_config
from pris.core.permissions import Value

VOICE_ID = "voice"
GUEST_ID = "guest"
BUILTIN_LABELS: dict[str, str] = {"voice": "Voice speaker", "guest": "Unlinked guests"}
# Turns that are not a person's: no row is read for them and they get no permission block.
SYSTEM_IDS: frozenset[str] = frozenset({"cron", "reflect"})
RESERVED_NAMES: frozenset[str] = frozenset({"voice", "guest", "cron", "reflect"})
NAME_MAX = 40

_TELEGRAM_ID_RE = re.compile(r"[0-9]+")
_NUMERIC_TARGET_RE = re.compile(r"(-?\d+)(?::(\d+))?")


@dataclass(frozen=True)
class User:
    id: str
    name: str
    kind: str                           # "account" | "builtin"
    telegram_id: str | None
    password_hash: str | None
    permissions: dict[str, Value]       # validated: every catalog key
    skills: str | list[str]             # "all" or sorted names
    profile_path: str | None            # brain-relative POSIX path; None for built-ins
    created_at: float
    linked_at: float | None


@dataclass(frozen=True)
class Actor:
    user_id: str                        # the string stored in conversations, audit and usage
    name: str                           # Speaker in the prompt, brain commit subject, telegram-sender header
    permissions: dict[str, Value]
    skills: str | list[str]
    profile_path: str | None


def validate_name(name: str) -> str:
    """Returns name when it can be an account or session name. ValueError otherwise."""
    if not isinstance(name, str) or name != name.strip() or not (1 <= len(name) <= NAME_MAX):
        raise ValueError(f"name must be 1 to {NAME_MAX} characters with no space at either end")
    if name.startswith(".") or any(c in "/\\:" or ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError("name must not start with a dot or contain / \\ : or control characters")
    if name.casefold() in RESERVED_NAMES:
        raise ValueError(f"name {name!r} is reserved")
    return name


def _user(row: dict) -> User:
    # Validated on every read: a row that no longer matches the catalog fails loudly.
    return User(
        id=row["id"],
        name=row["name"],
        kind=row["kind"],
        telegram_id=row["telegram_id"],
        password_hash=row["password_hash"],
        permissions=catalog.validate(json.loads(row["permissions"])),
        skills=catalog.validate_skills(json.loads(row["skills"])),
        profile_path=row["profile_path"],
        created_at=row["created_at"],
        linked_at=row["linked_at"],
    )


def _is_admin(user: User) -> bool:
    # manage_users needs admin_panel, so allows() covers both.
    return user.kind == "account" and catalog.allows(user.permissions, "manage_users")


def list_users() -> list[User]:
    """Accounts by name, then the built-ins voice and guest."""
    return [_user(row) for row in db.list_user_rows()]


def get_user(user_id: str) -> User:
    row = db.get_user_row(user_id)
    if row is None:
        raise KeyError(user_id)
    return _user(row)


def user_by_name(name: str) -> User | None:
    """Case-insensitive, accounts and built-ins. None: there is no such user."""
    row = db.get_user_row_by_name_key(name.casefold())
    return None if row is None else _user(row)


def user_by_telegram_id(telegram_id: str | int) -> User | None:
    """The account with that Telegram id. None: nobody has it."""
    row = db.get_user_row_by_telegram_id(str(telegram_id))
    return None if row is None else _user(row)


def create_user(name: str, *, preset: str, telegram_id: str | None) -> User:
    """A new account with the preset's permissions and skill checklist and the profile users/<name>.md.
    ValueError on a bad name, preset or Telegram id; FileExistsError when the name or the Telegram id is taken."""
    validate_name(name)
    perms = catalog.preset(preset)
    # None: an account without Telegram.
    if telegram_id is not None and (not isinstance(telegram_id, str) or _TELEGRAM_ID_RE.fullmatch(telegram_id) is None):
        raise ValueError(f"telegram id must be a numeric string, found {telegram_id!r}")
    if db.get_user_row_by_name_key(name.casefold()) is not None:
        raise FileExistsError(f"user {name!r} already exists")
    if telegram_id is not None and db.get_user_row_by_telegram_id(telegram_id) is not None:
        raise FileExistsError(f"telegram id {telegram_id} belongs to another user")
    now = time.time()
    user_id = str(uuid.uuid4())
    profile_path = f"users/{name}.md"
    db.insert_user({
        "id": user_id,
        "name": name,
        "name_key": name.casefold(),
        "kind": "account",
        "telegram_id": telegram_id,
        "password_hash": None,
        "permissions": json.dumps(perms),
        "skills": json.dumps(catalog.PRESET_SKILLS[preset]),
        "profile_path": profile_path,
        "created_at": now,
        "linked_at": None if telegram_id is None else now,
    })
    profile = BRAIN_DIR / profile_path
    # A deleted account leaves its profile file: a new account of the same name takes it over.
    with brain.lock:
        if not profile.exists():
            profile.parent.mkdir(exist_ok=True)
            profile.write_text(f"# {name}\n", encoding="utf-8")
            brain.commit_admin(BRAIN_DIR, f"add profile {name}", paths=(profile_path,))
    return get_user(user_id)


def update_user(user_id: str, *, permissions: dict, skills: str | list[str], acting_user_id: str | None) -> User:
    """Replaces the permission map and the skill checklist of an account or a built-in. acting_user_id is the
    admin making the change (None from the CLI). KeyError on an unknown id; ValueError on an invalid map or
    checklist, when the acting admin would lose their own admin permissions, or when no admin would be left."""
    user = get_user(user_id)
    new_perms = catalog.validate(permissions)
    new_skills = catalog.validate_skills(skills)
    if _is_admin(user) and not catalog.allows(new_perms, "manage_users"):
        if acting_user_id == user_id:
            raise ValueError("cannot remove your own admin permissions")
        if not any(_is_admin(u) for u in list_users() if u.id != user_id):
            raise ValueError("cannot remove the last admin")
    db.update_user_row(user_id, permissions=json.dumps(new_perms), skills=json.dumps(new_skills))
    return get_user(user_id)


def rename_user(user_id: str, name: str) -> User:
    """Renames an account. A profile at users/<old name>.md moves to users/<new name>.md in one brain commit.
    KeyError on an unknown id; ValueError on a bad name, a built-in, or when a webhook hook runs as the user;
    FileExistsError when the name or the new profile path is taken."""
    user = get_user(user_id)
    if user.kind == "builtin":
        raise ValueError("a built-in user cannot be renamed")
    validate_name(name)
    cfg = load_config()
    # webhook is an optional config section. A hook names its user, so a rename would orphan the hook.
    hooks = [] if cfg.webhook is None else sorted(
        hook_name for hook_name, hook in cfg.webhook.hooks.items() if hook.user.casefold() == user.name.casefold())
    if hooks and name.casefold() != user.name.casefold():
        raise ValueError(f"webhook hook {', '.join(hooks)} runs as {user.name}: change the hook first")
    other = db.get_user_row_by_name_key(name.casefold())
    if other is not None and other["id"] != user_id:
        raise FileExistsError(f"user {name!r} already exists")
    columns = {"name": name, "name_key": name.casefold()}
    old_path = f"users/{user.name}.md"
    # Only a profile at its default place follows the name: another path (USER.md) was set by hand and stays.
    if user.profile_path == old_path and name != user.name:
        new_path = f"users/{name}.md"
        with brain.lock:
            if (BRAIN_DIR / new_path).exists():
                raise FileExistsError(f"profile {new_path} already exists")
            # The file exists once the account was created through create_user; a row made by hand may have none.
            if (BRAIN_DIR / old_path).exists():
                (BRAIN_DIR / old_path).rename(BRAIN_DIR / new_path)
                brain.commit_admin(BRAIN_DIR, f"rename profile {user.name} to {name}", paths=(old_path, new_path))
        columns["profile_path"] = new_path
    db.update_user_row(user_id, **columns)
    return get_user(user_id)


def set_telegram_id(user_id: str, telegram_id: str | None) -> User:
    """Links an account to a Telegram id, or unlinks it with None. KeyError on an unknown id; ValueError on a
    built-in or a non-numeric id; FileExistsError when another user has the id."""
    user = get_user(user_id)
    if user.kind == "builtin":
        raise ValueError("a built-in user has no Telegram link")
    # None unlinks; linked_at keeps the time of the last link.
    if telegram_id is None:
        db.update_user_row(user_id, telegram_id=None)
        return get_user(user_id)
    if not isinstance(telegram_id, str) or _TELEGRAM_ID_RE.fullmatch(telegram_id) is None:
        raise ValueError(f"telegram id must be a numeric string, found {telegram_id!r}")
    other = db.get_user_row_by_telegram_id(telegram_id)
    if other is not None and other["id"] != user_id:
        raise FileExistsError(f"telegram id {telegram_id} belongs to {other['name']}")
    db.update_user_row(user_id, telegram_id=telegram_id, linked_at=time.time())
    return get_user(user_id)


def set_password(user_id: str, password: str) -> bool:
    """Sets an account's admin panel password. Returns True when web.session_secret had to be generated.
    KeyError on an unknown id; ValueError on a built-in, an empty password, or when web is not configured."""
    user = get_user(user_id)
    if user.kind == "builtin":
        raise ValueError("a built-in user cannot have a password")
    password_hash = hash_password(password)
    generated_secret = ensure_session_secret()
    db.update_user_row(user_id, password_hash=password_hash)
    return generated_secret


def delete_user(user_id: str, *, acting_user_id: str | None) -> None:
    """Deletes an account; its profile file stays in the brain. Their cron jobs lose the owner and are disabled.
    KeyError on an unknown id; ValueError on a built-in, on the acting admin themselves, on the last admin,
    or when a webhook hook runs as the user."""
    user = get_user(user_id)
    if user.kind == "builtin":
        raise ValueError("a built-in user cannot be deleted")
    if acting_user_id == user_id:
        raise ValueError("cannot delete the signed-in user")
    if _is_admin(user) and not any(_is_admin(u) for u in list_users() if u.id != user_id):
        raise ValueError("cannot delete the last admin")
    cfg = load_config()
    # webhook is an optional config section. A hook names its user, so the hook has to move first.
    hooks = [] if cfg.webhook is None else sorted(
        hook_name for hook_name, hook in cfg.webhook.hooks.items() if hook.user.casefold() == user.name.casefold())
    if hooks:
        raise ValueError(f"webhook hook {', '.join(hooks)} runs as {user.name}: change the hook first")
    # The jobs stay, disabled and with no owner, until an admin reassigns them on the Cron page.
    db.orphan_cron_jobs(user_id)
    db.delete_user_row(user_id)


def actor_for_user(user: User) -> Actor:
    return Actor(user.id, user.name, user.permissions, user.skills, user.profile_path)


def system_actor(user_id: str) -> Actor:
    """The actor of a turn nobody asked for in person (cron, reflect): every permission, no profile."""
    if user_id not in SYSTEM_IDS:
        raise ValueError(f"not a system user id: {user_id!r}")
    return Actor(user_id, user_id, catalog.preset("admin"), "all", None)


def actor_for_id(user_id: str) -> Actor:
    """The actor a stored user id runs as. KeyError for a deleted account or an id from before the deploy."""
    # A system id has no row in users.
    if user_id in SYSTEM_IDS:
        return system_actor(user_id)
    # "session:<web_sessions.id>" is the stored id of a web session that was a guest when the row was written.
    if user_id.startswith("session:"):
        session_id = user_id.removeprefix("session:")
        row = db.get_web_session(session_id)
        if row is None:
            raise KeyError(user_id)
        # Linked since then: the session now runs as its account.
        if row["user_id"] is not None:
            return actor_for_user(get_user(row["user_id"]))
        return guest_actor(session_id, row["display_name"])
    return actor_for_user(get_user(user_id))


def display_name(user_id: str) -> str:
    """What the admin panel shows for a stored user id."""
    # "session:<web_sessions.id>": an unlinked web session. Without its row (an admin signed it out) the id is shown.
    if user_id.startswith("session:"):
        session = db.get_web_session(user_id.removeprefix("session:"))
        return user_id if session is None else f"{session['display_name']} (guest)"
    row = db.get_user_row(user_id)
    # No row: a system id (cron, reflect), a deleted account or an id from before the deploy. The id is shown.
    if row is None:
        return user_id
    if row["kind"] == "builtin":
        return BUILTIN_LABELS[user_id]
    return row["name"]


def admin_telegram_ids() -> list[int]:
    """Telegram ids of the admins (accounts with manage_users) that have one, by name. RuntimeError when none."""
    ids = [int(u.telegram_id) for u in list_users() if _is_admin(u) and u.telegram_id is not None]
    if not ids:
        raise RuntimeError("no account with manage_users has a Telegram id")
    return ids


def resolve_telegram_target(cfg: Config, target: str) -> tuple[int, int | None]:
    """(chat_id, topic_id) for '<chat_id>', '<chat_id>:<topic_id>', or an account's name. Only accounts with a
    Telegram id and the chat of telegram.home_channel can be targeted."""
    if cfg.telegram is None:
        raise RuntimeError("telegram is not configured")
    target = target.strip()
    numeric = _NUMERIC_TARGET_RE.fullmatch(target)
    if numeric is None:
        user = user_by_name(target)
        if user is None or user.telegram_id is None:
            raise ValueError(f"Telegram target {target!r} is not a user with a Telegram id")
        return int(user.telegram_id), None
    chat_id, topic_id = numeric.groups()
    allowed_chats = {u.telegram_id for u in list_users() if u.telegram_id is not None}
    allowed_chats.add(cfg.telegram.home_channel.partition(":")[0])
    if chat_id not in allowed_chats:
        raise ValueError(f"Telegram chat {chat_id} is neither a user nor telegram.home_channel")
    return int(chat_id), None if topic_id is None else int(topic_id)


def resolve_cron_deliver_target(cfg: Config, deliver_chat_id: str | None) -> str:
    """The stored form of a cron job's delivery target: None is telegram.home_channel; anything else goes
    through resolve_telegram_target. Without Telegram the target is required and stored as given."""
    # telegram is optional by design: validate and default against it when configured, else store the target as is.
    if cfg.telegram is not None:
        if deliver_chat_id is None:
            return cfg.telegram.home_channel
        chat_id, topic_id = resolve_telegram_target(cfg, deliver_chat_id)
        return str(chat_id) if topic_id is None else f"{chat_id}:{topic_id}"
    if deliver_chat_id is None:
        raise ValueError("deliver_chat_id is required when telegram is not configured")
    return deliver_chat_id


def guest_actor(session_id: str, display_name: str) -> Actor:
    """The actor of an unlinked web session: the visitor's name with the built-in guest user's permissions."""
    guest = get_user(GUEST_ID)
    return Actor(f"session:{session_id}", display_name, guest.permissions, guest.skills, None)


def create_linked_user(display_name: str, telegram_id: str) -> User:
    """The account a first Telegram link creates: the Guest preset plus Telegram chat, named after the web
    session. A name another user holds gets " 2", " 3", ... FileExistsError when the Telegram id is taken."""
    name = display_name
    n = 1
    # user_by_name returns None for a free name.
    while user_by_name(name) is not None:
        n += 1
        suffix = f" {n}"
        name = display_name[: NAME_MAX - len(suffix)].rstrip() + suffix
    user = create_user(name, preset="guest", telegram_id=telegram_id)
    return update_user(
        user.id,
        permissions={**user.permissions, "telegram_chat": True},
        skills=user.skills,
        acting_user_id=None,
    )
