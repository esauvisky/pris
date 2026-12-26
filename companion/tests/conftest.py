import hashlib
import json

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url, encode_cbor

from pris_bridge import config
from pris_bridge.parts import Action, Locked, Result, Secret

ORIGIN = "https://pris.example"


class SoftKey:
    """A passkey in software."""

    def __init__(self, name: str) -> None:
        self.id = bytes_to_base64url(name.encode())
        self._key = ec.generate_private_key(ec.SECP256R1())
        numbers = self._key.public_key().public_numbers()
        self.public_key = bytes_to_base64url(encode_cbor(
            {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}))

    def sign(self, challenge: bytes, *, origin: str = ORIGIN, rp_id: str = "pris.example", verified: bool = True) -> dict:
        client = json.dumps({"type": "webauthn.get", "challenge": bytes_to_base64url(challenge), "origin": origin}).encode()
        auth = hashlib.sha256(rp_id.encode()).digest() + bytes([0x05 if verified else 0x01]) + bytes(4)
        signature = self._key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": self.id, "rawId": self.id, "type": "public-key", "clientExtensionResults": {},
            "response": {"clientDataJSON": bytes_to_base64url(client), "authenticatorData": bytes_to_base64url(auth),
                         "signature": bytes_to_base64url(signature)},
        }


class StubSource:
    def __init__(self, spec: dict) -> None:
        self.reads: list[str] = []
        self.locked = False

    def check_ref(self, ref: str) -> None:
        if not ref.isdigit():
            raise ValueError(ref)

    async def read(self, ref: str) -> Secret:
        self.reads.append(ref)
        if self.locked:
            raise Locked
        return Secret({"username": "emi", "password": "hunter2-secret"}, frozenset({"password"}))


async def _echo(parameters, secrets):
    say = parameters["say"]
    if say == "leak":
        return Result("fine", {"deep": [{"x": f"<{secrets['login']['password']}>"}]})
    if say == "leak-error":
        raise RuntimeError(f"typed {secrets['login']['password']}")
    if say == "boom":
        raise RuntimeError("the site is down")
    return Result(f"said {say}", {"user": secrets["login"]["username"]})


ECHO = Action(
    title="Say something", description="Test action",
    parameters={"type": "object", "properties": {"say": {"type": "string"}}, "required": ["say"], "additionalProperties": False},
    slots=frozenset({"login"}), rows=lambda p: [("Say", p["say"])], run=_echo,
)


@pytest.fixture
def keys():
    return {"emi": SoftKey("emi-key"), "jazz": SoftKey("jazz-key")}


@pytest.fixture
def raw(keys):
    def person(name, telegram_id):
        return {"pris_user_id": f"u-{name}", "telegram_id": telegram_id,
                "passkeys": [{"id": keys[name].id, "public_key": keys[name].public_key}]}

    def action(name):
        return {"owner": name, "requesters": ["emi"],
                "secrets": {"login": {"source": f"{name}-stub", "ref": "1", "label": "Personal"}}}

    return {
        "pris": {"url": ORIGIN, "token": "helper-token"},
        "telegram": {"bot_token": "bot-token"},
        "people": {"emi": person("emi", 111), "jazz": person("jazz", 222)},
        "sources": {"emi-stub": {"type": "stub", "owner": "emi"}, "jazz-stub": {"type": "stub", "owner": "jazz"}},
        "actions": {"emi.echo": action("emi"), "jazz.echo": action("jazz")},
    }


@pytest.fixture
def parse():
    return lambda raw: config.parse(raw, {"stub": StubSource}, {"emi.echo": ECHO, "jazz.echo": ECHO})


@pytest.fixture
def cfg(raw, parse):
    return parse(raw)
