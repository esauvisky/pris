"""The connection to Pris and the life of a request: check, ask the owner, run, report."""
import asyncio
import logging
import time
import traceback
import unicodedata
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import jsonschema
from webauthn.helpers import bytes_to_base64url

from pris_bridge.approval import Approvals, Refused
from pris_bridge.config import ActionUse, Config
from pris_bridge.parts import Locked, Result, Secret

log = logging.getLogger("pris_bridge")
PROTOCOL = 1
RUN_SECONDS = 120
REPORT_SECONDS = 60
MAX_REASON = 500


def one_line(text: str) -> str:
    """Text from Pris for the owner's eyes: no line breaks or invisible characters that could imitate another row."""
    return " ".join("".join(" " if c.isspace() else c for c in text if c.isspace() or unicodedata.category(c)[0] != "C").split())


def holds_secret(value: Any, secrets: list[str]) -> bool:
    if isinstance(value, dict):
        return any(holds_secret(k, secrets) or holds_secret(v, secrets) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(holds_secret(v, secrets) for v in value)
    return any(secret in str(value) for secret in secrets)


class Withdrawn(Exception):
    """Pris no longer has the request."""


class Bridge:
    def __init__(self, cfg: Config, http: httpx.AsyncClient, notify: Callable[[str, str, str | None], Awaitable[str]],
                 approvals: Approvals) -> None:
        self.cfg = cfg
        self.http = http
        self.notify = notify  # desktop.notify
        self.approvals = approvals
        self.session = ""
        self.requests: dict[str, asyncio.Task] = {}
        self.busy: set[str] = set()  # owners with an open request
        self._names = {p.pris_user_id: p.name for p in cfg.people.values()}

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return await self.http.request(
            method, f"{self.cfg.url}/api/bridge/helper/{path}", headers={"Authorization": f"Bearer {self.cfg.token}"},
            timeout=40, **kwargs,
        )

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self._poll(group))

    async def _poll(self, group: asyncio.TaskGroup) -> None:
        while True:
            try:
                if not self.session:
                    await self._advertise()
                response = await self._call("GET", "next", params={"session": self.session})
            except httpx.TransportError as e:
                log.error("Pris unreachable (%s), trying again in 5 s", type(e).__name__)
                await asyncio.sleep(5)
                continue
            if response.status_code in (502, 503, 504):
                log.error("Pris unavailable (HTTP %s), trying again in 5 s", response.status_code)
                await asyncio.sleep(5)
            elif response.status_code == 409:
                # Pris restarted and has cancelled what was open. Nothing asked before may run after it.
                for task in self.requests.values():
                    task.cancel()
                self.session = ""
            elif response.status_code != 204:
                response.raise_for_status()
                await self.receive(response.json(), group)

    async def _advertise(self) -> None:
        actions = [
            {
                "name": use.name,
                "title": use.action.title,
                "description": use.action.description,
                "parameters": use.action.parameters,
                "owner_user_id": use.owner.pris_user_id,
                "requesters": sorted(use.requesters),
            }
            for use in self.cfg.actions.values()
        ]
        response = await self._call("POST", "actions", json={"protocol": PROTOCOL, "actions": actions})
        response.raise_for_status()
        self.session = response.json()["session"]
        log.info("connected, %d actions", len(actions))

    async def receive(self, message: dict[str, Any], group: asyncio.TaskGroup) -> None:
        kind, request_id = message["type"], message["id"]
        if kind == "request":
            task = group.create_task(self._request(message))
            self.requests[request_id] = task
            task.add_done_callback(lambda _: self.requests.pop(request_id))
        elif kind == "approve":
            try:
                self.approvals.passkey(request_id, message["credential"])
            except Refused as e:
                log.warning("approval of %s refused: %s", request_id, e)
                group.create_task(self._refuse(request_id, str(e)))
        elif kind in ("deny", "cancel"):
            try:
                self.approvals.withdraw(request_id, "denied" if kind == "deny" else "cancelled", "web" if kind == "deny" else "system")
            except Refused:
                # Already decided. A cancel also stops the action it started; a late denial comes after the answer.
                if kind == "cancel" and request_id in self.requests:
                    self.requests[request_id].cancel()
        else:
            raise ValueError(f"unknown message from Pris: {kind}")

    async def _refuse(self, request_id: str, why: str) -> None:
        try:
            await self._report(request_id, "refused", summary=why)
        except Withdrawn:
            log.info("request %s was already over", request_id)

    def _check(self, message: dict[str, Any]) -> ActionUse:
        use = self.cfg.actions.get(message["action"])
        if use is None:
            raise Refused("this computer has no such action")
        if message["requester_user_id"] not in use.requesters:
            raise Refused("this person may not ask for this action")
        if not 0 < len(one_line(message["reason"])) <= MAX_REASON:
            raise Refused(f"the reason must have 1 to {MAX_REASON} characters")
        try:
            jsonschema.validate(message["parameters"], use.action.parameters)
        except jsonschema.ValidationError as e:
            raise Refused(f"invalid parameters: {e.message}") from e
        if not use.owner.passkeys:
            raise Refused(f"no passkey is enrolled for {use.owner.name}: run pris-bridge enroll {use.owner.name} on the computer")
        if use.owner.name in self.busy:
            raise Refused("another request is waiting for the same person")
        return use

    async def _request(self, message: dict[str, Any]) -> None:
        request_id = message["id"]
        try:
            use = self._check(message)
        except Refused as e:
            await self._report(request_id, "failed", summary=str(e))
            return
        self.busy.add(use.owner.name)
        try:
            await self._ask_and_run(message, use)
        except Withdrawn:
            log.info("request %s was withdrawn", request_id)
        finally:
            self.busy.discard(use.owner.name)

    async def _ask_and_run(self, message: dict[str, Any], use: ActionUse) -> None:
        request_id = message["id"]
        rows = [(one_line(k), one_line(v)) for k, v in use.action.rows(message["parameters"])]
        rows += [("Account", f"{secret.label} ({secret.source_name})") for secret in use.secrets.values()]
        # Shown on this computer, where the server cannot change it: what the owner's page has to match.
        text = "\n".join([
            *(f"{k}: {v}" for k, v in rows), f"Asked by: {self._names[message['requester_user_id']]}",
            f"Reason, written by Pris: {one_line(message['reason'])}",
        ])
        pending = self.approvals.open(request_id, use.owner)
        waiting = asyncio.create_task(self.approvals.wait(request_id))
        shown = None
        outcome = "Failed"
        try:
            shown = await self.notify(f"{use.owner.name}, approve? {use.action.title}", text, None)
            await self._report(request_id, "pending", card={
                "challenge": bytes_to_base64url(pending.challenge), "expires_at": pending.expires_at,
                "passkeys": [key.id for key in use.owner.passkeys], "title": use.action.title,
                "rows": [{"label": k, "value": v} for k, v in rows],
            })
            decision = await waiting
            outcome = decision.outcome.capitalize()
            if decision.outcome != "approved":
                await self._report(request_id, decision.outcome, via=decision.via)
                return
            await self._report(request_id, "running", via=decision.via)
            ok, result = await self._run(use, message["parameters"])
            outcome = "Done" if ok else "Failed"
            await self._report(request_id, "completed" if ok else "failed", summary=result.summary, data=result.data)
        except (asyncio.CancelledError, Withdrawn):
            outcome = "Cancelled"
            raise
        except Exception as e:
            log.exception("request %s failed", request_id)
            await self._report(request_id, "failed", summary=f"the helper failed: {type(e).__name__}: {e}")
        finally:
            waiting.cancel()
            if shown is not None:
                try:
                    await self.notify(f"{outcome}: {use.action.title}", text, shown)
                except RuntimeError as e:
                    # The request is over either way.
                    log.error("could not update the notification: %s", e)

    async def _run(self, use: ActionUse, parameters: dict[str, Any]) -> tuple[bool, Result]:
        """(whether it worked, what may leave this computer)."""
        secrets: dict[str, Secret] = {}
        ok = False
        try:
            async with asyncio.timeout(RUN_SECONDS):
                for slot, secret in use.secrets.items():
                    try:
                        secrets[slot] = await secret.source.read(secret.ref)
                    except Locked:
                        return False, Result(f"{secret.source_name} is locked. Unlock it on the computer, then ask again.")
                result = await use.action.run(parameters, secrets)
            ok = True
        except TimeoutError:
            result = Result(f"stopped after {RUN_SECONDS} seconds")
        except Exception as e:
            result = Result(f"{type(e).__name__}: {e}")
            # Frames only: the message is logged once it is known to hold no secret.
            log.error("action %s failed:\n%s", use.name, "".join(traceback.format_tb(e.__traceback__)))
        confidential = [value for secret in secrets.values() for value in secret.confidential_values()]
        if holds_secret([result.summary, result.data], confidential):
            log.error("the result of %s held a secret and was dropped", use.name)
            return False, Result("the result held a secret, so it was dropped")
        if not ok:
            log.error("%s: %s", use.name, result.summary)
        return ok, result

    async def _report(self, request_id: str, status: str, **fields: Any) -> None:
        deadline = time.monotonic() + REPORT_SECONDS
        while True:
            try:
                response = await self._call("POST", f"requests/{request_id}", json={"session": self.session, "status": status, **fields})
            except httpx.TransportError as e:
                if time.monotonic() >= deadline:
                    raise
                log.error("could not report %s (%s), trying again in 2 s", status, type(e).__name__)
                await asyncio.sleep(2)
                continue
            if response.status_code in (404, 409):
                raise Withdrawn
            response.raise_for_status()
            return
