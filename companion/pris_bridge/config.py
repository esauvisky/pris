"""The local configuration: who approves, where secrets come from and which actions exist. Pris never sees it."""
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pris_bridge.parts import Action, Source

CONFIG_PATH = Path("~/.config/pris-bridge/config.json").expanduser()


@dataclass(frozen=True)
class Passkey:
    id: str  # base64url
    public_key: str  # base64url


@dataclass(frozen=True)
class Person:
    name: str
    pris_user_id: str
    telegram_id: int
    passkeys: tuple[Passkey, ...]


@dataclass(frozen=True)
class SecretUse:
    source_name: str
    source: Source
    ref: str
    label: str  # how the owner knows the account, shown on every request


@dataclass(frozen=True)
class ActionUse:
    name: str
    action: Action
    owner: Person
    requesters: frozenset[str]  # Pris user ids
    secrets: dict[str, SecretUse]


@dataclass(frozen=True)
class Config:
    url: str  # also the origin passkeys sign for
    host: str
    token: str
    bot_token: str
    people: dict[str, Person]
    actions: dict[str, ActionUse]


def _keys(where: str, spec: dict[str, Any], *names: str) -> None:
    if set(spec) != set(names):
        raise ValueError(f"{where}: expected the keys {sorted(names)}, found {sorted(spec)}")


def parse(raw: dict[str, Any], source_types: dict, action_types: dict[str, Action]) -> Config:
    _keys("config", raw, "pris", "telegram", "people", "sources", "actions")
    _keys("pris", raw["pris"], "url", "token")
    _keys("telegram", raw["telegram"], "bot_token")
    url = urlsplit(raw["pris"]["url"])
    if url.scheme != "https" or f"https://{url.netloc}" != raw["pris"]["url"]:
        raise ValueError("pris.url must be https://<host> with nothing after it")

    people = {}
    for name, spec in raw["people"].items():
        _keys(f"people.{name}", spec, "pris_user_id", "telegram_id", "passkeys")
        people[name] = Person(
            name, spec["pris_user_id"], int(spec["telegram_id"]), tuple(Passkey(**key) for key in spec["passkeys"]),
        )
    source_owner = {}
    sources = {}
    for name, spec in raw["sources"].items():
        source_owner[name] = people[spec["owner"]]
        sources[name] = source_types[spec["type"]](spec)

    actions = {}
    for name, spec in raw["actions"].items():
        _keys(f"actions.{name}", spec, "owner", "requesters", "secrets")
        action = action_types[name]
        owner = people[spec["owner"]]
        if set(spec["secrets"]) != action.slots:
            raise ValueError(f"actions.{name}: needs the secrets {sorted(action.slots)}")
        secrets = {}
        for slot, use in spec["secrets"].items():
            _keys(f"actions.{name}.secrets.{slot}", use, "source", "ref", "label")
            if source_owner[use["source"]] is not owner:
                raise ValueError(f"actions.{name}: source {use['source']} does not belong to {owner.name}")
            sources[use["source"]].check_ref(use["ref"])
            secrets[slot] = SecretUse(use["source"], sources[use["source"]], use["ref"], use["label"])
        requesters = frozenset(people[person].pris_user_id for person in spec["requesters"])
        actions[name] = ActionUse(name, action, owner, requesters, secrets)
    return Config(raw["pris"]["url"], url.hostname, raw["pris"]["token"], raw["telegram"]["bot_token"], people, actions)


def read_raw(path: Path = CONFIG_PATH) -> dict[str, Any]:
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PermissionError(f"{path} must have mode 600")
    return json.loads(path.read_text(encoding="utf-8"))


def load(path: Path = CONFIG_PATH) -> Config:
    from pris_bridge.actions import ACTIONS
    from pris_bridge.sources import SOURCES

    return parse(read_raw(path), SOURCES, ACTIONS)


def add_passkey(person: str, key: Passkey, path: Path = CONFIG_PATH) -> None:
    raw = read_raw(path)
    raw["people"][person]["passkeys"].append({"id": key.id, "public_key": key.public_key})
    fd, tmp = tempfile.mkstemp(dir=path.parent)  # mode 600
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
