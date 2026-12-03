import json
import os
import re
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
class WebConfig:
    host: str
    port: int
    username: str
    title: str
    examples: tuple[str, ...]


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    allowed_users: dict[str, str]
    home_channel: str

    def resolve_target(self, target: str) -> tuple[int, int | None]:
        """(chat_id, topic_id) for '<chat_id>', '<chat_id>:<topic_id>' or an allowed user's name.
        Only chats in telegram.allowed_users and the chat of telegram.home_channel can be targeted."""
        target = target.strip()
        numeric = re.fullmatch(r"(-?\d+)(?::(\d+))?", target)
        if numeric is None:
            ids = [uid for uid, name in self.allowed_users.items() if name.casefold() == target.casefold()]
            if len(ids) != 1:
                raise ValueError(f"Telegram target {target!r} matches {len(ids)} names in telegram.allowed_users")
            return int(ids[0]), None
        chat_id, topic_id = numeric.groups()
        if chat_id not in self.allowed_users and chat_id != self.home_channel.partition(":")[0]:
            raise ValueError(f"Telegram chat {chat_id} is neither in telegram.allowed_users nor telegram.home_channel")
        return int(chat_id), None if topic_id is None else int(topic_id)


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
    {"timezone", "llm", "agents", "session_reset", "web", "telegram", "voice", "cron", "speech", "mcp_servers"}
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
    web: WebConfig | None
    telegram: TelegramConfig | None
    voice: VoiceConfig | None
    cron_enabled: bool
    speech: SpeechConfig | None
    mcp_servers: dict[str, dict]

    def resolve_telegram_target(self, target: str) -> tuple[int, int | None]:
        if self.telegram is None:
            raise RuntimeError("telegram is not configured")
        return self.telegram.resolve_target(target)

    def admin_telegram_id(self) -> int:
        """Telegram user id of the admin. Until piece 3 adds users, resolved from web.username."""
        if self.telegram is None:
            raise RuntimeError("telegram is not configured")
        if self.web is None:
            raise RuntimeError("web is not configured")
        chat_id, _ = self.telegram.resolve_target(self.web.username)
        return chat_id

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


def _parse_web(raw_web: dict) -> WebConfig:
    return WebConfig(
        host=raw_web["host"],
        port=int(raw_web["port"]),
        username=raw_web["username"],
        # title and examples are optional UI customization fields.
        title=raw_web["title"] if "title" in raw_web else "Pris",
        examples=tuple(raw_web["examples"]) if "examples" in raw_web else (),
    )


def _parse_telegram(raw_tg: dict) -> TelegramConfig:
    return TelegramConfig(
        bot_token=raw_tg["bot_token"],
        allowed_users={str(k): str(v) for k, v in raw_tg["allowed_users"].items()},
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
    # Channel and integration sections are optional by design: omitting one disables that channel/tool.
    raw_web = raw["web"] if "web" in raw else None
    raw_tg = raw["telegram"] if "telegram" in raw else None
    raw_voice = raw["voice"] if "voice" in raw else None
    raw_cron = raw["cron"] if "cron" in raw else None
    raw_speech = raw["speech"] if "speech" in raw else None
    raw_mcp = raw["mcp_servers"] if "mcp_servers" in raw else None

    return Config(
        raw=raw,
        timezone=timezone,
        llm=_parse_llm(raw["llm"]),
        agents=_parse_agents(raw["agents"]),
        session_reset=session_reset,
        web=None if raw_web is None else _parse_web(raw_web),
        telegram=None if raw_tg is None else _parse_telegram(raw_tg),
        voice=None if raw_voice is None else _parse_voice(raw_voice),
        cron_enabled=False if raw_cron is None else bool(raw_cron["enabled"]),
        speech=None if raw_speech is None else _parse_speech(raw_speech),
        mcp_servers={} if raw_mcp is None else {str(k): dict(v) for k, v in raw_mcp.items()},
    )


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
