import copy
import hashlib
import hmac
import json
import math
import os
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

PRIS_ROOT = Path(os.environ["PRIS_ROOT"])
CONFIG_PATH = PRIS_ROOT / "config.json"
ENV_PATH = PRIS_ROOT / ".env"
BRAIN_DIR = PRIS_ROOT / "brain"
SKILLS_DIR = BRAIN_DIR / "skills"
MEMORY_DIR = BRAIN_DIR / "memory"
SCRIPTS_DIR = BRAIN_DIR / "scripts"
PROMPTS_DIR = BRAIN_DIR / "prompts"
SHIPPED_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
SHIPPED_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
DATA_DIR = PRIS_ROOT / "data"
DB_PATH = DATA_DIR / "pris.db"
CONVERSATIONS_DIR = DATA_DIR / "conversations"
CLAUDE_CONFIG_DIR = DATA_DIR / "claude-config"
WORKSPACE_DIR = PRIS_ROOT / "workspace"

EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
AGENT_NAMES: tuple[str, ...] = ("chat", "voice", "cron", "reflect")
# Which agent profile a channel's turns use. Keys are the `source` values passed to start_or_steer.
CHANNEL_AGENT: dict[str, str] = {
    "web": "chat",
    "telegram": "chat",
    "voice": "voice",
    "webhook": "chat",
    "cron": "cron",
    "reflect": "reflect",
}
INTERACTIVE_CHANNELS: frozenset[str] = frozenset({"web", "telegram"})
USER_ROLES: tuple[str, ...] = ("admin", "user")
SECRET_MASK: str = "••••••••"
# Spoken at the start of every voice request before the turn runs (the voice client speaks the first sentence early).
DEFAULT_VOICE_OPENERS: tuple[str, ...] = (
    "[fast] Let me take a look at that now, give me just a moment and I'll tell you.",
    "[fast] Hmm, one moment, let me check that quickly and get back to you.",
    "[fast] Just a moment, let me see that with care and I'll get back to you.",
)
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    api_key: str


@dataclass(frozen=True)
class SubagentProfile:
    model: str
    effort: str  # one of EFFORTS


@dataclass(frozen=True)
class AgentProfile:
    model: str
    effort: str  # one of EFFORTS
    subagent: SubagentProfile


@dataclass(frozen=True)
class SessionResetConfig:
    at_hour: int
    idle_minutes: int


@dataclass(frozen=True)
class User:
    name: str
    role: str                  # one of USER_ROLES ("admin", "user")
    telegram_id: str | None    # positive integer string, or None when user has no Telegram account
    password_hash: str | None  # "scrypt$..." hash; allowed only when role == "admin"
    full_access: bool          # True = full agent; False = restricted tool set + own session_search


@dataclass(frozen=True)
class WebConfig:
    host: str
    port: int
    username: str
    session_secret: str | None
    title: str
    examples: tuple[str, ...]


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    home_channel: str


@dataclass(frozen=True)
class VoiceAnnounceConfig:
    url: str
    headers: dict[str, str]
    body: dict


@dataclass(frozen=True)
class VoiceConfig:
    host: str
    port: int
    api_key: str
    wait_seconds: float
    openers: tuple[str, ...]  # short openers spoken at the start of every voice request; one is picked at random
    announce: VoiceAnnounceConfig | None
    merge_seconds: float
    confirm_seconds: float
    follow_up: VoiceAnnounceConfig | None


@dataclass(frozen=True)
class BrowserConfig:
    novnc_url: str
    vnc_password: str | None


@dataclass(frozen=True)
class WebhookHookConfig:
    name: str
    token: str
    user: str
    full_access: bool
    prompt_template: str  # {{body}} is replaced with the request body text
    announce_to_telegram: bool


@dataclass(frozen=True)
class WebhookConfig:
    host: str
    port: int
    hooks: dict[str, WebhookHookConfig]


@dataclass(frozen=True)
class ReflectionConfig:
    enabled: bool
    at: str  # 24-hour "HH:MM" in cfg.timezone, e.g. "04:30"


@dataclass(frozen=True)
class SpeechConfig:
    groq_api_key: str | None
    groq_stt_model: str | None
    stt_language: str | None
    elevenlabs_api_key: str | None
    elevenlabs_voice_id: str | None
    elevenlabs_model_id: str | None


_KNOWN_SECTIONS = frozenset(
    {
        "timezone",
        "llm",
        "agents",
        "session_reset",
        "users",
        "web",
        "telegram",
        "voice",
        "webhook",
        "browser",
        "cron",
        "reflection",
        "speech",
        "mcp_servers",
    }
)
_HOOK_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
_REFLECTION_AT_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_SECRET_KEY_PARTS = ("password", "secret", "token", "api_key")


def _extra_section_secrets(obj) -> list[str]:
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and any(part in str(k).lower() for part in _SECRET_KEY_PARTS):
                out.append(v)
            elif isinstance(v, (dict, list)):
                out.extend(_extra_section_secrets(v))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_extra_section_secrets(item))
    return out


def _header_secrets(headers: dict) -> list[str]:
    out: list[str] = []
    for val in headers.values():
        if not isinstance(val, str):
            continue
        out.append(val)
        scheme, sep, token = val.partition(" ")
        if sep and scheme.lower() in ("bearer", "token", "basic"):
            out.append(token.strip())
    return out


def load_env_file(path: Path = ENV_PATH) -> dict[str, str]:
    """Parses an optional KEY=VALUE .env file. Ignores blank lines and # comments."""
    # .env is optional by design: instances with no external secrets do not need one.
    if not path.exists():
        return {}
    env: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, val = line.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError(f"Invalid .env line {lineno} in {path}")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        env[key] = val
    return env


@dataclass(frozen=True)
class Config:
    raw: dict
    timezone: ZoneInfo
    llm: LLMConfig
    agents: dict[str, AgentProfile]
    session_reset: SessionResetConfig
    users: dict[str, User]
    web: WebConfig | None
    telegram: TelegramConfig | None
    voice: VoiceConfig | None
    webhook: WebhookConfig | None
    browser: BrowserConfig | None
    cron_enabled: bool
    reflection: ReflectionConfig | None
    speech: SpeechConfig | None
    mcp_servers: dict[str, dict]

    def user_by_name(self, name: str) -> User | None:
        """Exact lookup by user name."""
        return self.users.get(name)

    def user_by_telegram_id(self, telegram_id: str | int) -> User | None:
        """Lookup by Telegram numeric user id (int or str)."""
        tid = str(telegram_id)
        for user in self.users.values():
            if user.telegram_id == tid:
                return user
        return None

    def resolve_telegram_target(self, target: str) -> tuple[int, int | None]:
        """(chat_id, topic_id) for '<chat_id>', '<chat_id>:<topic_id>', or a user's name.
        Only users with a telegram_id and the chat of telegram.home_channel can be targeted."""
        if self.telegram is None:
            raise RuntimeError("telegram is not configured")
        target = target.strip()
        numeric = re.fullmatch(r"(-?\d+)(?::(\d+))?", target)
        if numeric is None:
            matches = [
                u for u in self.users.values() if u.telegram_id is not None and u.name.casefold() == target.casefold()
            ]
            if len(matches) != 1:
                raise ValueError(f"Telegram target {target!r} matches {len(matches)} users with a telegram_id")
            return int(matches[0].telegram_id), None
        chat_id, topic_id = numeric.groups()
        allowed_chats = {u.telegram_id for u in self.users.values() if u.telegram_id is not None}
        allowed_chats.add(self.telegram.home_channel.partition(":")[0])
        if chat_id not in allowed_chats:
            raise ValueError(f"Telegram chat {chat_id} is neither a configured user nor telegram.home_channel")
        return int(chat_id), None if topic_id is None else int(topic_id)

    def admin_telegram_id(self) -> int:
        """Telegram user id of the first admin user with a telegram_id."""
        if self.telegram is None:
            raise RuntimeError("telegram is not configured")
        admins = [u for u in self.users.values() if u.role == "admin" and u.telegram_id is not None]
        if not admins:
            raise RuntimeError("no admin user with a telegram_id is configured")
        return int(admins[0].telegram_id)

    def child_env(self) -> dict[str, str]:
        env = load_env_file(ENV_PATH)
        env.update({
            "ANTHROPIC_BASE_URL": self.llm.base_url,
            "ANTHROPIC_API_KEY": self.llm.api_key,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # A turn ends at its result and the CLI is closed there, which kills whatever it left in the
            # background. Without this the CLI starts the worker subagent in the background by default: the
            # turn then ends with "the worker is still running" and its findings never arrive.
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "CLAUDE_CONFIG_DIR": str(CLAUDE_CONFIG_DIR),
            "PRIS_ROOT": str(PRIS_ROOT),
            "PRIS_BRAIN": str(BRAIN_DIR),
            "PRIS_WORKSPACE": str(WORKSPACE_DIR),
            "TZ": self.timezone.key,
        })
        if self.speech is not None and self.speech.groq_api_key is not None:
            env["GROQ_API_KEY"] = self.speech.groq_api_key
        return env

    def secret_values(self) -> tuple[str, ...]:
        """Known secret strings (>=8 chars) from config.json and .env to scrub from visible output."""
        candidates: list[str] = [self.llm.api_key]
        if self.web is not None and self.web.session_secret is not None:
            candidates.append(self.web.session_secret)
        for user in self.users.values():
            if user.password_hash is not None:
                candidates.append(user.password_hash)
        if self.telegram is not None:
            candidates.append(self.telegram.bot_token)
        if self.voice is not None:
            candidates.append(self.voice.api_key)
            if self.voice.announce is not None:
                candidates.extend(_header_secrets(self.voice.announce.headers))
            if self.voice.follow_up is not None:
                candidates.extend(_header_secrets(self.voice.follow_up.headers))
        if self.webhook is not None:
            candidates.extend(hook.token for hook in self.webhook.hooks.values())
        if self.browser is not None and self.browser.vnc_password is not None:
            candidates.append(self.browser.vnc_password)
        if self.speech is not None:
            if self.speech.groq_api_key is not None:
                candidates.append(self.speech.groq_api_key)
            if self.speech.elevenlabs_api_key is not None:
                candidates.append(self.speech.elevenlabs_api_key)
        for spec in self.mcp_servers.values():
            if "env" in spec and isinstance(spec["env"], dict):
                candidates.extend(v for v in spec["env"].values() if isinstance(v, str))
            if "headers" in spec and isinstance(spec["headers"], dict):
                candidates.extend(_header_secrets(spec["headers"]))
        candidates.extend(load_env_file(ENV_PATH).values())
        # Optional external sidecar sections preserved on disk in config.json.
        for key, section in self.raw.items():
            if key not in _KNOWN_SECTIONS:
                candidates.extend(_extra_section_secrets(section))
        unique = {s for s in candidates if len(s) >= 8}
        return tuple(sorted(unique, key=len, reverse=True))


def _parse_llm(raw_llm: dict) -> LLMConfig:
    return LLMConfig(
        base_url=raw_llm["base_url"].rstrip("/"),
        api_key=raw_llm["api_key"],
    )


def _parse_agents(raw_agents: dict) -> dict[str, AgentProfile]:
    if not isinstance(raw_agents, dict):
        raise ValueError("agents must be an object")
    # Every profile is required, also for a channel that is off: one rule checked at start.
    if set(raw_agents) != set(AGENT_NAMES):
        raise ValueError(f"agents must have exactly the keys {sorted(AGENT_NAMES)}, found {sorted(raw_agents)}")
    agents: dict[str, AgentProfile] = {}
    for name in AGENT_NAMES:
        raw = raw_agents[name]
        if not isinstance(raw, dict):
            raise ValueError(f"agents.{name} must be an object")
        for field in ("model", "effort", "subagent"):
            if field not in raw:
                raise ValueError(f"agents.{name}.{field} is required")
        raw_sub = raw["subagent"]
        if not isinstance(raw_sub, dict):
            raise ValueError(f"agents.{name}.subagent must be an object")
        for field in ("model", "effort"):
            if field not in raw_sub:
                raise ValueError(f"agents.{name}.subagent.{field} is required")
        for path, effort in (
            (f"agents.{name}.effort", raw["effort"]),
            (f"agents.{name}.subagent.effort", raw_sub["effort"]),
        ):
            if effort not in EFFORTS:
                raise ValueError(f"{path} must be one of {', '.join(EFFORTS)}, found {effort!r}")
        for path, model in (
            (f"agents.{name}.model", raw["model"]),
            (f"agents.{name}.subagent.model", raw_sub["model"]),
        ):
            # The SDK drops an empty model without a word: the turn would run on the CLI's default, the
            # worker on the main model.
            if not isinstance(model, str) or not model:
                raise ValueError(f"{path} must be a model id, found {model!r}")
        agents[name] = AgentProfile(
            model=raw["model"],
            effort=raw["effort"],
            subagent=SubagentProfile(model=raw_sub["model"], effort=raw_sub["effort"]),
        )
    return agents


def _parse_users(raw_users) -> dict[str, User]:
    if not isinstance(raw_users, dict) or not raw_users:
        raise ValueError("users must be a non-empty object")
    users: dict[str, User] = {}
    seen_names: set[str] = set()
    seen_tg_ids: set[str] = set()
    for name, raw_u in raw_users.items():
        if not isinstance(name, str) or not name or name.strip() != name:
            raise ValueError(f"invalid user name: {name!r}")
        folded = name.casefold()
        if folded in seen_names:
            raise ValueError(f"duplicate user name: {name!r}")
        seen_names.add(folded)
        if not isinstance(raw_u, dict):
            raise ValueError(f"users.{name} must be an object")
        role = raw_u["role"]
        if not isinstance(role, str) or role not in USER_ROLES:
            raise ValueError(f"users.{name}.role must be one of {', '.join(USER_ROLES)}, found {role!r}")
        full_access = raw_u["full_access"]
        if not isinstance(full_access, bool):
            raise ValueError(f"users.{name}.full_access must be a bool, found {full_access!r}")
        # telegram_id is optional by design: a user may have no Telegram account.
        telegram_id = raw_u["telegram_id"] if "telegram_id" in raw_u else None
        if telegram_id is not None:
            if not isinstance(telegram_id, str) or re.fullmatch(r"[0-9]+", telegram_id) is None:
                raise ValueError(f"users.{name}.telegram_id must be a numeric string, found {telegram_id!r}")
            if telegram_id in seen_tg_ids:
                raise ValueError(f"duplicate users.*.telegram_id: {telegram_id!r}")
            seen_tg_ids.add(telegram_id)
        # password_hash is optional by design on admin users (unset until `pris passwd`).
        password_hash = raw_u["password_hash"] if "password_hash" in raw_u else None
        if password_hash is not None:
            if role != "admin":
                raise ValueError(f"users.{name}.password_hash is only allowed on admin users")
            if not isinstance(password_hash, str) or not password_hash.startswith("scrypt$"):
                raise ValueError(f"users.{name}.password_hash must be a non-empty string starting with 'scrypt$'")
        users[name] = User(
            name=name,
            role=role,
            telegram_id=telegram_id,
            password_hash=password_hash,
            full_access=full_access,
        )
    return users


def _parse_web(raw_web: dict) -> WebConfig:
    # session_secret is optional by design (None until `pris init` or `pris passwd` generates it).
    session_secret = raw_web["session_secret"] if "session_secret" in raw_web else None
    if session_secret is not None and (not isinstance(session_secret, str) or len(session_secret) < 32):
        raise ValueError("web.session_secret must be a string of at least 32 characters")
    return WebConfig(
        host=raw_web["host"],
        port=int(raw_web["port"]),
        username=raw_web["username"],
        session_secret=session_secret,
        # title and examples are optional UI customization fields.
        title=raw_web["title"] if "title" in raw_web else "Pris",
        examples=tuple(raw_web["examples"]) if "examples" in raw_web else (),
    )


def _parse_telegram(raw_tg: dict) -> TelegramConfig:
    return TelegramConfig(
        bot_token=raw_tg["bot_token"],
        home_channel=str(raw_tg["home_channel"]),
    )


def _parse_voice_webhook(raw_hook: dict, path: str) -> VoiceAnnounceConfig:
    if not isinstance(raw_hook, dict) or "url" not in raw_hook or "body" not in raw_hook:
        raise ValueError(f"{path} must have url and body")
    return VoiceAnnounceConfig(
        url=raw_hook["url"],
        # headers is optional when the webhook requires none.
        headers={str(k): str(v) for k, v in raw_hook["headers"].items()} if "headers" in raw_hook else {},
        body=raw_hook["body"],
    )


def _voice_seconds(raw_voice: dict, field: str, default: float) -> float:
    if field not in raw_voice:
        return default
    seconds = float(raw_voice[field])
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"voice.{field} must be a finite number >= 0")
    return seconds


def _parse_openers(raw_voice: dict) -> tuple[str, ...]:
    # openers are optional by design: a single string or a list of strings; blank strings are dropped.
    raw = raw_voice["openers"] if "openers" in raw_voice else None
    if raw is None:
        return DEFAULT_VOICE_OPENERS
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ValueError("voice.openers must be a string or a list of strings")
    openers = tuple(x.strip() for x in raw if x.strip())
    if not openers:
        raise ValueError("voice.openers must contain at least one non-empty opener")
    return openers


def _parse_voice(raw_voice: dict) -> VoiceConfig:
    # announce is optional by design: when omitted, voice turns wait for completion instead of returning ack early.
    raw_ann = raw_voice["announce"] if "announce" in raw_voice else None
    # follow_up is optional by design: when omitted, a late answer that ends with a question is announced like any other.
    raw_follow_up = raw_voice["follow_up"] if "follow_up" in raw_voice else None
    return VoiceConfig(
        host=raw_voice["host"],
        port=int(raw_voice["port"]),
        api_key=raw_voice["api_key"],
        # wait_seconds is optional when announce is omitted; openers are optional (defaults below).
        wait_seconds=float(raw_voice["wait_seconds"]) if "wait_seconds" in raw_voice else 12.0,
        openers=_parse_openers(raw_voice),
        announce=None if raw_ann is None else _parse_voice_webhook(raw_ann, "voice.announce"),
        # merge_seconds and confirm_seconds are optional by design (voice debounce tuning).
        merge_seconds=_voice_seconds(raw_voice, "merge_seconds", 4.0),
        confirm_seconds=_voice_seconds(raw_voice, "confirm_seconds", 2.0),
        follow_up=None if raw_follow_up is None else _parse_voice_webhook(raw_follow_up, "voice.follow_up"),
    )


def _parse_webhook(raw_wh: dict, users: dict[str, User], telegram: TelegramConfig | None) -> WebhookConfig:
    if not isinstance(raw_wh["hooks"], dict) or not raw_wh["hooks"]:
        raise ValueError("webhook.hooks must be a non-empty object")
    hooks: dict[str, WebhookHookConfig] = {}
    for name, raw_hook in raw_wh["hooks"].items():
        path = f"webhook.hooks.{name}"
        if _HOOK_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"{path}: hook name must match [A-Za-z0-9_-]+")
        if not isinstance(raw_hook["token"], str) or not raw_hook["token"]:
            raise ValueError(f"{path}.token must be a non-empty string")
        if raw_hook["user"] not in users:
            raise ValueError(f"{path}.user {raw_hook['user']!r} is not in users")
        for flag in ("full_access", "announce_to_telegram"):
            if not isinstance(raw_hook[flag], bool):
                raise ValueError(f"{path}.{flag} must be a bool")
        if not isinstance(raw_hook["prompt_template"], str) or not raw_hook["prompt_template"]:
            raise ValueError(f"{path}.prompt_template must be a non-empty string")
        if raw_hook["announce_to_telegram"] and telegram is None:
            raise ValueError(f"{path}.announce_to_telegram requires telegram to be configured")
        hooks[name] = WebhookHookConfig(
            name=name,
            token=raw_hook["token"],
            user=raw_hook["user"],
            full_access=raw_hook["full_access"],
            prompt_template=raw_hook["prompt_template"],
            announce_to_telegram=raw_hook["announce_to_telegram"],
        )
    return WebhookConfig(host=raw_wh["host"], port=int(raw_wh["port"]), hooks=hooks)


def _parse_browser(raw_browser: dict) -> BrowserConfig:
    # vnc_password is optional by design: a noVNC server may need none.
    return BrowserConfig(
        novnc_url=raw_browser["novnc_url"],
        vnc_password=raw_browser["vnc_password"] if "vnc_password" in raw_browser else None,
    )


def _parse_speech(raw_speech: dict) -> SpeechConfig:
    # STT (Groq) and TTS (ElevenLabs) are independently optional within the speech section.
    groq_api_key = raw_speech["groq_api_key"] if "groq_api_key" in raw_speech else None
    groq_stt_model = raw_speech["groq_stt_model"] if groq_api_key is not None else raw_speech.get("groq_stt_model")
    # stt_language is optional by design: None lets Whisper auto-detect the spoken language.
    stt_language = raw_speech["stt_language"] if "stt_language" in raw_speech else None
    elevenlabs_api_key = raw_speech["elevenlabs_api_key"] if "elevenlabs_api_key" in raw_speech else None
    if elevenlabs_api_key is not None:
        elevenlabs_voice_id = raw_speech["elevenlabs_voice_id"]
        elevenlabs_model_id = raw_speech["elevenlabs_model_id"]
    else:
        elevenlabs_voice_id = raw_speech.get("elevenlabs_voice_id")
        elevenlabs_model_id = raw_speech.get("elevenlabs_model_id")
    return SpeechConfig(
        groq_api_key=groq_api_key,
        groq_stt_model=groq_stt_model,
        stt_language=stt_language,
        elevenlabs_api_key=elevenlabs_api_key,
        elevenlabs_voice_id=elevenlabs_voice_id,
        elevenlabs_model_id=elevenlabs_model_id,
    )


def _parse_reflection(raw_refl) -> ReflectionConfig:
    if not isinstance(raw_refl, dict):
        raise ValueError("reflection must be an object")
    if "enabled" not in raw_refl or not isinstance(raw_refl["enabled"], bool):
        raise ValueError("reflection.enabled must be a bool")
    if "at" not in raw_refl:
        raise ValueError("reflection.at is required")
    at = raw_refl["at"]
    if not isinstance(at, str) or _REFLECTION_AT_RE.fullmatch(at) is None:
        raise ValueError(f"reflection.at must be HH:MM (24-hour), found {at!r}")
    return ReflectionConfig(enabled=raw_refl["enabled"], at=at)


def _parse_config(raw: dict) -> Config:
    """Validates and builds Config from an in-memory dict (same logic load_config() uses today)."""
    # timezone is optional by design, defaulting to UTC.
    timezone = ZoneInfo(raw["timezone"] if "timezone" in raw else "UTC")
    # session_reset is optional by design.
    raw_reset = raw["session_reset"] if "session_reset" in raw else None
    if raw_reset is None:
        session_reset = SessionResetConfig(at_hour=12, idle_minutes=360)
    else:
        if not isinstance(raw_reset, dict) or "at_hour" not in raw_reset or "idle_minutes" not in raw_reset:
            raise ValueError("session_reset must have at_hour and idle_minutes")
        if (
            isinstance(raw_reset["at_hour"], bool)
            or isinstance(raw_reset["idle_minutes"], bool)
            or not isinstance(raw_reset["at_hour"], (int, str))
            or not isinstance(raw_reset["idle_minutes"], (int, str))
        ):
            raise ValueError("session_reset.at_hour and idle_minutes must be integers")
        at_hour = int(raw_reset["at_hour"])
        idle_minutes = int(raw_reset["idle_minutes"])
        if not (0 <= at_hour <= 23):
            raise ValueError(f"session_reset.at_hour must be between 0 and 23, found {at_hour}")
        if idle_minutes < 1:
            raise ValueError(f"session_reset.idle_minutes must be >= 1, found {idle_minutes}")
        session_reset = SessionResetConfig(at_hour=at_hour, idle_minutes=idle_minutes)
    users = _parse_users(raw["users"])
    # Channel and integration sections are optional by design: omitting one disables that channel/tool.
    raw_web = raw["web"] if "web" in raw else None
    raw_tg = raw["telegram"] if "telegram" in raw else None
    raw_voice = raw["voice"] if "voice" in raw else None
    raw_webhook = raw["webhook"] if "webhook" in raw else None
    raw_browser = raw["browser"] if "browser" in raw else None
    raw_cron = raw["cron"] if "cron" in raw else None
    # reflection is optional by design: omitting or setting it to null disables nightly reflection.
    raw_reflection = raw["reflection"] if "reflection" in raw else None
    raw_speech = raw["speech"] if "speech" in raw else None
    raw_mcp = raw["mcp_servers"] if "mcp_servers" in raw else None

    web = None if raw_web is None else _parse_web(raw_web)
    if web is not None and web.username not in users:
        raise ValueError(f"web.username {web.username!r} is not in users")

    mcp_servers: dict[str, dict] = {}
    if raw_mcp is not None:
        if not isinstance(raw_mcp, dict):
            raise ValueError("mcp_servers must be an object")
        for name, spec in raw_mcp.items():
            if str(name) == "pris":
                raise ValueError("mcp_servers cannot override the built-in 'pris' server")
            if not isinstance(spec, dict):
                raise ValueError(f"mcp_servers.{name} must be an object")
            if "subagent" in spec and not isinstance(spec["subagent"], bool):
                raise ValueError(f"mcp_servers.{name}.subagent must be a bool, found {spec['subagent']!r}")
            if "restricted" in spec and not isinstance(spec["restricted"], bool):
                raise ValueError(f"mcp_servers.{name}.restricted must be a bool, found {spec['restricted']!r}")
            mcp_servers[str(name)] = dict(spec)

    telegram = None if raw_tg is None else _parse_telegram(raw_tg)
    return Config(
        raw=raw,
        timezone=timezone,
        llm=_parse_llm(raw["llm"]),
        agents=_parse_agents(raw["agents"]),
        session_reset=session_reset,
        users=users,
        web=web,
        telegram=telegram,
        voice=None if raw_voice is None else _parse_voice(raw_voice),
        webhook=None if raw_webhook is None else _parse_webhook(raw_webhook, users, telegram),
        browser=None if raw_browser is None else _parse_browser(raw_browser),
        cron_enabled=False if raw_cron is None else bool(raw_cron["enabled"]),
        reflection=None if raw_reflection is None else _parse_reflection(raw_reflection),
        speech=None if raw_speech is None else _parse_speech(raw_speech),
        mcp_servers=mcp_servers,
    )


def load_config() -> Config:
    return _parse_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))


def hash_password(password: str) -> str:
    """Hashes password with stdlib hashlib.scrypt. Raises ValueError on empty password.
    Format: 'scrypt$<n>$<r>$<p>$<salt_hex>$<dk_hex>' (16-byte random salt, 32-byte key)."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verifies password against a 'scrypt$...' hash using hmac.compare_digest.
    Raises ValueError on malformed or unsupported hash format."""
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("unsupported password hash format")
    n = int(parts[1])
    r = int(parts[2])
    p = int(parts[3])
    if not re.fullmatch(r"[0-9a-fA-F]+", parts[4]) or not re.fullmatch(r"[0-9a-fA-F]+", parts[5]):
        raise ValueError("malformed password hash")
    salt = bytes.fromhex(parts[4])
    expected = bytes.fromhex(parts[5])
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=SCRYPT_MAXMEM,
        dklen=len(expected),
    )
    return hmac.compare_digest(dk, expected)


def generate_session_secret() -> str:
    """Returns a fresh 64-character hex secret (secrets.token_hex(32))."""
    return secrets.token_hex(32)


def _write_text_atomic_600(path: Path, payload: str) -> None:
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd != -1:
            os.close(fd)
        if tmp.exists():
            tmp.unlink()
        raise


def save_raw_config(raw: dict) -> None:
    """Atomically writes raw dict as UTF-8 JSON to CONFIG_PATH with mode 0o600
    (os.open + os.fchmod + fsync + os.replace via a sibling temp file)."""
    _write_text_atomic_600(CONFIG_PATH, json.dumps(raw, indent=2, ensure_ascii=False) + "\n")


def save_config(raw: dict) -> Config:
    """Validates raw via _parse_config(raw), writes CONFIG_PATH atomically (0o600) via
    save_raw_config(raw), and returns the parsed Config. Invalid raw raises before touching disk."""
    cfg = _parse_config(raw)
    save_raw_config(raw)
    return cfg


def scrub_secrets(text: str, secrets: Sequence[str]) -> str:
    """Replaces every secret in secrets (expected longest-first) with '[REDACTED]'."""
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


async def fetch_models(cfg: Config) -> list[str]:
    """GET {cfg.llm.base_url}/v1/models with Bearer cfg.llm.api_key (timeout 10s).
    Returns [m['id'] for m in r.json()['data']]. Shared by /model and /api/admin/models."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(
            f"{cfg.llm.base_url}/v1/models",
            headers={"Authorization": f"Bearer {cfg.llm.api_key}"},
        )
    r.raise_for_status()
    return [m["id"] for m in r.json()["data"]]


def resolve_cron_deliver_target(cfg: Config, deliver_chat_id: str | None) -> str:
    """Resolves a cron job delivery target (None -> cfg.telegram.home_channel when Telegram is
    configured; else cfg.resolve_telegram_target -> '<chat_id>' or '<chat_id>:<topic_id>').
    When cfg.telegram is None: requires non-None deliver_chat_id and returns it directly.
    Shared by pris.tools.cron and /api/admin/cron."""
    # telegram is optional by design: validate and default against it when configured, else store target directly.
    if cfg.telegram is not None:
        if deliver_chat_id is None:
            return cfg.telegram.home_channel
        chat_id, topic_id = cfg.resolve_telegram_target(deliver_chat_id)
        return str(chat_id) if topic_id is None else f"{chat_id}:{topic_id}"
    if deliver_chat_id is None:
        raise ValueError("deliver_chat_id is required when telegram is not configured")
    return deliver_chat_id


def set_user_password(username: str, password: str) -> tuple[Config, bool]:
    """Hashes password with hash_password() and stores users[username].password_hash.
    Generates web.session_secret when missing. Saves via save_config().
    Returns (new_cfg, generated_secret).
    Raises KeyError on unknown user; ValueError if role != 'admin', web is None, or password empty.
    Shared by pris.passwd and /api/admin/users/{name}/password."""
    cfg = load_config()
    user = cfg.user_by_name(username)
    if user is None:
        raise KeyError(f"unknown user: {username}")
    if user.role != "admin":
        raise ValueError(f"user {username!r} is not an admin (role: {user.role})")
    if cfg.web is None:
        raise ValueError("web is not configured")
    pw_hash = hash_password(password)
    raw = copy.deepcopy(cfg.raw)
    raw["users"][username]["password_hash"] = pw_hash
    # web.session_secret is optional until admin login is enabled; generate it on first password set.
    generated_secret = cfg.web.session_secret is None
    if generated_secret:
        raw["web"]["session_secret"] = generate_session_secret()
    return save_config(raw), generated_secret


def create_user(
    name: str,
    *,
    role: str,
    telegram_id: str | None,
    full_access: bool,
    password: str | None = None,
) -> Config:
    """Adds a user to config.json and saves via save_config().
    Normalizes empty telegram_id ('') to None.
    Raises FileExistsError if name (case-insensitive) already exists.
    If password is not None: requires role == 'admin', hashes it, and generates web.session_secret
    when web is configured and session_secret is None."""
    if not isinstance(name, str) or not name or name.strip() != name:
        raise ValueError(f"invalid user name: {name!r}")
    cfg = load_config()
    if any(existing.casefold() == name.casefold() for existing in cfg.users):
        raise FileExistsError(f"user {name!r} already exists")
    if telegram_id == "":
        telegram_id = None
    raw = copy.deepcopy(cfg.raw)
    entry: dict = {"role": role, "full_access": full_access}
    if telegram_id is not None:
        entry["telegram_id"] = telegram_id
    if password is not None:
        if role != "admin":
            raise ValueError("password is only allowed on admin users")
        entry["password_hash"] = hash_password(password)
        if cfg.web is not None and cfg.web.session_secret is None:
            raw["web"]["session_secret"] = generate_session_secret()
    raw["users"][name] = entry
    return save_config(raw)


def update_user(
    name: str,
    *,
    role: str,
    telegram_id: str | None,
    full_access: bool,
    acting_admin: str | None = None,
) -> Config:
    """Updates role, telegram_id ('' -> None), and full_access for an existing user and saves.
    Raises KeyError if name does not exist.
    Raises ValueError if acting_admin == name and role != 'admin', or if demoting the last admin.
    When changing role from 'admin' to 'user', removes password_hash."""
    cfg = load_config()
    if name not in cfg.users:
        raise KeyError(f"unknown user: {name}")
    if acting_admin == name and role != "admin":
        raise ValueError("cannot remove your own admin role")
    if cfg.users[name].role == "admin" and role != "admin":
        if not any(u.role == "admin" and u.name != name for u in cfg.users.values()):
            raise ValueError("cannot demote the last admin user")
    if telegram_id == "":
        telegram_id = None
    raw = copy.deepcopy(cfg.raw)
    entry = raw["users"][name]
    entry["role"] = role
    entry["full_access"] = full_access
    if telegram_id is None:
        entry.pop("telegram_id", None)
    else:
        entry["telegram_id"] = telegram_id
    if role != "admin":
        entry.pop("password_hash", None)
    return save_config(raw)


def delete_user(name: str, *, acting_admin: str | None = None) -> Config:
    """Deletes a user from config.json and saves via save_config().
    Raises KeyError if name does not exist.
    Raises ValueError if name == acting_admin, if cfg.web is not None and name == cfg.web.username,
    or if deleting the last admin."""
    cfg = load_config()
    if name not in cfg.users:
        raise KeyError(f"unknown user: {name}")
    if acting_admin == name:
        raise ValueError("cannot delete the currently signed-in admin")
    if cfg.web is not None and name == cfg.web.username:
        raise ValueError(f"cannot delete web.username {name!r}")
    if cfg.users[name].role == "admin":
        if not any(u.role == "admin" and u.name != name for u in cfg.users.values()):
            raise ValueError("cannot delete the last admin user")
    raw = copy.deepcopy(cfg.raw)
    del raw["users"][name]
    return save_config(raw)


def update_agents(agents: dict[str, dict]) -> Config:
    """Replaces config.json['agents'], validates via save_config(), and returns the new Config."""
    if not isinstance(agents, dict):
        raise ValueError("agents must be an object")
    cfg = load_config()
    raw = copy.deepcopy(cfg.raw)
    raw["agents"] = copy.deepcopy(agents)
    return save_config(raw)


def masked_config_view(cfg: Config) -> dict:
    """Returns a JSON-serializable view of known config sections (excluding users and agents) with
    every secret masked as SECRET_MASK and web.session_secret omitted (replaced by bool
    'has_session_secret'). Unknown top-level sidecar sections are never included."""
    web_view = (
        {"enabled": False}
        if cfg.web is None
        else {
            "enabled": True,
            "host": cfg.web.host,
            "port": cfg.web.port,
            "username": cfg.web.username,
            "has_session_secret": cfg.web.session_secret is not None,
            "title": cfg.web.title,
            "examples": list(cfg.web.examples),
        }
    )
    telegram_view = (
        {"enabled": False}
        if cfg.telegram is None
        else {
            "enabled": True,
            "bot_token": SECRET_MASK,
            "home_channel": cfg.telegram.home_channel,
        }
    )
    def webhook_view(hook: VoiceAnnounceConfig | None) -> dict | None:
        if hook is None:
            return None
        return {
            "url": hook.url,
            "headers": {k: SECRET_MASK for k in hook.headers},
            "body": copy.deepcopy(hook.body),
        }

    if cfg.voice is None:
        voice_view: dict = {"enabled": False}
    else:
        announce_view = webhook_view(cfg.voice.announce)
        voice_view = {
            "enabled": True,
            "host": cfg.voice.host,
            "port": cfg.voice.port,
            "api_key": SECRET_MASK,
            "wait_seconds": cfg.voice.wait_seconds,
            "openers": list(cfg.voice.openers),
            "announce": announce_view,
            "merge_seconds": cfg.voice.merge_seconds,
            "confirm_seconds": cfg.voice.confirm_seconds,
            "follow_up": webhook_view(cfg.voice.follow_up),
        }
    webhook_section = (
        {"enabled": False}
        if cfg.webhook is None
        else {
            "enabled": True,
            "host": cfg.webhook.host,
            "port": cfg.webhook.port,
            "hooks": {
                name: {
                    "token": SECRET_MASK,
                    "user": hook.user,
                    "full_access": hook.full_access,
                    "prompt_template": hook.prompt_template,
                    "announce_to_telegram": hook.announce_to_telegram,
                }
                for name, hook in cfg.webhook.hooks.items()
            },
        }
    )
    browser_view = (
        {"enabled": False}
        if cfg.browser is None
        else {
            "enabled": True,
            "novnc_url": cfg.browser.novnc_url,
            "vnc_password": None if cfg.browser.vnc_password is None else SECRET_MASK,
        }
    )
    speech_view = (
        {"enabled": False}
        if cfg.speech is None
        else {
            "enabled": True,
            "groq_api_key": None if cfg.speech.groq_api_key is None else SECRET_MASK,
            "groq_stt_model": cfg.speech.groq_stt_model,
            "stt_language": cfg.speech.stt_language,
            "elevenlabs_api_key": None if cfg.speech.elevenlabs_api_key is None else SECRET_MASK,
            "elevenlabs_voice_id": cfg.speech.elevenlabs_voice_id,
            "elevenlabs_model_id": cfg.speech.elevenlabs_model_id,
        }
    )
    masked_mcp: dict[str, dict] = {}
    for name, spec in cfg.mcp_servers.items():
        masked = copy.deepcopy(spec)
        for field in ("env", "headers"):
            if field in masked and isinstance(masked[field], dict):
                masked[field] = {k: SECRET_MASK for k in masked[field]}
        masked_mcp[name] = masked
    return {
        "timezone": cfg.timezone.key,
        "session_reset": {
            "at_hour": cfg.session_reset.at_hour,
            "idle_minutes": cfg.session_reset.idle_minutes,
        },
        "llm": {
            "base_url": cfg.llm.base_url,
            "api_key": SECRET_MASK,
        },
        "web": web_view,
        "telegram": telegram_view,
        "voice": voice_view,
        "webhook": webhook_section,
        "browser": browser_view,
        "cron": {"enabled": cfg.cron_enabled},
        "reflection": (
            {"enabled": False, "at": None}
            if cfg.reflection is None
            else {"enabled": cfg.reflection.enabled, "at": cfg.reflection.at}
        ),
        "speech": speech_view,
        "mcp_servers": masked_mcp,
    }


_PATCHABLE_SECTIONS = frozenset(
    {"timezone", "session_reset", "llm", "web", "telegram", "voice", "webhook", "browser", "cron", "reflection", "speech", "mcp_servers"}
)


def _require_port(value, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{path} must be an integer")
    port = int(value)
    if not (1 <= port <= 65535):
        raise ValueError(f"{path} must be between 1 and 65535, found {port}")
    return port


def _require_nonempty_str(value, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} must be a non-empty string")
    return value


def _is_disabled_section(val) -> bool:
    return val is None or (isinstance(val, dict) and "enabled" in val and not val["enabled"])


def _optional_seconds(obj: dict, field: str, path: str, out: dict) -> None:
    if field not in obj or obj[field] is None:
        return
    value = obj[field]
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{path}.{field} must be a number")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"{path}.{field} must be a finite number >= 0")
    out[field] = seconds


def _resolve_voice_webhook(hook, old: VoiceAnnounceConfig | None, path: str) -> dict:
    if not isinstance(hook, dict) or "url" not in hook or "body" not in hook:
        raise ValueError(f"{path} must have url and body")
    if not isinstance(hook["body"], dict):
        raise ValueError(f"{path}.body must be an object")
    old_headers = {} if old is None else old.headers
    resolved_headers: dict[str, str] = {}
    if "headers" in hook and hook["headers"] is not None:
        if not isinstance(hook["headers"], dict):
            raise ValueError(f"{path}.headers must be an object")
        for hk, hv in hook["headers"].items():
            if not isinstance(hv, str):
                raise ValueError(f"{path}.headers.{hk} must be a string")
            if hv == SECRET_MASK:
                if hk not in old_headers:
                    raise ValueError(f"{path}.headers.{hk} has no existing value to preserve")
                resolved_headers[str(hk)] = old_headers[hk]
            else:
                resolved_headers[str(hk)] = hv
    return {
        "url": _require_nonempty_str(hook["url"], f"{path}.url"),
        "headers": resolved_headers,
        "body": copy.deepcopy(hook["body"]),
    }


def update_config_sections(patch: dict) -> Config:
    """Applies a dict containing any subset of
    {'timezone', 'session_reset', 'llm', 'web', 'telegram', 'voice', 'webhook', 'browser', 'cron', 'reflection', 'speech', 'mcp_servers'}
    to a copy of cfg.raw, preserves unknown sidecar sections and web.session_secret, resolves
    SECRET_MASK against existing secrets, validates via save_config(), and returns the new Config."""
    if not isinstance(patch, dict):
        raise ValueError("config patch must be an object")
    unknown = set(patch) - _PATCHABLE_SECTIONS
    if unknown:
        raise ValueError(f"unsupported config sections: {', '.join(sorted(unknown))}")

    cfg = load_config()
    raw = copy.deepcopy(cfg.raw)

    if "timezone" in patch:
        tz = _require_nonempty_str(patch["timezone"], "timezone")
        try:
            ZoneInfo(tz)
        except ZoneInfoNotFoundError as e:
            raise ValueError(f"unknown timezone: {tz!r}") from e
        raw["timezone"] = tz

    if "session_reset" in patch:
        sr = patch["session_reset"]
        if not isinstance(sr, dict) or "at_hour" not in sr or "idle_minutes" not in sr:
            raise ValueError("session_reset must have at_hour and idle_minutes")
        if (
            isinstance(sr["at_hour"], bool)
            or isinstance(sr["idle_minutes"], bool)
            or not isinstance(sr["at_hour"], (int, str))
            or not isinstance(sr["idle_minutes"], (int, str))
        ):
            raise ValueError("session_reset.at_hour and idle_minutes must be integers")
        at_hour = int(sr["at_hour"])
        idle_minutes = int(sr["idle_minutes"])
        if not (0 <= at_hour <= 23):
            raise ValueError(f"session_reset.at_hour must be between 0 and 23, found {at_hour}")
        if idle_minutes < 1:
            raise ValueError(f"session_reset.idle_minutes must be >= 1, found {idle_minutes}")
        raw["session_reset"] = {"at_hour": at_hour, "idle_minutes": idle_minutes}

    if "llm" in patch:
        llm = patch["llm"]
        if not isinstance(llm, dict) or "base_url" not in llm or "api_key" not in llm:
            raise ValueError("llm must have base_url and api_key")
        base_url = _require_nonempty_str(llm["base_url"], "llm.base_url").rstrip("/")
        api_key = llm["api_key"]
        if api_key == SECRET_MASK:
            api_key = cfg.llm.api_key
        elif not isinstance(api_key, str) or not api_key:
            raise ValueError("llm.api_key must not be empty")
        raw["llm"] = {"base_url": base_url, "api_key": api_key}

    if "web" in patch:
        web = patch["web"]
        if _is_disabled_section(web):
            raise ValueError("cannot disable web from the admin panel")
        if not isinstance(web, dict):
            raise ValueError("web must be an object")
        if "session_secret" in web:
            raise ValueError("web.session_secret cannot be modified via config update")
        for field in ("host", "port", "username"):
            if field not in web:
                raise ValueError(f"web.{field} is required")
        new_web: dict = {
            "host": _require_nonempty_str(web["host"], "web.host"),
            "port": _require_port(web["port"], "web.port"),
            "username": _require_nonempty_str(web["username"], "web.username"),
        }
        if cfg.web is not None and cfg.web.session_secret is not None:
            new_web["session_secret"] = cfg.web.session_secret
        if "title" in web:
            if not isinstance(web["title"], str):
                raise ValueError("web.title must be a string")
            new_web["title"] = web["title"]
        elif cfg.web is not None:
            new_web["title"] = cfg.web.title
        if "examples" in web:
            if not isinstance(web["examples"], list) or not all(isinstance(x, str) for x in web["examples"]):
                raise ValueError("web.examples must be a list of strings")
            new_web["examples"] = list(web["examples"])
        elif cfg.web is not None:
            new_web["examples"] = list(cfg.web.examples)
        raw["web"] = new_web

    if "telegram" in patch:
        tg = patch["telegram"]
        if _is_disabled_section(tg):
            raw.pop("telegram", None)
        else:
            if not isinstance(tg, dict) or "bot_token" not in tg or "home_channel" not in tg:
                raise ValueError("telegram must have bot_token and home_channel")
            bot_token = tg["bot_token"]
            if bot_token == SECRET_MASK:
                if cfg.telegram is None:
                    raise ValueError("telegram.bot_token is required when enabling telegram")
                bot_token = cfg.telegram.bot_token
            elif not isinstance(bot_token, str) or not bot_token:
                raise ValueError("telegram.bot_token must not be empty")
            if isinstance(tg["home_channel"], bool) or not isinstance(tg["home_channel"], (str, int)):
                raise ValueError("telegram.home_channel must be a string or integer")
            home_channel = str(tg["home_channel"]).strip()
            if not home_channel:
                raise ValueError("telegram.home_channel must not be empty")
            raw["telegram"] = {"bot_token": bot_token, "home_channel": home_channel}

    if "voice" in patch:
        voice = patch["voice"]
        if _is_disabled_section(voice):
            raw.pop("voice", None)
        else:
            if not isinstance(voice, dict):
                raise ValueError("voice must be an object")
            for field in ("host", "port", "api_key"):
                if field not in voice:
                    raise ValueError(f"voice.{field} is required")
            api_key = voice["api_key"]
            if api_key == SECRET_MASK:
                if cfg.voice is None:
                    raise ValueError("voice.api_key is required when enabling voice")
                api_key = cfg.voice.api_key
            elif not isinstance(api_key, str) or not api_key:
                raise ValueError("voice.api_key must not be empty")
            new_voice: dict = {
                "host": _require_nonempty_str(voice["host"], "voice.host"),
                "port": _require_port(voice["port"], "voice.port"),
                "api_key": api_key,
            }
            _optional_seconds(voice, "wait_seconds", "voice", new_voice)
            _optional_seconds(voice, "merge_seconds", "voice", new_voice)
            _optional_seconds(voice, "confirm_seconds", "voice", new_voice)
            if "openers" in voice and voice["openers"] is not None:
                raw_openers = voice["openers"]
                if isinstance(raw_openers, str):
                    raw_openers = [raw_openers]
                if not isinstance(raw_openers, list) or not all(isinstance(x, str) for x in raw_openers):
                    raise ValueError("voice.openers must be a string or a list of strings")
                stripped = [x.strip() for x in raw_openers if x.strip()]
                if not stripped:
                    raise ValueError("voice.openers must contain at least one non-empty opener")
                new_voice["openers"] = stripped
            old_announce = None if cfg.voice is None else cfg.voice.announce
            old_follow_up = None if cfg.voice is None else cfg.voice.follow_up
            if "announce" in voice and voice["announce"] is not None:
                new_voice["announce"] = _resolve_voice_webhook(voice["announce"], old_announce, "voice.announce")
            if "follow_up" in voice and voice["follow_up"] is not None:
                new_voice["follow_up"] = _resolve_voice_webhook(voice["follow_up"], old_follow_up, "voice.follow_up")
            raw["voice"] = new_voice

    if "webhook" in patch:
        wh = patch["webhook"]
        if _is_disabled_section(wh):
            raw.pop("webhook", None)
        else:
            if not isinstance(wh, dict):
                raise ValueError("webhook must be an object")
            for field in ("host", "port", "hooks"):
                if field not in wh:
                    raise ValueError(f"webhook.{field} is required")
            if not isinstance(wh["hooks"], dict) or not wh["hooks"]:
                raise ValueError("webhook.hooks must be a non-empty object")
            new_hooks: dict[str, dict] = {}
            for name, hook in wh["hooks"].items():
                path = f"webhook.hooks.{name}"
                if not isinstance(hook, dict):
                    raise ValueError(f"{path} must be an object")
                for field in ("token", "user", "full_access", "prompt_template", "announce_to_telegram"):
                    if field not in hook:
                        raise ValueError(f"{path}.{field} is required")
                token = hook["token"]
                if token == SECRET_MASK:
                    if cfg.webhook is None or name not in cfg.webhook.hooks:
                        raise ValueError(f"{path}.token has no existing value to preserve")
                    token = cfg.webhook.hooks[name].token
                new_hooks[name] = {
                    "token": token,
                    "user": hook["user"],
                    "full_access": hook["full_access"],
                    "prompt_template": hook["prompt_template"],
                    "announce_to_telegram": hook["announce_to_telegram"],
                }
            raw["webhook"] = {
                "host": _require_nonempty_str(wh["host"], "webhook.host"),
                "port": _require_port(wh["port"], "webhook.port"),
                "hooks": new_hooks,
            }

    if "browser" in patch:
        br = patch["browser"]
        if _is_disabled_section(br):
            raw.pop("browser", None)
        else:
            if not isinstance(br, dict) or "novnc_url" not in br:
                raise ValueError("browser must have novnc_url")
            new_browser: dict = {"novnc_url": _require_nonempty_str(br["novnc_url"], "browser.novnc_url")}
            if "vnc_password" in br and br["vnc_password"] is not None and br["vnc_password"] != "":
                password = br["vnc_password"]
                if password == SECRET_MASK:
                    if cfg.browser is None or cfg.browser.vnc_password is None:
                        raise ValueError("browser.vnc_password has no existing value to preserve")
                    password = cfg.browser.vnc_password
                elif not isinstance(password, str):
                    raise ValueError("browser.vnc_password must be a string")
                new_browser["vnc_password"] = password
            raw["browser"] = new_browser

    if "cron" in patch:
        cron = patch["cron"]
        if not isinstance(cron, dict) or "enabled" not in cron or not isinstance(cron["enabled"], bool):
            raise ValueError("cron must be an object with boolean 'enabled'")
        raw["cron"] = {"enabled": cron["enabled"]}

    # cron and telegram are optional top-level sections in raw config.
    resulting_cron_enabled = "cron" in raw and raw["cron"] is not None and bool(raw["cron"]["enabled"])
    if resulting_cron_enabled and ("telegram" not in raw or raw["telegram"] is None):
        raise ValueError("cron requires telegram to be enabled")

    if "reflection" in patch:
        refl = patch["reflection"]
        if refl is None:
            raw.pop("reflection", None)
        else:
            if not isinstance(refl, dict) or "enabled" not in refl or not isinstance(refl["enabled"], bool):
                raise ValueError("reflection must be an object with boolean 'enabled'")
            enabled = refl["enabled"]
            # "at" may be omitted or empty when disabling reflection.
            raw_at = refl["at"] if "at" in refl else None
            if raw_at is not None and raw_at != "":
                if not isinstance(raw_at, str) or _REFLECTION_AT_RE.fullmatch(raw_at) is None:
                    raise ValueError(f"reflection.at must be HH:MM (24-hour), found {raw_at!r}")
                raw["reflection"] = {"enabled": enabled, "at": raw_at}
            elif enabled:
                raise ValueError("reflection.at is required when reflection is enabled")
            elif cfg.reflection is not None:
                raw["reflection"] = {"enabled": False, "at": cfg.reflection.at}
            else:
                raw.pop("reflection", None)

    if "speech" in patch:
        speech = patch["speech"]
        if _is_disabled_section(speech):
            raw.pop("speech", None)
        else:
            if not isinstance(speech, dict):
                raise ValueError("speech must be an object")
            raw_groq = speech["groq_api_key"] if "groq_api_key" in speech else None
            if raw_groq is None or raw_groq == "":
                groq_api_key = None
            elif raw_groq == SECRET_MASK:
                if cfg.speech is None or cfg.speech.groq_api_key is None:
                    raise ValueError("speech.groq_api_key has no existing value to preserve")
                groq_api_key = cfg.speech.groq_api_key
            elif isinstance(raw_groq, str):
                groq_api_key = raw_groq
            else:
                raise ValueError("speech.groq_api_key must be a string or null")

            raw_el = speech["elevenlabs_api_key"] if "elevenlabs_api_key" in speech else None
            if raw_el is None or raw_el == "":
                elevenlabs_api_key = None
            elif raw_el == SECRET_MASK:
                if cfg.speech is None or cfg.speech.elevenlabs_api_key is None:
                    raise ValueError("speech.elevenlabs_api_key has no existing value to preserve")
                elevenlabs_api_key = cfg.speech.elevenlabs_api_key
            elif isinstance(raw_el, str):
                elevenlabs_api_key = raw_el
            else:
                raise ValueError("speech.elevenlabs_api_key must be a string or null")

            groq_stt_model = speech["groq_stt_model"] if "groq_stt_model" in speech else None
            if groq_stt_model == "":
                groq_stt_model = None
            if groq_api_key is not None:
                groq_stt_model = _require_nonempty_str(groq_stt_model, "speech.groq_stt_model")

            stt_language = speech["stt_language"] if "stt_language" in speech else None
            if stt_language == "":
                stt_language = None
            if stt_language is not None and not isinstance(stt_language, str):
                raise ValueError("speech.stt_language must be a string or null")

            el_voice = speech["elevenlabs_voice_id"] if "elevenlabs_voice_id" in speech else None
            el_model = speech["elevenlabs_model_id"] if "elevenlabs_model_id" in speech else None
            if el_voice == "":
                el_voice = None
            if el_model == "":
                el_model = None
            if elevenlabs_api_key is not None:
                el_voice = _require_nonempty_str(el_voice, "speech.elevenlabs_voice_id")
                el_model = _require_nonempty_str(el_model, "speech.elevenlabs_model_id")

            raw["speech"] = {
                "groq_api_key": groq_api_key,
                "groq_stt_model": groq_stt_model,
                "stt_language": stt_language,
                "elevenlabs_api_key": elevenlabs_api_key,
                "elevenlabs_voice_id": el_voice,
                "elevenlabs_model_id": el_model,
            }

    if "mcp_servers" in patch:
        mcp = patch["mcp_servers"]
        if not isinstance(mcp, dict):
            raise ValueError("mcp_servers must be an object")
        new_mcp: dict[str, dict] = {}
        for sname, spec in mcp.items():
            if not isinstance(sname, str) or not sname.strip():
                raise ValueError(f"invalid mcp_servers key: {sname!r}")
            if sname == "pris":
                raise ValueError("mcp_servers cannot override the built-in 'pris' server")
            if not isinstance(spec, dict):
                raise ValueError(f"mcp_servers.{sname} must be an object")
            resolved = copy.deepcopy(spec)
            # Server may be newly added and therefore absent from cfg.mcp_servers.
            old_spec = cfg.mcp_servers[sname] if sname in cfg.mcp_servers else None
            for field in ("env", "headers"):
                if field not in resolved:
                    continue
                if resolved[field] is None:
                    del resolved[field]
                    continue
                if not isinstance(resolved[field], dict):
                    raise ValueError(f"mcp_servers.{sname}.{field} must be an object")
                old_map = (
                    old_spec[field]
                    if old_spec is not None and field in old_spec and isinstance(old_spec[field], dict)
                    else {}
                )
                new_map: dict[str, str] = {}
                for k, v in resolved[field].items():
                    if not isinstance(v, str):
                        raise ValueError(f"mcp_servers.{sname}.{field}.{k} must be a string")
                    if v == SECRET_MASK:
                        if k not in old_map:
                            raise ValueError(f"mcp_servers.{sname}.{field}.{k} has no existing value to preserve")
                        new_map[str(k)] = old_map[k]
                    else:
                        new_map[str(k)] = v
                resolved[field] = new_map
            new_mcp[sname] = resolved
        raw["mcp_servers"] = new_mcp

    return save_config(raw)


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def save_env_file(entries: dict[str, str], path: Path = ENV_PATH) -> None:
    """Atomically writes KEY=VALUE lines (sorted by key, mode 0o600) to path.
    Validates every key against ^[A-Za-z_][A-Za-z0-9_]*$ and rejects '\\r'/'\\n' in values.
    Values with leading/trailing whitespace or matching outer quotes are wrapped in double quotes
    so load_env_file() round-trips them losslessly."""
    lines: list[str] = []
    for key in sorted(entries):
        if not isinstance(key, str) or _ENV_KEY_RE.fullmatch(key) is None:
            raise ValueError(f"invalid .env key: {key!r}")
        val = entries[key]
        if not isinstance(val, str) or "\r" in val or "\n" in val:
            raise ValueError(f"invalid .env value for {key!r}: newlines are not allowed")
        needs_quotes = (
            val != val.strip()
            or (len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'))
        )
        rendered = f'"{val}"' if needs_quotes else val
        lines.append(f"{key}={rendered}")
    payload = ("\n".join(lines) + "\n") if lines else ""
    _write_text_atomic_600(path, payload)


def list_env_masked(path: Path = ENV_PATH) -> list[dict]:
    """Returns [{'key': k, 'value': SECRET_MASK, 'length': len(v)}, ...] sorted by key."""
    entries = load_env_file(path)
    return [{"key": k, "value": SECRET_MASK, "length": len(entries[k])} for k in sorted(entries)]


def set_env_var(key: str, value: str, path: Path = ENV_PATH) -> dict:
    """Sets or updates one .env variable atomically (0o600).
    If value == SECRET_MASK: keeps existing value (raises ValueError if key is new).
    Returns {'key': key, 'value': SECRET_MASK, 'length': len(stored_value)}."""
    if not isinstance(key, str) or _ENV_KEY_RE.fullmatch(key) is None:
        raise ValueError(f"invalid .env key: {key!r}")
    if not isinstance(value, str) or "\r" in value or "\n" in value:
        raise ValueError(f"invalid .env value for {key!r}: newlines are not allowed")
    entries = load_env_file(path)
    if value == SECRET_MASK:
        if key not in entries:
            raise ValueError(f".env key {key!r} has no existing value to preserve")
        stored = entries[key]
    else:
        stored = value
        entries[key] = stored
        save_env_file(entries, path)
    return {"key": key, "value": SECRET_MASK, "length": len(stored)}


def delete_env_var(key: str, path: Path = ENV_PATH) -> None:
    """Removes key from .env atomically (0o600). Raises KeyError if key does not exist."""
    entries = load_env_file(path)
    if key not in entries:
        raise KeyError(key)
    del entries[key]
    save_env_file(entries, path)


def load_prompt(name: str, /, **values: str) -> str:
    """Loads $PRIS_ROOT/brain/prompts/<name>.md if present (user override), else shipped prompts/<name>.md.
    Read on every call so an edit applies to the next turn. Each {{key}} marker is replaced in one pass;
    a marker without a value raises KeyError."""
    override = PROMPTS_DIR / f"{name}.md"
    shipped = SHIPPED_PROMPTS_DIR / f"{name}.md"
    # User override in brain/prompts/ takes precedence over shipped default when present.
    if override.is_file():
        path = override
    elif shipped.is_file():
        path = shipped
    else:
        raise FileNotFoundError(f"Prompt {name!r} not found in {PROMPTS_DIR} or {SHIPPED_PROMPTS_DIR}")
    text = path.read_text(encoding="utf-8").strip()
    return re.sub(r"\{\{(\w+)\}\}", lambda marker: values[marker.group(1)], text)
