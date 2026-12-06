"""Permission catalog: every permission a user can hold, the presets that fill them, and the checks built on them.
Imports nothing from pris at module level: pris.core.config imports this module."""
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass

Value = bool | int | float | None

GROUPS: tuple[tuple[str, str], ...] = (
    ("access", "Access"),
    ("memory", "Memory and persona"),
    ("automation", "Automation and messaging"),
    ("home", "Home"),
    ("shopping", "Shopping and money"),
    ("infrastructure", "Infrastructure"),
    ("web", "Web and skills"),
)
PRESET_NAMES: tuple[str, ...] = ("admin", "trusted", "guest")
# The skill checklist each preset fills in: "all" also covers skills created later.
PRESET_SKILLS: dict[str, str | list[str]] = {"admin": "all", "trusted": "all", "guest": []}

SHELL_TOOLS: tuple[str, ...] = ("Bash", "Read", "Write", "Edit", "Grep", "Glob", "Agent")
WEB_TOOLS: tuple[str, ...] = ("WebSearch", "WebFetch")
ALL_TOOLS: tuple[str, ...] = SHELL_TOOLS + WEB_TOOLS + ("Skill",)

_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RULE_HEAD_RE = re.compile(r"## (\w+)")


@dataclass(frozen=True)
class Permission:
    key: str
    group: str          # an id from GROUPS
    label: str
    type: str           # "bool" | "number" (number: an amount >= 0, or None for no limit)
    enforcement: str    # "lock" (the harness decides) | "rule" (a sentence in the system prompt) | "both"
    needs: str | None   # key of the bool permission that must be on for this one to have any effect
    admin: Value
    trusted: Value
    guest: Value


def _p(key, group, label, enforcement, admin, trusted, guest, *, type="bool", needs=None) -> Permission:
    return Permission(key, group, label, type, enforcement, needs, admin, trusted, guest)


CATALOG: tuple[Permission, ...] = (
    _p("web_chat", "access", "Chat on the web UI", "lock", True, True, True),
    _p("telegram_chat", "access", "Chat via Telegram", "lock", True, True, False),
    _p("admin_panel", "access", "Access the admin panel", "lock", True, False, False),
    _p("manage_users", "access", "Add users and edit permissions", "lock", True, False, False, needs="admin_panel"),
    _p("choose_model", "access", "Choose model and effort", "lock", True, False, False),
    _p("restart", "access", "Restart Pris", "lock", True, False, False),

    _p("learn_from_chats", "memory", "Pris learns from this user's conversations", "lock", True, True, False),
    _p("household_memory", "memory", "Pris uses household memory when talking to them", "lock", True, True, False),
    _p("edit_memory", "memory", "Change MEMORY.md and memory topics", "lock", True, False, False),
    _p("edit_persona", "memory", "Change SOUL.md and IDENTITY.md", "lock", True, False, False),
    _p("edit_own_profile", "memory", "Edit their own profile file", "lock", True, True, False),
    _p("search_own", "memory", "Search their own past conversations", "lock", True, True, True),
    _p("search_all", "memory", "Search everyone's conversations", "lock", True, False, False),
    _p("edit_skills", "memory", "Create and edit skills", "lock", True, False, False),
    _p("edit_prompts", "memory", "Edit prompts", "lock", True, False, False),

    _p("reminders_own", "automation", "Create reminders and recurring events for themselves", "lock", True, True, False),
    _p("reminders_all", "automation", "Manage everyone's recurring events", "lock", True, False, False, needs="reminders_own"),
    _p("message_people", "automation", "Have Pris message other people on Telegram", "lock", True, True, False),
    _p("house_speaker", "automation", "Speak on the house speaker", "rule", True, True, False),

    _p("home_devices", "home", "Use home devices", "lock", True, True, True),
    _p("presence", "home", "See who is home", "rule", True, True, False),
    _p("cameras", "home", "View cameras", "rule", True, False, False),
    _p("home_config", "home", "Change home automation rules and config", "rule", True, False, False),

    _p("product_research", "shopping", "Research products and prices", "rule", True, True, True),
    _p("purchases", "shopping", "Make purchases", "rule", True, True, False),
    _p("purchase_limit", "shopping", "Limit without confirmation (number, BRL)", "both", None, 0, 0, type="number", needs="purchases"),
    _p("logged_in_browser", "shopping", "Use the logged-in browser accounts", "both", True, True, False),
    _p("inventory_read", "shopping", "Home inventory: look up", "rule", True, True, False, needs="shell"),
    _p("inventory_edit", "shopping", "Home inventory: edit", "rule", True, True, False, needs="shell"),
    _p("paid_generation", "shopping", "Paid generation (voices, images, music)", "both", True, False, False),

    _p("docker_inspect", "infrastructure", "Inspect docker containers", "rule", True, False, False, needs="shell"),
    _p("docker_manage", "infrastructure", "Start, stop and restart containers", "rule", True, False, False, needs="shell"),
    _p("logs", "infrastructure", "Read and analyze logs", "rule", True, False, False, needs="shell"),
    _p("proxy_domains", "infrastructure", "Domains and redirects on the reverse proxy", "rule", True, False, False, needs="shell"),
    _p("dns_router", "infrastructure", "DNS and router", "rule", True, False, False, needs="shell"),
    _p("ssh_machines", "infrastructure", "Reach other machines over SSH", "rule", True, False, False, needs="shell"),
    _p("shell", "infrastructure", "Server shell and files", "lock", True, True, False),
    _p("edit_pris", "infrastructure", "Change Pris's own code and config", "rule", True, False, False, needs="shell"),

    _p("web_search", "web", "Web search and reading pages", "lock", True, True, True),
    _p("uploads", "web", "Upload files and images", "lock", True, True, True),
    _p("learned_skills", "web", "Use learned skills", "lock", True, True, False),
)
BY_KEY: dict[str, Permission] = {p.key: p for p in CATALOG}
RULE_KEYS: tuple[str, ...] = tuple(p.key for p in CATALOG if p.enforcement != "lock")


def preset(name: str) -> dict[str, Value]:
    """A fresh permission map with the preset's value for every catalog key. ValueError on an unknown preset."""
    if name not in PRESET_NAMES:
        raise ValueError(f"unknown preset: {name!r}")
    return {p.key: getattr(p, name) for p in CATALOG}


def validate(raw) -> dict[str, Value]:
    """Checks a permission map: exactly the catalog keys, a bool for a bool key, a finite number >= 0 or None for
    a number key. Returns it in catalog order. ValueError names the first problem."""
    if not isinstance(raw, dict):
        raise ValueError("permissions must be an object")
    missing = [p.key for p in CATALOG if p.key not in raw]
    if missing:
        raise ValueError(f"permissions lack: {', '.join(missing)}")
    unknown = sorted(k for k in raw if k not in BY_KEY)
    if unknown:
        raise ValueError(f"unknown permissions: {', '.join(unknown)}")
    out: dict[str, Value] = {}
    for p in CATALOG:
        value = raw[p.key]
        if p.type == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"permission {p.key} must be true or false, found {value!r}")
        elif value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
        ):
            raise ValueError(f"permission {p.key} must be a number >= 0 or null, found {value!r}")
        out[p.key] = value
    return out


def validate_skills(raw) -> str | list[str]:
    """Checks a skill checklist: "all", or a list of distinct skill directory names. Returns it; a list comes back
    sorted. ValueError otherwise."""
    if raw == "all":
        return "all"
    if not isinstance(raw, list):
        raise ValueError('skills must be "all" or a list of skill names')
    for name in raw:
        if not isinstance(name, str) or _SKILL_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"invalid skill name: {name!r}")
    if len(set(raw)) != len(raw):
        raise ValueError("skills lists a name twice")
    return sorted(raw)


def allows(perms: Mapping[str, Value], key: str) -> bool:
    """Whether a bool permission is on and every permission it needs is on. ValueError for a number key."""
    p = BY_KEY[key]
    if p.type != "bool":
        raise ValueError(f"permission {key} is not a bool")
    if perms[key] is not True:
        return False
    return p.needs is None or allows(perms, p.needs)


def cli_tools(perms: Mapping[str, Value]) -> list[str]:
    """The CLI's built-in tools this permission map enables. Skill is always there: shipped skills are for everyone."""
    tools = ["Skill"]
    if allows(perms, "shell"):
        tools = [*SHELL_TOOLS, "Skill"]
    if allows(perms, "web_search"):
        tools += WEB_TOOLS
    return tools


def mcp_server_permission(spec: Mapping) -> str:
    """The permission an external MCP server entry asks for: its "permission" key, or "shell" without one."""
    # "permission" is an optional Pris-only key of an mcp_servers entry.
    return spec["permission"] if "permission" in spec else "shell"


def brain_path_permission(rel_path: str, own_profile: str | None) -> str | None:
    """The permission a turn needs to change this brain-relative POSIX path. None: only the admin panel writes it."""
    if rel_path == own_profile:
        return "edit_own_profile"
    if rel_path in ("SOUL.md", "IDENTITY.md"):
        return "edit_persona"
    if rel_path == "MEMORY.md" or rel_path.startswith("memory/"):
        return "edit_memory"
    if rel_path == "USER.md" or rel_path.startswith("users/"):
        return "manage_users"
    if rel_path == "skills/tiers.json" or rel_path.startswith(("skill-proposals/", "skills-archive/")):
        return None
    if rel_path.startswith("skills/"):
        return "edit_skills"
    if rel_path.startswith("prompts/"):
        return "edit_prompts"
    return "shell"


def may_change_brain_path(perms: Mapping[str, Value], rel_path: str, own_profile: str | None) -> bool:
    key = brain_path_permission(rel_path, own_profile)
    return key is not None and allows(perms, key)


def load_rules(limit: str) -> dict[str, dict[str, str]]:
    """Parses prompts/permission-rules.md into {key: {"allowed": sentence, "denied": sentence}}. KeyError when a
    rule key has no entry; ValueError on an unknown key, a repeated key or line, or a line that is neither."""
    from pris.core.config import load_prompt  # pris.core.config imports this module

    rules: dict[str, dict[str, str]] = {}
    key: str | None = None
    for line in load_prompt("permission-rules", limit=limit).splitlines():
        if not line.strip():
            continue
        head = _RULE_HEAD_RE.fullmatch(line.strip())
        if head is not None:
            key = head.group(1)
            if key not in RULE_KEYS:
                raise ValueError(f"permission-rules: {key} is not a rule permission")
            if key in rules:
                raise ValueError(f"permission-rules: {key} appears twice")
            rules[key] = {}
            continue
        kind, sep, sentence = line.partition(": ")
        if key is None or kind not in ("allowed", "denied") or not sep or not sentence.strip() or kind in rules[key]:
            raise ValueError(f"permission-rules: unexpected line: {line!r}")
        rules[key][kind] = sentence.strip()
    for rule_key in RULE_KEYS:
        if rule_key not in rules:
            raise KeyError(f"permission-rules has no entry for {rule_key}")
        if set(rules[rule_key]) != {"allowed", "denied"}:
            raise ValueError(f"permission-rules: {rule_key} needs one allowed and one denied line")
    return rules


def render_block(name: str, perms: Mapping[str, Value]) -> str:
    """The system prompt block for one person: prompts/permissions.md filled with the sentence of every rule."""
    from pris.core.config import load_prompt  # pris.core.config imports this module

    limit = perms["purchase_limit"]
    rules = load_rules("" if limit is None else f"{limit:.2f}")
    allowed: list[str] = []
    denied: list[str] = []
    for p in CATALOG:
        if p.enforcement == "lock":
            continue
        if p.type == "number":
            # The limit says nothing to somebody who may not buy at all.
            if not allows(perms, p.needs):
                continue
            on = perms[p.key] is None
        else:
            on = allows(perms, p.key)
        (allowed if on else denied).append(rules[p.key]["allowed" if on else "denied"])
    return load_prompt(
        "permissions",
        name=name,
        allowed="\n".join(f"- {s}" for s in allowed) if allowed else "- nothing",
        denied="\n".join(f"- {s}" for s in denied) if denied else "- nothing",
    )


def catalog_view() -> dict:
    """The catalog as JSON for the admin panel."""
    return {
        "groups": [{"id": gid, "label": label} for gid, label in GROUPS],
        "permissions": [
            {"key": p.key, "group": p.group, "label": p.label, "type": p.type,
             "enforcement": p.enforcement, "needs": p.needs}
            for p in CATALOG
        ],
        "presets": {name: preset(name) for name in PRESET_NAMES},
        "preset_skills": dict(PRESET_SKILLS),
    }
