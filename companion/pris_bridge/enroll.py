"""Creates a passkey for an owner. The page has Pris's address, which a passkey is bound to, but this program answers
it: nothing is loaded from the server, which could otherwise enroll a key of its own."""
import contextlib
import json
import secrets
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

from playwright.async_api import Page, Route, async_playwright
from webauthn import generate_registration_options, options_to_json, verify_registration_response
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor, ResidentKeyRequirement, UserVerificationRequirement,
)

from pris_bridge.config import Config, Passkey, Person

PAGE = """<!doctype html><meta charset="utf-8"><title>Enroll a passkey</title>
<body style="font: 18px system-ui; max-width: 32rem; margin: 15vh auto">
<h1>Passkey for __NAME__</h1><p>It will approve requests in the Pris web chat.</p>
<button style="font: inherit; padding: .5rem 1rem">Create passkey</button><p id="said" role="status"></p>
<script>
document.querySelector("button").onclick = async () => {
  try {
    const publicKey = PublicKeyCredential.parseCreationOptionsFromJSON(__OPTIONS__);
    const credential = await navigator.credentials.create({publicKey});
    window.enrolled = credential.toJSON();
    document.getElementById("said").textContent = "Done. You can close this window.";
  } catch (e) {
    document.getElementById("said").textContent = `Not created: ${e.message}`;
  }
};
</script>"""


async def create_passkey(cfg: Config, person: Person, page) -> Passkey:
    """Shows the page in an open browser page and waits for the owner to create the passkey."""
    challenge = secrets.token_bytes(32)
    options = generate_registration_options(
        rp_id=cfg.host, rp_name="Pris", user_name=person.name, user_id=person.pris_user_id.encode(), challenge=challenge,
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(key.id)) for key in person.passkeys],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED, user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    address = f"{cfg.url}/bridge-enroll"
    document = PAGE.replace("__OPTIONS__", options_to_json(options).replace("<", "\\u003c")).replace(
        "__NAME__", json.dumps(person.name, ensure_ascii=False)[1:-1].replace("&", "&amp;").replace("<", "&lt;"))

    async def answer(route: Route) -> None:
        if route.request.url == address:
            await route.fulfill(status=200, content_type="text/html", body=document)
        else:
            await route.abort()

    await page.context.route("**/*", answer)
    await page.goto(address)
    await page.wait_for_function("window.enrolled", timeout=0)
    verified = verify_registration_response(
        credential=await page.evaluate("window.enrolled"), expected_challenge=challenge, expected_rp_id=cfg.host,
        expected_origin=cfg.url, require_user_verification=True,
    )
    return Passkey(bytes_to_base64url(verified.credential_id), bytes_to_base64url(verified.credential_public_key))


@contextlib.asynccontextmanager
async def enrollment_page(headless: bool) -> AsyncIterator[Page]:
    """A page in a Chrome profile that exists only for the enrollment."""
    with tempfile.TemporaryDirectory(prefix="pris-bridge-") as profile:
        # A page this program answers has no certificate, and Chrome refuses passkeys there without this setting.
        preferences = Path(profile) / "Default" / "Preferences"
        preferences.parent.mkdir()
        preferences.write_text(json.dumps({"webauthn": {"allow_with_broken_certs": True}}))
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(profile, channel="chrome", headless=headless)
            try:
                yield context.pages[0]
            finally:
                await context.close()


async def enroll(cfg: Config, person: Person) -> Passkey:
    async with enrollment_page(headless=False) as page:
        return await create_passkey(cfg, person, page)
