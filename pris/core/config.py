import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

PRIS_ROOT = Path(os.environ["PRIS_ROOT"])
CONFIG_PATH = PRIS_ROOT / "config.json"
ENV_PATH = PRIS_ROOT / ".env"
BRAIN_DIR = PRIS_ROOT / "brain"
SKILLS_DIR = BRAIN_DIR / "skills"
MEMORY_DIR = BRAIN_DIR / "memory"
SCRIPTS_DIR = BRAIN_DIR / "scripts"
PROMPTS_DIR = BRAIN_DIR / "prompts"
SHIPPED_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
DATA_DIR = PRIS_ROOT / "data"
DB_PATH = DATA_DIR / "pris.db"
CONVERSATIONS_DIR = DATA_DIR / "conversations"
CLAUDE_CONFIG_DIR = DATA_DIR / "claude-config"
WORKSPACE_DIR = PRIS_ROOT / "workspace"

EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
AGENT_NAMES: tuple[str, ...] = ("chat", "voice", "cron")
# Which agent profile a channel's turns use. Keys are the `source` values passed to start_or_steer.
CHANNEL_AGENT: dict[str, str] = {"web": "chat", "telegram": "chat", "voice": "voice", "cron": "cron"}
USER_ROLES: tuple[str, ...] = ("admin", "user")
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
    ack: str
    announce: VoiceAnnounceConfig | None


@dataclass(frozen=True)
class SpeechConfig:
    groq_api_key: str | None
    groq_stt_model: str | None
    stt_language: str | None
    elevenlabs_api_key: str | None
    elevenlabs_voice_id: str | None
    elevenlabs_model_id: str | None


_KNOWN_SECTIONS = frozenset(
    {"timezone", "llm", "agents", "session_reset", "users", "web", "telegram", "voice", "cron", "speech", "mcp_servers"}
)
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
    cron_enabled: bool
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
    # Every profile is required, also for a channel that is off: one rule checked at start.
    if set(raw_agents) != set(AGENT_NAMES):
        raise ValueError(f"agents must have exactly the keys {sorted(AGENT_NAMES)}, found {sorted(raw_agents)}")
    agents: dict[str, AgentProfile] = {}
    for name in AGENT_NAMES:
        raw = raw_agents[name]
        raw_sub = raw["subagent"]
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


def _parse_voice(raw_voice: dict) -> VoiceConfig:
    # announce is optional by design: when omitted, voice turns wait for completion instead of returning ack early.
    raw_ann = raw_voice["announce"] if "announce" in raw_voice else None
    announce = None
    if raw_ann is not None:
        announce = VoiceAnnounceConfig(
            url=raw_ann["url"],
            # headers is optional when the announce webhook requires none.
            headers={str(k): str(v) for k, v in raw_ann["headers"].items()} if "headers" in raw_ann else {},
            body=raw_ann["body"],
        )
    return VoiceConfig(
        host=raw_voice["host"],
        port=int(raw_voice["port"]),
        api_key=raw_voice["api_key"],
        # wait_seconds and ack are optional when announce is omitted.
        wait_seconds=float(raw_voice["wait_seconds"]) if "wait_seconds" in raw_voice else 12.0,
        ack=raw_voice["ack"] if "ack" in raw_voice else "Checking, I'll get back to you.",
        announce=announce,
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


def load_config() -> Config:
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # timezone is optional by design, defaulting to UTC.
    timezone = ZoneInfo(raw["timezone"] if "timezone" in raw else "UTC")
    # session_reset is optional by design.
    raw_reset = raw["session_reset"] if "session_reset" in raw else None
    session_reset = (
        SessionResetConfig(at_hour=12, idle_minutes=360)
        if raw_reset is None
        else SessionResetConfig(at_hour=int(raw_reset["at_hour"]), idle_minutes=int(raw_reset["idle_minutes"]))
    )
    users = _parse_users(raw["users"])
    # Channel and integration sections are optional by design: omitting one disables that channel/tool.
    raw_web = raw["web"] if "web" in raw else None
    raw_tg = raw["telegram"] if "telegram" in raw else None
    raw_voice = raw["voice"] if "voice" in raw else None
    raw_cron = raw["cron"] if "cron" in raw else None
    raw_speech = raw["speech"] if "speech" in raw else None
    raw_mcp = raw["mcp_servers"] if "mcp_servers" in raw else None

    web = None if raw_web is None else _parse_web(raw_web)
    if web is not None and web.username not in users:
        raise ValueError(f"web.username {web.username!r} is not in users")

    mcp_servers: dict[str, dict] = {}
    if raw_mcp is not None:
        for name, spec in raw_mcp.items():
            if not isinstance(spec, dict):
                raise ValueError(f"mcp_servers.{name} must be an object")
            if "subagent" in spec and not isinstance(spec["subagent"], bool):
                raise ValueError(f"mcp_servers.{name}.subagent must be a bool, found {spec['subagent']!r}")
            if "restricted" in spec and not isinstance(spec["restricted"], bool):
                raise ValueError(f"mcp_servers.{name}.restricted must be a bool, found {spec['restricted']!r}")
            mcp_servers[str(name)] = dict(spec)

    return Config(
        raw=raw,
        timezone=timezone,
        llm=_parse_llm(raw["llm"]),
        agents=_parse_agents(raw["agents"]),
        session_reset=session_reset,
        users=users,
        web=web,
        telegram=None if raw_tg is None else _parse_telegram(raw_tg),
        voice=None if raw_voice is None else _parse_voice(raw_voice),
        cron_enabled=False if raw_cron is None else bool(raw_cron["enabled"]),
        speech=None if raw_speech is None else _parse_speech(raw_speech),
        mcp_servers=mcp_servers,
    )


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


def save_raw_config(raw: dict) -> None:
    """Atomically writes raw dict as UTF-8 JSON to CONFIG_PATH with mode 0o600
    (os.open + os.fchmod + fsync + os.replace via a sibling temp file)."""
    payload = json.dumps(raw, indent=2, ensure_ascii=False) + "\n"
    tmp = CONFIG_PATH.parent / f".{CONFIG_PATH.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)
    except BaseException:
        if fd != -1:
            os.close(fd)
        if tmp.exists():
            tmp.unlink()
        raise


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
