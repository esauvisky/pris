import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

PRIS_ROOT = Path(os.environ["PRIS_ROOT"])
CONFIG_PATH = PRIS_ROOT / "config.json"
BRAIN_DIR = PRIS_ROOT / "brain"
SKILLS_DIR = BRAIN_DIR / "skills"
MEMORY_DIR = BRAIN_DIR / "memory"
SCRIPTS_DIR = BRAIN_DIR / "scripts"
PROMPTS_DIR = BRAIN_DIR / "prompts"
DATA_DIR = PRIS_ROOT / "data"
DB_PATH = DATA_DIR / "pris.db"
CONVERSATIONS_DIR = DATA_DIR / "conversations"
CLAUDE_CONFIG_DIR = DATA_DIR / "claude-config"
WORKSPACE_DIR = PRIS_ROOT / "workspace"


@dataclass(frozen=True)
class Config:
    raw: dict

    @property
    def cpa_base_url(self) -> str:
        return self.raw["cpa"]["base_url"].rstrip("/")

    @property
    def cpa_api_key(self) -> str:
        return self.raw["cpa"]["api_key"]

    @property
    def default_model(self) -> str:
        return self.raw["cpa"]["default_model"]

    @property
    def subagent_model(self) -> str:
        return self.raw["cpa"]["subagent_model"]

    @property
    def voice_model(self) -> str:
        return self.raw["cpa"]["voice_model"]

    @property
    def effort(self) -> str:
        return self.raw["cpa"]["effort"]

    @property
    def voice_effort(self) -> str:
        return self.raw["cpa"]["voice_effort"]

    @property
    def telegram_bot_token(self) -> str:
        return self.raw["telegram"]["bot_token"]

    @property
    def telegram_allowed_users(self) -> dict[str, str]:
        return {str(k): str(v) for k, v in self.raw["telegram"]["allowed_users"].items()}

    @property
    def telegram_home_channel(self) -> str:
        return str(self.raw["telegram"]["home_channel"])

    def resolve_telegram_target(self, target: str) -> tuple[int, int | None]:
        """(chat_id, topic_id) for "<chat_id>", "<chat_id>:<topic_id>" or the name of an allowed user.
        Only chats in telegram.allowed_users and the chat of telegram.home_channel can be targeted."""
        target = target.strip()
        allowed = self.telegram_allowed_users
        numeric = re.fullmatch(r"(-?\d+)(?::(\d+))?", target)
        if numeric is None:
            ids = [uid for uid, name in allowed.items() if name.casefold() == target.casefold()]
            if len(ids) != 1:
                raise ValueError(f"Telegram target {target!r} matches {len(ids)} names in telegram.allowed_users")
            return int(ids[0]), None
        chat_id, topic_id = numeric.groups()
        if chat_id not in allowed and chat_id != self.telegram_home_channel.partition(":")[0]:
            raise ValueError(f"Telegram chat {chat_id} is neither in telegram.allowed_users nor telegram.home_channel")
        return int(chat_id), None if topic_id is None else int(topic_id)

    @property
    def dashboard_host(self) -> str:
        return self.raw["dashboard"]["host"]

    @property
    def dashboard_port(self) -> int:
        return int(self.raw["dashboard"]["port"])

    @property
    def dashboard_username(self) -> str:
        return self.raw["dashboard"]["username"]

    @property
    def nabu_host(self) -> str:
        return self.raw["nabu_voice"]["host"]

    @property
    def nabu_port(self) -> int:
        return int(self.raw["nabu_voice"]["port"])

    @property
    def nabu_api_key(self) -> str:
        return self.raw["nabu_voice"]["api_key"]

    @property
    def nabu_wait_seconds(self) -> float:
        return float(self.raw["nabu_voice"]["wait_seconds"])

    @property
    def nabu_ack(self) -> str:
        return self.raw["nabu_voice"]["ack"]

    @property
    def nabu_satellite_entity(self) -> str:
        return self.raw["nabu_voice"]["satellite_entity"]

    @property
    def browser_cdp_url(self) -> str:
        return self.raw["browser"]["cdp_url"]

    @property
    def browser_novnc_url(self) -> str:
        return self.raw["browser"]["novnc_url"]

    @property
    def ha_url(self) -> str:
        return self.raw["homeassistant"]["url"].rstrip("/")

    @property
    def ha_token(self) -> str:
        return self.raw["homeassistant"]["token"]

    @property
    def tralha_url(self) -> str:
        return self.raw["tralha"]["url"].rstrip("/")

    @property
    def tralha_api_token(self) -> str:
        return self.raw["tralha"]["api_token"]

    @property
    def groq_api_key(self) -> str:
        return self.raw["voice"]["groq_api_key"]

    @property
    def groq_stt_model(self) -> str:
        return self.raw["voice"]["groq_stt_model"]

    @property
    def elevenlabs_api_key(self) -> str:
        return self.raw["voice"]["elevenlabs_api_key"]

    @property
    def elevenlabs_voice_id(self) -> str:
        return self.raw["voice"]["elevenlabs_voice_id"]

    @property
    def elevenlabs_model_id(self) -> str:
        return self.raw["voice"]["elevenlabs_model_id"]

    @property
    def reset_at_hour(self) -> int:
        return int(self.raw["session_reset"]["at_hour"])

    @property
    def reset_idle_minutes(self) -> int:
        return int(self.raw["session_reset"]["idle_minutes"])

    def child_env(self) -> dict[str, str]:
        return {
            "ANTHROPIC_BASE_URL": self.cpa_base_url,
            "ANTHROPIC_API_KEY": self.cpa_api_key,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # A turn ends at its result and the CLI is closed there, which kills whatever it left in the
            # background. Without this the CLI starts the worker subagent in the background by default: the
            # turn then ends with "the worker is still running" and its findings never arrive.
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "CLAUDE_CONFIG_DIR": str(CLAUDE_CONFIG_DIR),
            "PRIS_ROOT": str(PRIS_ROOT),
            "PRIS_BRAIN": str(BRAIN_DIR),
            "PRIS_WORKSPACE": str(WORKSPACE_DIR),
            "HASS_URL": self.ha_url,
            "HASS_TOKEN": self.ha_token,
            "TRALHA_URL": self.tralha_url,
            "TRALHA_API_TOKEN": self.tralha_api_token,
            "GROQ_API_KEY": self.groq_api_key,
            "TZ": "America/Sao_Paulo",
        }


def load_config() -> Config:
    return Config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))


def load_prompt(name: str, /, **values: str) -> str:
    """The text of brain/prompts/<name>.md, read on every call so an edit applies to the next turn.
    Each {{key}} marker in the file is replaced by the value passed for that key, in one pass over the
    file text: a value is never scanned for markers. A marker without a value raises KeyError."""
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()
    return re.sub(r"\{\{(\w+)\}\}", lambda marker: values[marker.group(1)], text)
