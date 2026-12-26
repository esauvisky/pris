"""Decides whether an owner approved a request. Everything it trusts is in this process or in the local
configuration: nothing Pris sends can approve, only a signature or a tap that is checked here."""
import asyncio
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from webauthn import verify_authentication_response
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidJSONStructure

from pris_bridge.config import Person

APPROVAL_SECONDS = 300


class Refused(Exception):
    """The answer does not count. The request stays as it was."""


@dataclass(frozen=True)
class Decision:
    outcome: str  # approved, denied, expired, cancelled
    via: str  # telegram, web, system


@dataclass
class Pending:
    owner: Person
    challenge: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    # Names the request on the Telegram buttons, so that a button cannot be made up from a request id.
    token: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    deadline: float = field(default_factory=lambda: time.monotonic() + APPROVAL_SECONDS)
    expires_at: float = field(default_factory=lambda: time.time() + APPROVAL_SECONDS)
    decided: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class Approvals:
    def __init__(self, origin: str, rp_id: str) -> None:
        self.origin = origin
        self.rp_id = rp_id
        self._pending: dict[str, Pending] = {}

    def open(self, request_id: str, owner: Person) -> Pending:
        if request_id in self._pending:
            raise ValueError(f"request {request_id} is already open")
        self._pending[request_id] = Pending(owner)
        return self._pending[request_id]

    async def wait(self, request_id: str) -> Decision:
        """The first valid answer, or expired. The request cannot be answered any more afterwards."""
        pending = self._pending[request_id]
        try:
            async with asyncio.timeout(pending.deadline - time.monotonic()):
                return await pending.decided
        except TimeoutError:
            return Decision("expired", "system")
        finally:
            del self._pending[request_id]

    def _answerable(self, request_id: str) -> Pending:
        pending = self._pending.get(request_id)
        if pending is None or pending.decided.done() or time.monotonic() >= pending.deadline:
            raise Refused("this request is no longer open")
        return pending

    def telegram(self, token: str, telegram_id: int, approve: bool) -> None:
        request_id = next((rid for rid, p in self._pending.items() if p.token == token), "")
        pending = self._answerable(request_id)
        if telegram_id != pending.owner.telegram_id:
            raise Refused("only the owner can answer this")
        pending.decided.set_result(Decision("approved" if approve else "denied", "telegram"))

    def passkey(self, request_id: str, credential: dict[str, Any]) -> None:
        pending = self._answerable(request_id)
        keys = {key.id: key.public_key for key in pending.owner.passkeys}
        if credential.get("id") not in keys:
            raise Refused("this passkey is not enrolled for the owner")
        try:
            verify_authentication_response(
                credential=credential,
                expected_challenge=pending.challenge,
                expected_rp_id=self.rp_id,
                expected_origin=self.origin,
                credential_public_key=base64url_to_bytes(keys[credential["id"]]),
                # Synced passkeys do not count. A signature is good for one challenge, and a challenge for one answer.
                credential_current_sign_count=0,
                require_user_verification=True,
            )
        except (InvalidAuthenticationResponse, InvalidJSONStructure) as e:
            raise Refused(f"the passkey signature is not valid: {e}") from e
        pending.decided.set_result(Decision("approved", "web"))

    def withdraw(self, request_id: str, outcome: str, via: str) -> None:
        """Denied or cancelled through Pris. Needs no proof: it can only prevent a use."""
        if outcome not in ("denied", "cancelled"):
            raise ValueError(f"not a withdrawal: {outcome}")
        self._answerable(request_id).decided.set_result(Decision(outcome, via))
