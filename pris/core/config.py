import copy
import json
import math
import os
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx


PRIS_ROOT = Path(os.environ["PRIS_ROOT"])
CONFIG_PATH = PRIS_ROOT / "config.json"
ENV_PATH = PRIS_ROOT / ".env"
BRAIN_DIR = PRIS_ROOT / "brain"
SKILLS_DIR = BRAIN_DIR / "skills"
SCRIPTS_DIR = BRAIN_DIR / "scripts"
PROMPTS_DIR = BRAIN_DIR / "prompts"
SHIPPED_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
SHIPPED_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
DATA_DIR = PRIS_ROOT / "data"
DB_PATH = DATA_DIR / "pris.db"
CONVERSATIONS_DIR = DATA_DIR / "conversations"
BRAIN_ARCHIVE_DIR = DATA_DIR / "brain-archive"
CLAUDE_CONFIG_DIR = DATA_DIR / "claude-config"
WORKSPACE_DIR = PRIS_ROOT / "workspace"
WORKSPACE_SKILLS_DIR = WORKSPACE_DIR / ".claude" / "skills"

EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
SAMPLING_FIELDS: tuple[str, ...] = ("temperature", "top_p", "top_k", "frequency_penalty", "presence_penalty")
# The channels turns come from: the `source` values passed to start_or_steer and the keys of config.json["channels"].
CHANNELS: tuple[str, ...] = ("web", "telegram", "webhook", "voice", "cron", "reflect", "skill-eval")
# The channel of skill eval turns (pris.core.skill_evals): contained, no external tools, no .env, no brain writes.
SKILL_EVAL_CHANNEL: str = "skill-eval"
# Roles every config sets in config.json["models"]; "abliterated" and any other name are optional.
REQUIRED_ROLES: tuple[str, ...] = ("main", "fast")
# Channel options only one channel has.
VOICE_OPTIONS: tuple[str, ...] = ("new_probability", "opener", "follow_up_probability")
REFLECT_OPTIONS: tuple[str, ...] = ("close_topic_probability",)
INTERACTIVE_CHANNELS: frozenset[str] = frozenset({"web", "telegram"})
SECRET_MASK: str = "••••••••"
# Spoken at the start of every voice request before the turn runs (the voice client speaks the first sentence early).
DEFAULT_VOICE_OPENERS: tuple[str, ...] = (
    "[fast] Let me take a look at that now, give me just a moment and I'll tell you.",
    "[fast] Hmm, one moment, let me check that quickly and get back to you.",
    "[fast] Just a moment, let me see that with care and I'll get back to you.",
)


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    api_key: str
    # The efforts each listed model accepts, in EFFORTS order, for models whose gateway publishes none in
    # /v1/models capabilities. An entry here wins over the published list.
    efforts: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class Role:
    model: str
    # Optional by design: SAMPLING_FIELDS sent in every API request of a turn whose main agent runs on this
    # role (subagent and side queries too), through the CLI's CLAUDE_CODE_EXTRA_BODY. None: the model's defaults.
    sampling: dict[str, float] | None


@dataclass(frozen=True)
class RoleUse:
    role: str  # a key of Config.models
    effort: str  # one of EFFORTS


@dataclass(frozen=True)
class SubagentProfile:
    model: str
    effort: str  # one of EFFORTS


@dataclass(frozen=True)
class TurnProfile:
    """What one turn runs on, resolved from its channel's roles and the chat's overrides."""

    model: str
    effort: str  # one of EFFORTS
    subagent: SubagentProfile
    sampling: dict[str, float] | None
    # Skills this turn does not load (a skill eval's run without the skill); empty: every active skill.
    exclude_skills: tuple[str, ...] = ()
    # Tools left out of the request (the channel's hide_tools); empty: every tool.
    hide_tools: tuple[str, ...] = ()
    # Whether a conversation that starts with this turn loads its MCP tools on demand (the channel's tools_on_demand).
    tools_on_demand: bool = False


@dataclass(frozen=True)
class TitlesConfig:
    role: str  # the role that writes conversation titles
    # KEEP probability at or above which the decision model keeps the current title; None: the role decides.
    keep_probability: float | None


@dataclass(frozen=True)
class DeepSearchConfig:
    role: str  # the role that finds a conversation from a description of it


@dataclass(frozen=True)
class SessionResetConfig:
    at_hour: int
    idle_minutes: int


@dataclass(frozen=True)
class WebConfig:
    host: str
    port: int
    title: str
    examples: tuple[str, ...]
    url: str | None  # public URL of the web chat and admin panel, e.g. https://pris.example.com
    notifications: bool  # whether linked devices can get web push notifications
    suggestions: bool  # whether an empty composer shows the message the CLI expects next


# Telegram's own Bot API server. Any other telegram_api_url is a local one (telegram-bot-api --local), which has no
# download limit and answers getFile with a path on this machine.
PUBLIC_TELEGRAM_API = "https://api.telegram.org"


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    home_channel: str
    # Private chat threaded mode (Bot API has_topics_enabled / allows_users_to_create_topics).
    topics: bool = False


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
    admin: bool  # whether voice turns run as an admin (admin capabilities follow the wake-name rule)
    wait_seconds: float
    openers: tuple[str, ...]  # short openers spoken at the start of every voice request; one is picked at random
    announce: VoiceAnnounceConfig | None
    merge_seconds: float
    confirm_seconds: float
    follow_up: VoiceAnnounceConfig | None
    working: VoiceAnnounceConfig | None


@dataclass(frozen=True)
class BrowserConfig:
    novnc_url: str
    vnc_password: str | None


@dataclass(frozen=True)
class WebhookHookConfig:
    name: str
    token: str
    user: str  # name of an account or a built-in; looked up when the hook fires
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
    skill_evals: int  # skills reflection created or changed that get an eval run afterwards, at most; 0: none


@dataclass(frozen=True)
class SpeechConfig:
    groq_api_key: str | None
    groq_stt_model: str | None
    stt_language: str | None
    elevenlabs_api_key: str | None
    elevenlabs_voice_id: str | None
    elevenlabs_model_id: str | None


@dataclass(frozen=True)
class DecisionRefreshConfig:
    url: str  # OAuth token endpoint: takes the refresh token (or an approved device code), returns a new token pair
    device_url: str  # OAuth device authorization endpoint, where the admin panel starts a new sign-in
    client_id: str
    refresh_token: str
    expires_at: datetime  # when access_token expires; timezone-aware


@dataclass(frozen=True)
class LongOpener:
    up_to_seconds: int | None  # None: every estimate above the previous opener's
    text: str


@dataclass(frozen=True)
class VoiceOpenerDecisionConfig:
    # A request estimated under this many seconds gets no opener; its answer is awaited.
    silent_below_seconds: int
    # A request estimated up to this many seconds gets a voice.openers opener and its answer is awaited, as is a
    # silent one; either is cut off this many seconds after it started, when the delay message hands it off.
    wait_up_to_seconds: int
    # A request estimated longer gets the first of these whose up_to_seconds covers the estimate, and its answer
    # goes to the announce webhook at once. Ascending; the last one has up_to_seconds None.
    long_openers: tuple[LongOpener, ...]
    # Spoken when an awaited answer runs past wait_up_to_seconds; {{minutes}} is the model's estimate.
    delay_message: str


@dataclass(frozen=True)
class DecisionConfig:
    """How to reach the decision model; each channel says whether and how it uses it."""

    url: str  # System One decision endpoint
    model: str
    access_token: str
    refresh: DecisionRefreshConfig | None


@dataclass(frozen=True)
class ChannelConfig:
    main: RoleUse
    subagent: RoleUse
    # Each option below is optional by design: None turns it off and keeps the rule without the decision model.
    # The efforts the decision model picks a conversation's from on turn 1; a chat's /effort override still wins.
    efforts: tuple[str, ...] | None
    # Voice only. A request starts a conversation of its own at this NEW probability, instead of the idle cutoff.
    new_probability: float | None
    opener: VoiceOpenerDecisionConfig | None
    # Voice only. A late answer goes to voice.follow_up at this probability that it expects a reply, instead of
    # "ends with ?".
    follow_up_probability: float | None
    # Reflect only. A live bot-DM topic is offered for closing at this CLOSE probability or above, instead of
    # offering every one.
    close_topic_probability: float | None
    # What the channel's turns do not get, so that its requests stay small. Empty: everything. Hiding any skill also
    # drops the ones bundled with the CLI.
    hide_tools: tuple[str, ...]
    hide_skills: tuple[str, ...]
    # MCP tools are in the prompt by name only, but for the pinned ones (pris.core.tool_pins).
    tools_on_demand: bool


_KNOWN_SECTIONS = frozenset(
    {
        "timezone",
        "llm",
        "models",
        "channels",
        "session_reset",
        "titles",
        "deep_search",
        "web",
        "telegram",
        "voice",
        "webhook",
        "browser",
        "bridge",
        "cron",
        "reflection",
        "speech",
        "decision",
        "mcp_servers",
    }
)
_HOOK_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
_LISTED_NAME_RE = re.compile(r"[A-Za-z0-9_.:-]+")
_ROLE_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
_REFLECTION_AT_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_SECRET_KEY_PARTS = ("password", "secret", "token", "api_key")
# Serializes read-modify-write updates to config.json across the event loop (token refresh) and FastAPI threads.
_config_lock = threading.Lock()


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
    models: dict[str, Role]
    channels: dict[str, ChannelConfig]
    session_reset: SessionResetConfig
    titles: TitlesConfig | None
    deep_search: DeepSearchConfig | None
    web: WebConfig | None
    telegram: TelegramConfig | None
    telegram_api_url: str  # without a trailing slash
    voice: VoiceConfig | None
    webhook: WebhookConfig | None
    browser: BrowserConfig | None
    bridge: dict[str, str] | None  # helper name -> its bearer token (pris.core.bridge)
    cron_enabled: bool
    reflection: ReflectionConfig | None
    speech: SpeechConfig | None
    decision: DecisionConfig | None
    mcp_servers: dict[str, dict]

    def child_env(self) -> dict[str, str]:
        """The agent shell's environment: $PRIS_ROOT/.env plus the harness's own variables."""
        return load_env_file(ENV_PATH) | self.harness_env()

    def harness_env(self) -> dict[str, str]:
        """The harness's own variables without $PRIS_ROOT/.env: what a contained skill eval turn gets."""
        env = {
            "ANTHROPIC_BASE_URL": self.llm.base_url,
            "ANTHROPIC_API_KEY": self.llm.api_key,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # A turn ends at its result and the CLI is closed there, which kills whatever it left in the
            # background. Without this the CLI starts the worker subagent in the background by default: the
            # turn then ends with "the worker is still running" and its findings never arrive.
            # Web turns run without it (agent._options).
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            # The CLI takes an image of an MCP result for 1600 tokens, so the frames and transcript of watch_video come
            # to 29000, over its default limit of 25000. Above half the limit it asks the gateway for the real count,
            # which for a model group counts the images' base64 as text: the limit has to be over twice the 29000.
            "MAX_MCP_OUTPUT_TOKENS": "64000",
            "CLAUDE_CONFIG_DIR": str(CLAUDE_CONFIG_DIR),
            "PRIS_ROOT": str(PRIS_ROOT),
            "PRIS_BRAIN": str(BRAIN_DIR),
            "PRIS_WORKSPACE": str(WORKSPACE_DIR),
            "TZ": self.timezone.key,
        }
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
            if self.voice.follow_up is not None:
                candidates.extend(_header_secrets(self.voice.follow_up.headers))
            if self.voice.working is not None:
                candidates.extend(_header_secrets(self.voice.working.headers))
        if self.webhook is not None:
            candidates.extend(hook.token for hook in self.webhook.hooks.values())
        if self.browser is not None and self.browser.vnc_password is not None:
            candidates.append(self.browser.vnc_password)
        if self.bridge is not None:
            candidates.extend(self.bridge.values())
        if self.speech is not None:
            if self.speech.groq_api_key is not None:
                candidates.append(self.speech.groq_api_key)
            if self.speech.elevenlabs_api_key is not None:
                candidates.append(self.speech.elevenlabs_api_key)
        if self.decision is not None:
            candidates.append(self.decision.access_token)
            if self.decision.refresh is not None:
                candidates.append(self.decision.refresh.refresh_token)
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
    # Optional by design: without the key no model has hand-kept efforts.
    return LLMConfig(
        base_url=raw_llm["base_url"].rstrip("/"),
        api_key=raw_llm["api_key"],
        efforts=_parse_model_efforts(raw_llm["efforts"] if "efforts" in raw_llm else {}),
    )


def _parse_model_efforts(raw) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        raise ValueError("llm.efforts must be an object of model id -> list of efforts")
    out: dict[str, tuple[str, ...]] = {}
    for model, levels in raw.items():
        if not model:
            raise ValueError("llm.efforts has an empty model id")
        if not isinstance(levels, list) or not levels or any(e not in EFFORTS for e in levels) or len(set(levels)) != len(levels):
            raise ValueError(f"llm.efforts.{model} must list distinct efforts of {', '.join(EFFORTS)}, found {levels!r}")
        out[model] = tuple(e for e in EFFORTS if e in levels)
    return out


def _parse_models(raw_models) -> dict[str, Role]:
    if not isinstance(raw_models, dict):
        raise ValueError("models must be an object of role name -> {model, sampling}")
    missing = [r for r in REQUIRED_ROLES if r not in raw_models]
    if missing:
        raise ValueError(f"models must set the roles {', '.join(REQUIRED_ROLES)}; missing {', '.join(missing)}")
    models: dict[str, Role] = {}
    for name, raw in raw_models.items():
        if _ROLE_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"models: role name {name!r} must be letters, digits, '-' or '_'")
        if not isinstance(raw, dict) or "model" not in raw:
            raise ValueError(f"models.{name} must be an object with a model")
        # The SDK drops an empty model without a word: the turn would run on the CLI's default.
        if not isinstance(raw["model"], str) or not raw["model"]:
            raise ValueError(f"models.{name}.model must be a model id, found {raw['model']!r}")
        models[name] = Role(model=raw["model"], sampling=_parse_sampling(raw, f"models.{name}", "sampling"))
    return models


def _parse_role_use(raw, path: str, models: dict[str, Role]) -> RoleUse:
    if not isinstance(raw, dict) or "role" not in raw or "effort" not in raw:
        raise ValueError(f"{path} must be an object with role and effort")
    if raw["role"] not in models:
        raise ValueError(f"{path}.role {raw['role']!r} is not a role in models")
    if raw["effort"] not in EFFORTS:
        raise ValueError(f"{path}.effort must be one of {', '.join(EFFORTS)}, found {raw['effort']!r}")
    return RoleUse(role=raw["role"], effort=raw["effort"])


def _name_list(raw: dict, field: str, path: str) -> tuple[str, ...]:
    # Optional by design: absent or null hides nothing.
    value = raw[field] if field in raw else None
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(n, str) or not _LISTED_NAME_RE.fullmatch(n) for n in value):
        raise ValueError(f"{path}.{field} must be a list of names, found {value!r}")
    return tuple(dict.fromkeys(value))


def _parse_channels(raw_channels, models: dict[str, Role], decision_on: bool) -> dict[str, ChannelConfig]:
    if not isinstance(raw_channels, dict):
        raise ValueError("channels must be an object")
    # Every channel is required, also one that is off: one rule checked at start.
    if set(raw_channels) != set(CHANNELS):
        raise ValueError(f"channels must have exactly the keys {sorted(CHANNELS)}, found {sorted(raw_channels)}")
    channels: dict[str, ChannelConfig] = {}
    for name in CHANNELS:
        raw = raw_channels[name]
        path = f"channels.{name}"
        if not isinstance(raw, dict):
            raise ValueError(f"{path} must be an object")
        own = VOICE_OPTIONS if name == "voice" else REFLECT_OPTIONS if name == "reflect" else ()
        unknown = set(raw) - {"main", "subagent", "efforts", "hide_tools", "hide_skills", "tools_on_demand", *own}
        if unknown:
            raise ValueError(f"{path} has unknown options {', '.join(sorted(unknown))}")
        for field in ("main", "subagent"):
            if field not in raw:
                raise ValueError(f"{path}.{field} is required")
        # Optional by design: absent is off.
        on_demand = raw["tools_on_demand"] if "tools_on_demand" in raw else False
        if not isinstance(on_demand, bool):
            raise ValueError(f"{path}.tools_on_demand must be a bool, found {on_demand!r}")
        # Every option is optional by design: null or absent turns it off.
        options = {field: raw[field] for field in ("efforts", *own) if field in raw and raw[field] is not None}
        if options and not decision_on:
            raise ValueError(f"{path}.{', '.join(sorted(options))} needs the decision section")
        raw_efforts = options["efforts"] if "efforts" in options else None
        if raw_efforts is not None and (
            not isinstance(raw_efforts, list) or len(raw_efforts) < 2 or any(e not in EFFORTS for e in raw_efforts)
            or len(set(raw_efforts)) != len(raw_efforts)
        ):
            raise ValueError(f"{path}.efforts must list two or more distinct efforts of {', '.join(EFFORTS)}, or be null")
        channels[name] = ChannelConfig(
            main=_parse_role_use(raw["main"], f"{path}.main", models),
            subagent=_parse_role_use(raw["subagent"], f"{path}.subagent", models),
            # Kept in EFFORTS order, lowest first, whatever order the config lists them in.
            efforts=None if raw_efforts is None else tuple(e for e in EFFORTS if e in raw_efforts),
            new_probability=_optional_probability(options, "new_probability", path),
            opener=None if "opener" not in options else _parse_voice_opener_decision(options["opener"], f"{path}.opener"),
            follow_up_probability=_optional_probability(options, "follow_up_probability", path),
            close_topic_probability=_optional_probability(options, "close_topic_probability", path),
            hide_tools=_name_list(raw, "hide_tools", path),
            hide_skills=_name_list(raw, "hide_skills", path),
            tools_on_demand=on_demand,
        )
    return channels


def _parse_sampling(raw: dict, path: str, key: str) -> dict[str, float] | None:
    value = raw[key] if key in raw else None
    if value is None:
        return None
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{path}.{key} must be a non-empty object or null, found {value!r}")
    for field, number in value.items():
        if field not in SAMPLING_FIELDS:
            raise ValueError(f"{path}.{key}.{field} is not one of {', '.join(SAMPLING_FIELDS)}")
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
            raise ValueError(f"{path}.{key}.{field} must be a finite number, found {number!r}")
        if field == "top_k" and not isinstance(number, int):
            raise ValueError(f"{path}.{key}.top_k must be an integer, found {number!r}")
    return dict(value)


def _parse_web(raw_web: dict) -> WebConfig:
    if "username" in raw_web:
        raise ValueError("web.username is gone: the web chat asks each visitor for a name")
    if "session_secret" in raw_web:
        raise ValueError("web.session_secret is gone: admin auth uses the linked web session")
    url = raw_web["url"] if "url" in raw_web else None
    if url is not None and not isinstance(url, str):
        raise ValueError("web.url must be a string")
    # On unless switched off: each device still has to turn them on for itself.
    notifications = raw_web["notifications"] if "notifications" in raw_web else True
    if not isinstance(notifications, bool):
        raise ValueError("web.notifications must be true or false")
    suggestions = raw_web["suggestions"] if "suggestions" in raw_web else True
    if not isinstance(suggestions, bool):
        raise ValueError("web.suggestions must be true or false")
    return WebConfig(
        host=raw_web["host"],
        port=int(raw_web["port"]),
        # title, examples and url are optional UI customization fields.
        title=raw_web["title"] if "title" in raw_web else "Pris",
        examples=tuple(raw_web["examples"]) if "examples" in raw_web else (),
        url=url,
        notifications=notifications,
        suggestions=suggestions,
    )


def _parse_telegram(raw_tg: dict) -> TelegramConfig:
    # topics is optional by design.
    topics = raw_tg["topics"] if "topics" in raw_tg else False
    if not isinstance(topics, bool):
        raise ValueError("telegram.topics must be a bool")
    return TelegramConfig(
        bot_token=raw_tg["bot_token"],
        home_channel=str(raw_tg["home_channel"]),
        topics=topics,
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


def _parse_voice_admin(raw_voice: dict) -> bool:
    # admin is optional by design: omitted keeps voice turns non-admin.
    raw = raw_voice["admin"] if "admin" in raw_voice else False
    if not isinstance(raw, bool):
        raise ValueError("voice.admin must be a boolean")
    return raw


def _parse_voice(raw_voice: dict) -> VoiceConfig:
    # announce is optional by design: when omitted, voice turns wait for completion instead of returning ack early.
    raw_ann = raw_voice["announce"] if "announce" in raw_voice else None
    # follow_up is optional by design: when omitted, a late answer that ends with a question is announced like any other.
    raw_follow_up = raw_voice["follow_up"] if "follow_up" in raw_voice else None
    # working is optional by design: when omitted, nothing is told that a late answer is being worked on.
    raw_working = raw_voice["working"] if "working" in raw_voice else None
    return VoiceConfig(
        host=raw_voice["host"],
        port=int(raw_voice["port"]),
        api_key=raw_voice["api_key"],
        admin=_parse_voice_admin(raw_voice),
        # wait_seconds is optional when announce is omitted; openers are optional (defaults below).
        wait_seconds=float(raw_voice["wait_seconds"]) if "wait_seconds" in raw_voice else 12.0,
        openers=_parse_openers(raw_voice),
        announce=None if raw_ann is None else _parse_voice_webhook(raw_ann, "voice.announce"),
        # merge_seconds and confirm_seconds are optional by design (voice debounce tuning).
        merge_seconds=_voice_seconds(raw_voice, "merge_seconds", 4.0),
        confirm_seconds=_voice_seconds(raw_voice, "confirm_seconds", 2.0),
        follow_up=None if raw_follow_up is None else _parse_voice_webhook(raw_follow_up, "voice.follow_up"),
        working=None if raw_working is None else _parse_voice_webhook(raw_working, "voice.working"),
    )


def _parse_webhook(raw_wh: dict, telegram: TelegramConfig | None) -> WebhookConfig:
    if not isinstance(raw_wh["hooks"], dict) or not raw_wh["hooks"]:
        raise ValueError("webhook.hooks must be a non-empty object")
    hooks: dict[str, WebhookHookConfig] = {}
    for name, raw_hook in raw_wh["hooks"].items():
        path = f"webhook.hooks.{name}"
        if _HOOK_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"{path}: hook name must match [A-Za-z0-9_-]+")
        if not isinstance(raw_hook["token"], str) or not raw_hook["token"]:
            raise ValueError(f"{path}.token must be a non-empty string")
        if not isinstance(raw_hook["user"], str) or not raw_hook["user"]:
            raise ValueError(f"{path}.user must be a non-empty string")
        if "full_access" in raw_hook:
            raise ValueError(f"{path}.full_access is gone: the hook runs as its user")
        if not isinstance(raw_hook["announce_to_telegram"], bool):
            raise ValueError(f"{path}.announce_to_telegram must be a bool")
        if not isinstance(raw_hook["prompt_template"], str) or not raw_hook["prompt_template"]:
            raise ValueError(f"{path}.prompt_template must be a non-empty string")
        if raw_hook["announce_to_telegram"] and telegram is None:
            raise ValueError(f"{path}.announce_to_telegram requires telegram to be configured")
        hooks[name] = WebhookHookConfig(
            name=name,
            token=raw_hook["token"],
            user=raw_hook["user"],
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


def _parse_bridge(raw_bridge: dict) -> dict[str, str]:
    if not isinstance(raw_bridge["helpers"], dict) or not raw_bridge["helpers"]:
        raise ValueError("bridge.helpers must be a non-empty object")
    helpers: dict[str, str] = {}
    for name, spec in raw_bridge["helpers"].items():
        if not _HOOK_NAME_RE.fullmatch(name):
            raise ValueError(f"bridge.helpers name {name!r} may hold only letters, digits, - and _")
        if not isinstance(spec["token"], str) or len(spec["token"]) < 32:
            raise ValueError(f"bridge.helpers.{name}.token must have at least 32 characters")
        helpers[name] = spec["token"]
    if len(set(helpers.values())) != len(helpers):
        raise ValueError("bridge.helpers must each have a token of their own")
    return helpers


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


def _require_probability(value, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 < value <= 1):
        raise ValueError(f"{path} must be a number above 0 and at most 1")
    return float(value)


def _require_aware_time(value, path: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{path} must be an ISO 8601 time")
    try:
        at = datetime.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"{path} must be an ISO 8601 time, found {value!r}") from e
    if at.tzinfo is None:
        raise ValueError(f"{path} must carry a UTC offset, found {value!r}")
    return at


def _optional_probability(options: dict, field: str, path: str) -> float | None:
    # Every use of the decision model is optional by design: absent turns it off.
    return _require_probability(options[field], f"{path}.{field}") if field in options else None


def _require_seconds(value, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{path} must be a whole number of seconds above 0")
    return value


def _parse_voice_opener_decision(raw, path: str) -> VoiceOpenerDecisionConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must be an object or null")
    for field in ("silent_below_seconds", "wait_up_to_seconds", "long_openers", "delay_message"):
        if field not in raw:
            raise ValueError(f"{path}.{field} is required")
    silent = _require_seconds(raw["silent_below_seconds"], f"{path}.silent_below_seconds")
    wait = _require_seconds(raw["wait_up_to_seconds"], f"{path}.wait_up_to_seconds")
    if silent > wait:
        raise ValueError(f"{path}.silent_below_seconds must not be above wait_up_to_seconds")
    raw_long = raw["long_openers"]
    if not isinstance(raw_long, list) or not raw_long:
        raise ValueError(f"{path}.long_openers must be a non-empty list")
    long_openers: list[LongOpener] = []
    floor = wait
    for i, item in enumerate(raw_long):
        if not isinstance(item, dict):
            raise ValueError(f"{path}.long_openers[{i}] must be an object")
        for field in ("up_to_seconds", "text"):
            if field not in item:
                raise ValueError(f"{path}.long_openers[{i}].{field} is required")
        last = i == len(raw_long) - 1
        up_to = item["up_to_seconds"]
        if last and up_to is not None:
            raise ValueError(f"{path}.long_openers: the last one must have up_to_seconds null")
        if not last:
            up_to = _require_seconds(up_to, f"{path}.long_openers[{i}].up_to_seconds")
            if up_to <= floor:
                raise ValueError(f"{path}.long_openers[{i}].up_to_seconds must be above {floor}")
            floor = up_to
        long_openers.append(LongOpener(up_to, _require_nonempty_str(item["text"], f"{path}.long_openers[{i}].text")))
    message = _require_nonempty_str(raw["delay_message"], f"{path}.delay_message")
    if "{{minutes}}" not in message:
        raise ValueError(f"{path}.delay_message must contain {{{{minutes}}}}")
    return VoiceOpenerDecisionConfig(
        silent_below_seconds=silent,
        wait_up_to_seconds=wait,
        long_openers=tuple(long_openers),
        delay_message=message,
    )


def _parse_decision(raw_dec) -> DecisionConfig:
    if not isinstance(raw_dec, dict):
        raise ValueError("decision must be an object")
    unknown = set(raw_dec) - {"url", "model", "access_token", "refresh"}
    if unknown:
        raise ValueError(f"decision has unknown keys {', '.join(sorted(unknown))}: its uses are options of each channel")
    # refresh is optional by design: an access token that does not expire needs none.
    raw_refresh = raw_dec["refresh"] if "refresh" in raw_dec else None
    if raw_refresh is not None and not isinstance(raw_refresh, dict):
        raise ValueError("decision.refresh must be an object or null")
    return DecisionConfig(
        url=_require_nonempty_str(raw_dec["url"], "decision.url"),
        model=_require_nonempty_str(raw_dec["model"], "decision.model"),
        access_token=_require_nonempty_str(raw_dec["access_token"], "decision.access_token"),
        refresh=None if raw_refresh is None else DecisionRefreshConfig(
            url=_require_nonempty_str(raw_refresh["url"], "decision.refresh.url"),
            device_url=_require_nonempty_str(raw_refresh["device_url"], "decision.refresh.device_url"),
            client_id=_require_nonempty_str(raw_refresh["client_id"], "decision.refresh.client_id"),
            refresh_token=_require_nonempty_str(raw_refresh["refresh_token"], "decision.refresh.refresh_token"),
            expires_at=_require_aware_time(raw_refresh["expires_at"], "decision.refresh.expires_at"),
        ),
    )


def _parse_titles(raw_titles, models: dict[str, Role], has_decision: bool) -> TitlesConfig:
    if not isinstance(raw_titles, dict) or set(raw_titles) != {"role", "keep_probability"}:
        raise ValueError("titles must be an object with role and keep_probability")
    role = raw_titles["role"]
    if role not in models:
        raise ValueError(f"titles.role names {role!r}, which models does not set")
    keep = raw_titles["keep_probability"]
    if keep is None:
        return TitlesConfig(role=role, keep_probability=None)
    if not has_decision:
        raise ValueError("titles.keep_probability needs the decision section")
    return TitlesConfig(role=role, keep_probability=_require_probability(keep, "titles.keep_probability"))


def _parse_deep_search(raw_deep, models: dict[str, Role]) -> DeepSearchConfig:
    if not isinstance(raw_deep, dict) or set(raw_deep) != {"role"}:
        raise ValueError("deep_search must be an object with role")
    if raw_deep["role"] not in models:
        raise ValueError(f"deep_search.role names {raw_deep['role']!r}, which models does not set")
    return DeepSearchConfig(role=raw_deep["role"])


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
    # skill_evals is optional by design: absent means no eval runs after reflection.
    skill_evals = raw_refl["skill_evals"] if "skill_evals" in raw_refl else 0
    if isinstance(skill_evals, bool) or not isinstance(skill_evals, int) or skill_evals < 0:
        raise ValueError(f"reflection.skill_evals must be a whole number of 0 or more, found {skill_evals!r}")
    return ReflectionConfig(enabled=raw_refl["enabled"], at=at, skill_evals=skill_evals)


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
    if "users" in raw:
        raise ValueError("config.json 'users' is gone: accounts live in the database (python -m pris useradd)")
    # Channel and integration sections are optional by design: omitting one disables that channel/tool.
    raw_web = raw["web"] if "web" in raw else None
    raw_tg = raw["telegram"] if "telegram" in raw else None
    raw_voice = raw["voice"] if "voice" in raw else None
    raw_webhook = raw["webhook"] if "webhook" in raw else None
    raw_browser = raw["browser"] if "browser" in raw else None
    # bridge is optional by design: without it no helper can connect and no turn gets its tools.
    raw_bridge = raw["bridge"] if "bridge" in raw else None
    raw_cron = raw["cron"] if "cron" in raw else None
    # reflection is optional by design: omitting or setting it to null disables nightly reflection.
    raw_reflection = raw["reflection"] if "reflection" in raw else None
    raw_speech = raw["speech"] if "speech" in raw else None
    # decision is optional by design: without it no decision model is called and nothing depends on one.
    raw_decision = raw["decision"] if "decision" in raw else None
    # titles is optional by design: without it (or null) a conversation keeps its first message as its title.
    raw_titles = raw["titles"] if "titles" in raw else None
    # deep_search is optional by design: without it (or null) no model searches the conversations.
    raw_deep = raw["deep_search"] if "deep_search" in raw else None
    raw_mcp = raw["mcp_servers"] if "mcp_servers" in raw else None

    web = None if raw_web is None else _parse_web(raw_web)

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
            if "private" in spec and not isinstance(spec["private"], bool):
                raise ValueError(f"mcp_servers.{name}.private must be a bool, found {spec['private']!r}")
            if "open_when" in spec and (not isinstance(spec["open_when"], str) or not spec["open_when"].strip()):
                raise ValueError(f"mcp_servers.{name}.open_when must be a non-empty string, found {spec['open_when']!r}")
            if "restricted" in spec:
                raise ValueError(f"mcp_servers.{name}.restricted is gone: every user gets every server but the private ones")
            if "permission" in spec:
                raise ValueError(f"mcp_servers.{name}.permission is gone: every user gets every server but the private ones")
            mcp_servers[str(name)] = dict(spec)

    if "agents" in raw:
        raise ValueError("config.json 'agents' is gone: models are set by role in 'models', and each channel picks its roles in 'channels'")
    telegram = None if raw_tg is None else _parse_telegram(raw_tg)
    models = _parse_models(raw["models"])
    return Config(
        raw=raw,
        timezone=timezone,
        llm=_parse_llm(raw["llm"]),
        models=models,
        channels=_parse_channels(raw["channels"], models, raw_decision is not None),
        session_reset=session_reset,
        titles=None if raw_titles is None else _parse_titles(raw_titles, models, raw_decision is not None),
        deep_search=None if raw_deep is None else _parse_deep_search(raw_deep, models),
        web=web,
        telegram=telegram,
        # Optional by design: absent, the bot uses Telegram's public server.
        telegram_api_url=(raw["telegram_api_url"] if "telegram_api_url" in raw else PUBLIC_TELEGRAM_API).rstrip("/"),
        voice=None if raw_voice is None else _parse_voice(raw_voice),
        webhook=None if raw_webhook is None else _parse_webhook(raw_webhook, telegram),
        browser=None if raw_browser is None else _parse_browser(raw_browser),
        bridge=None if raw_bridge is None else _parse_bridge(raw_bridge),
        cron_enabled=False if raw_cron is None else bool(raw_cron["enabled"]),
        reflection=None if raw_reflection is None else _parse_reflection(raw_reflection),
        speech=None if raw_speech is None else _parse_speech(raw_speech),
        decision=None if raw_decision is None else _parse_decision(raw_decision),
        mcp_servers=mcp_servers,
    )


def load_config() -> Config:
    return _parse_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))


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


# How long the efforts read from /v1/models are reused before they are read again.
MODEL_EFFORTS_TTL = 600.0
# base_url -> (monotonic time read, model id -> accepted efforts).
_published_efforts: dict[str, tuple[float, dict[str, tuple[str, ...]]]] = {}


async def _fetch_published_efforts(cfg: Config) -> dict[str, tuple[str, ...]]:
    """The efforts each model accepts by the Anthropic Models API: `capabilities.effort.<level>.supported`
    of every model in GET {base_url}/v1/models, all pages. A model without `capabilities` is left out."""
    out: dict[str, tuple[str, ...]] = {}
    params: dict[str, str | int] = {"limit": 1000}
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            r = await client.get(
                f"{cfg.llm.base_url}/v1/models",
                params=params,
                headers={"x-api-key": cfg.llm.api_key, "anthropic-version": "2023-06-01"},
            )
            r.raise_for_status()
            page = r.json()
            for m in page["data"]:
                # capabilities is optional by design: gateways in front of other providers may not publish it.
                if "capabilities" in m:
                    effort = m["capabilities"]["effort"]
                    out[m["id"]] = tuple(e for e in EFFORTS if effort[e]["supported"])
            if not page["has_more"]:
                return out
            params["after_id"] = page["last_id"]


async def model_efforts(cfg: Config) -> dict[str, tuple[str, ...]]:
    """model id -> the efforts it accepts: the gateway's published ones (read at most every MODEL_EFFORTS_TTL
    seconds) under cfg.llm.efforts. A model in neither has no known limit."""
    now = time.monotonic()
    cached = _published_efforts[cfg.llm.base_url] if cfg.llm.base_url in _published_efforts else None
    if cached is None or now - cached[0] > MODEL_EFFORTS_TTL:
        cached = (now, await _fetch_published_efforts(cfg))
        _published_efforts[cfg.llm.base_url] = cached
    return cached[1] | cfg.llm.efforts


def accepted_efforts(efforts: dict[str, tuple[str, ...]], model: str) -> tuple[str, ...]:
    """The efforts `model` accepts, of a model_efforts() map. A model nobody describes takes every effort."""
    return efforts[model] if model in efforts else EFFORTS


def snap_effort(effort: str, accepted: tuple[str, ...]) -> str:
    """`effort` when accepted, else the nearest accepted effort above it, else the highest accepted one."""
    rank = EFFORTS.index(effort)
    above = [e for e in accepted if EFFORTS.index(e) >= rank]
    return above[0] if above else accepted[-1]


def store_decision_tokens(access_token: str, refresh_token: str, expires_at: datetime) -> Config:
    """Stores a refreshed token pair in config.json['decision'] and returns the new Config."""
    with _config_lock:
        raw = copy.deepcopy(load_config().raw)
        raw["decision"]["access_token"] = access_token
        raw["decision"]["refresh"]["refresh_token"] = refresh_token
        raw["decision"]["refresh"]["expires_at"] = expires_at.isoformat(timespec="seconds")
        return save_config(raw)


def update_models_and_channels(*, models: dict | None, channels: dict | None) -> Config:
    """Replaces config.json['models'] and/or ['channels'] (None keeps one), validates both together via
    save_config(), and returns the new Config."""
    with _config_lock:
        raw = copy.deepcopy(load_config().raw)
        if models is not None:
            raw["models"] = copy.deepcopy(models)
        if channels is not None:
            raw["channels"] = copy.deepcopy(channels)
        return save_config(raw)


def masked_config_view(cfg: Config) -> dict:
    """Returns a JSON-serializable view of known config sections (excluding agents) with
    every secret masked as SECRET_MASK. Unknown top-level sidecar sections are never included."""
    web_view = (
        {"enabled": False}
        if cfg.web is None
        else {
            "enabled": True,
            "host": cfg.web.host,
            "port": cfg.web.port,
            "title": cfg.web.title,
            "examples": list(cfg.web.examples),
            "url": cfg.web.url,
            "notifications": cfg.web.notifications,
            "suggestions": cfg.web.suggestions,
        }
    )
    telegram_view = (
        {"enabled": False}
        if cfg.telegram is None
        else {
            "enabled": True,
            "bot_token": SECRET_MASK,
            "home_channel": cfg.telegram.home_channel,
            "topics": cfg.telegram.topics,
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
            "admin": cfg.voice.admin,
            "wait_seconds": cfg.voice.wait_seconds,
            "openers": list(cfg.voice.openers),
            "announce": announce_view,
            "merge_seconds": cfg.voice.merge_seconds,
            "confirm_seconds": cfg.voice.confirm_seconds,
            "follow_up": webhook_view(cfg.voice.follow_up),
            "working": webhook_view(cfg.voice.working),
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
    if cfg.decision is None:
        decision_view: dict = {"enabled": False}
    else:
        refresh = cfg.decision.refresh
        decision_view = {
            "enabled": True,
            "url": cfg.decision.url,
            "model": cfg.decision.model,
            "access_token": SECRET_MASK,
            "refresh": None if refresh is None else {
                "url": refresh.url,
                "device_url": refresh.device_url,
                "client_id": refresh.client_id,
                "refresh_token": SECRET_MASK,
                "expires_at": refresh.expires_at.isoformat(timespec="seconds"),
            },
        }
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
        "titles": (
            None if cfg.titles is None else {"role": cfg.titles.role, "keep_probability": cfg.titles.keep_probability}
        ),
        "deep_search": None if cfg.deep_search is None else {"role": cfg.deep_search.role},
        "llm": {
            "base_url": cfg.llm.base_url,
            "api_key": SECRET_MASK,
            "efforts": {m: list(e) for m, e in cfg.llm.efforts.items()},
        },
        "web": web_view,
        "telegram": telegram_view,
        "voice": voice_view,
        "webhook": webhook_section,
        "browser": browser_view,
        "bridge": {
            "enabled": cfg.bridge is not None,
            "helpers": {} if cfg.bridge is None else {name: {"token": SECRET_MASK} for name in cfg.bridge},
        },
        "cron": {"enabled": cfg.cron_enabled},
        "reflection": (
            {"enabled": False, "at": None, "skill_evals": 0}
            if cfg.reflection is None
            else {"enabled": cfg.reflection.enabled, "at": cfg.reflection.at, "skill_evals": cfg.reflection.skill_evals}
        ),
        "speech": speech_view,
        "decision": decision_view,
        "mcp_servers": masked_mcp,
    }


_PATCHABLE_SECTIONS = frozenset(
    {
        "timezone", "session_reset", "titles", "deep_search", "llm", "web", "telegram", "voice", "webhook", "browser", "bridge", "cron", "reflection",
        "speech", "decision", "mcp_servers", "models", "channels",
    }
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
    {'timezone', 'session_reset', 'titles', 'deep_search', 'llm', 'web', 'telegram', 'voice', 'webhook', 'browser', 'bridge', 'cron', 'reflection', 'speech', 'decision', 'mcp_servers', 'models', 'channels'}
    to a copy of cfg.raw, preserves unknown sidecar sections, resolves
    SECRET_MASK against existing secrets, validates via save_config(), and returns the new Config.
    'models' replaces every role; 'channels' replaces the channels it names and keeps the others, so one admin
    page saves its channel together with that channel's section in one write."""
    with _config_lock:
        return _update_config_sections(patch)


def _update_config_sections(patch: dict) -> Config:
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

    if "titles" in patch:
        # Validated with the rest of the config by save_config.
        if patch["titles"] is None:
            raw.pop("titles", None)
        else:
            raw["titles"] = patch["titles"]

    if "deep_search" in patch:
        # Validated with the rest of the config by save_config.
        if patch["deep_search"] is None:
            raw.pop("deep_search", None)
        else:
            raw["deep_search"] = patch["deep_search"]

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
        if "efforts" not in llm:
            raise ValueError("llm.efforts is required (an empty object for none)")
        efforts = _parse_model_efforts(llm["efforts"])
        raw["llm"] = {"base_url": base_url, "api_key": api_key, "efforts": {m: list(e) for m, e in efforts.items()}}

    if "web" in patch:
        web = patch["web"]
        if _is_disabled_section(web):
            raise ValueError("cannot disable web from the admin panel")
        if not isinstance(web, dict):
            raise ValueError("web must be an object")
        for field in ("host", "port"):
            if field not in web:
                raise ValueError(f"web.{field} is required")
        new_web: dict = {
            "host": _require_nonempty_str(web["host"], "web.host"),
            "port": _require_port(web["port"], "web.port"),
        }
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
        if "url" in web:
            url = web["url"]
            if url is None:
                new_web["url"] = None
            elif not isinstance(url, str):
                raise ValueError("web.url must be a string or null")
            else:
                new_web["url"] = url.strip() or None
        elif cfg.web is not None and cfg.web.url is not None:
            new_web["url"] = cfg.web.url
        # _parse_web checks its type when the new config is saved.
        if "notifications" in web:
            new_web["notifications"] = web["notifications"]
        elif cfg.web is not None:
            new_web["notifications"] = cfg.web.notifications
        if "suggestions" in web:
            new_web["suggestions"] = web["suggestions"]
        elif cfg.web is not None:
            new_web["suggestions"] = cfg.web.suggestions
        raw["web"] = new_web

    if "telegram" in patch:
        tg = patch["telegram"]
        if _is_disabled_section(tg):
            raw.pop("telegram", None)
        else:
            required = ("bot_token", "home_channel", "topics")
            if not isinstance(tg, dict) or any(key not in tg for key in required):
                raise ValueError(f"telegram must have {', '.join(required)}")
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
            topics = tg["topics"]
            if not isinstance(topics, bool):
                raise ValueError("telegram.topics must be a bool")
            raw["telegram"] = {
                "bot_token": bot_token,
                "home_channel": home_channel,
                "topics": topics,
            }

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
            admin = voice["admin"] if "admin" in voice else False
            if not isinstance(admin, bool):
                raise ValueError("voice.admin must be a boolean")
            new_voice: dict = {
                "host": _require_nonempty_str(voice["host"], "voice.host"),
                "port": _require_port(voice["port"], "voice.port"),
                "api_key": api_key,
                "admin": admin,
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
            for hook in ("announce", "follow_up", "working"):
                old_hook = None if cfg.voice is None else getattr(cfg.voice, hook)
                if hook in voice and voice[hook] is not None:
                    new_voice[hook] = _resolve_voice_webhook(voice[hook], old_hook, f"voice.{hook}")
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
                for field in ("token", "user", "prompt_template", "announce_to_telegram"):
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

    if "bridge" in patch:
        br = patch["bridge"]
        if _is_disabled_section(br):
            raw.pop("bridge", None)
        else:
            if not isinstance(br, dict) or not isinstance(br.get("helpers"), dict):
                raise ValueError("bridge must have helpers")
            helpers = {}
            for name, spec in br["helpers"].items():
                if not isinstance(spec, dict) or "token" not in spec:
                    raise ValueError(f"bridge.helpers.{name} must have a token")
                token = spec["token"]
                if token == SECRET_MASK:
                    if cfg.bridge is None or name not in cfg.bridge:
                        raise ValueError(f"bridge.helpers.{name}.token has no existing value to preserve")
                    token = cfg.bridge[name]
                helpers[name] = {"token": token}
            raw["bridge"] = {"helpers": helpers}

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
            # skill_evals may be omitted: the current value stays (none without a reflection section).
            if "skill_evals" in refl:
                skill_evals = refl["skill_evals"]
            else:
                skill_evals = 0 if cfg.reflection is None else cfg.reflection.skill_evals
            # "at" may be omitted or empty when disabling reflection.
            raw_at = refl["at"] if "at" in refl else None
            if raw_at is not None and raw_at != "":
                if not isinstance(raw_at, str) or _REFLECTION_AT_RE.fullmatch(raw_at) is None:
                    raise ValueError(f"reflection.at must be HH:MM (24-hour), found {raw_at!r}")
                raw["reflection"] = {"enabled": enabled, "at": raw_at, "skill_evals": skill_evals}
            elif enabled:
                raise ValueError("reflection.at is required when reflection is enabled")
            elif cfg.reflection is not None:
                raw["reflection"] = {"enabled": False, "at": cfg.reflection.at, "skill_evals": skill_evals}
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

    if "decision" in patch:
        dec = patch["decision"]
        if _is_disabled_section(dec):
            raw.pop("decision", None)
        else:
            if not isinstance(dec, dict):
                raise ValueError("decision must be an object")
            fields = ("url", "model", "access_token", "refresh")
            for field in fields:
                if field not in dec:
                    raise ValueError(f"decision.{field} is required")
            new_decision = {field: copy.deepcopy(dec[field]) for field in fields if field != "refresh"}
            if new_decision["access_token"] == SECRET_MASK:
                if cfg.decision is None:
                    raise ValueError("decision.access_token has no existing value to preserve")
                new_decision["access_token"] = cfg.decision.access_token
            ref = dec["refresh"]
            if ref is not None:
                if not isinstance(ref, dict):
                    raise ValueError("decision.refresh must be an object or null")
                for field in ("url", "device_url", "client_id", "refresh_token", "expires_at"):
                    if field not in ref:
                        raise ValueError(f"decision.refresh.{field} is required")
                refresh_token = ref["refresh_token"]
                expires_at = ref["expires_at"]
                parsed_expires = _require_aware_time(expires_at, "decision.refresh.expires_at")
                if refresh_token == SECRET_MASK:
                    if cfg.decision is None or cfg.decision.refresh is None:
                        raise ValueError("decision.refresh.refresh_token has no existing value to preserve")
                    refresh_token = cfg.decision.refresh.refresh_token
                    # A background refresh may have rotated both tokens since the admin form was loaded: keep
                    # its newer expiry instead of overwriting it with the stale timestamp from the form.
                    if dec["access_token"] == SECRET_MASK and cfg.decision.refresh.expires_at > parsed_expires:
                        expires_at = cfg.decision.refresh.expires_at.isoformat(timespec="seconds")
                new_decision["refresh"] = {
                    "url": ref["url"],
                    "device_url": ref["device_url"],
                    "client_id": ref["client_id"],
                    "refresh_token": refresh_token,
                    "expires_at": expires_at,
                }
            # save_config validates every field through _parse_decision.
            raw["decision"] = new_decision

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

    if "models" in patch:
        raw["models"] = copy.deepcopy(patch["models"])

    if "channels" in patch:
        if not isinstance(patch["channels"], dict):
            raise ValueError("channels must be an object")
        raw["channels"] = raw["channels"] | copy.deepcopy(patch["channels"])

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


# What a deployment adds to any prompt, after its base (the brain override, else the shipped file):
# <name>.extra.md is text with the base's {{placeholders}}; <name>.extra.sh is a shell script run on every load,
# whose output is added as it is (generated data, e.g. a device map that has to be current).
PROMPT_EXTRA_SUFFIX = ".extra.md"
PROMPT_COMMAND_SUFFIX = ".extra.sh"
PROMPT_COMMAND_TIMEOUT_SECONDS = 10


def run_prompt_command(path: Path) -> str:
    """The output of a prompt's command extra. RuntimeError when it fails or runs too long."""
    try:
        r = subprocess.run(
            ["/bin/sh", str(path)], capture_output=True, text=True, timeout=PROMPT_COMMAND_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{path} ran longer than {PROMPT_COMMAND_TIMEOUT_SECONDS} s") from e
    if r.returncode != 0:
        raise RuntimeError(f"{path} exited {r.returncode}: {r.stderr.strip()[-500:]}")
    return r.stdout.strip()


def load_prompt(name: str, /, **values: str) -> str:
    """Loads prompt `name`: its base, $PRIS_ROOT/brain/prompts/<name>.md (an override) or else the shipped
    prompts/<name>.md, then its extras from brain/prompts/ (<name>.extra.md, then the output of <name>.extra.sh),
    joined by blank lines. Read on every call so an edit applies to the next turn. Each {{key}} marker of the base
    and the .extra.md is replaced in one pass; a marker without a value raises KeyError. FileNotFoundError when
    there is no base, extras or not."""
    override = PROMPTS_DIR / f"{name}.md"
    shipped = SHIPPED_PROMPTS_DIR / f"{name}.md"
    extra = PROMPTS_DIR / f"{name}{PROMPT_EXTRA_SUFFIX}"
    command = PROMPTS_DIR / f"{name}{PROMPT_COMMAND_SUFFIX}"
    # User override in brain/prompts/ takes precedence over shipped default when present.
    if override.is_file():
        base = override
    elif shipped.is_file():
        base = shipped
    else:
        raise FileNotFoundError(f"Prompt {name!r} not found in {PROMPTS_DIR} or {SHIPPED_PROMPTS_DIR}")
    fill = lambda path: re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], path.read_text(encoding="utf-8").strip())
    parts = [fill(base)]
    # Both extras are optional by design: a deployment adds them only where it has something to add.
    if extra.is_file():
        parts.append(fill(extra))
    if command.is_file():
        parts.append(run_prompt_command(command))
    return "\n\n".join(part for part in parts if part)
