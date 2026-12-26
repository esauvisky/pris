"""In the installed Google Chrome, headless. Nothing here leaves this computer."""
import asyncio

import pytest
from playwright.async_api import Error

from conftest import ORIGIN
from pris_bridge.actions import demo
from pris_bridge.approval import Approvals
from pris_bridge.browser import temporary_page, type_secret
from pris_bridge.config import Person
from pris_bridge.enroll import create_passkey, enrollment_page
from pris_bridge.parts import Secret

SIGN = """async ([challenge, id]) => {
  const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(
    {challenge, rpId: "pris.example", userVerification: "required", allowCredentials: [{type: "public-key", id}]});
  return (await navigator.credentials.get({publicKey})).toJSON();
}"""


def login(password):
    return {"login": Secret({"username": demo.USERNAME, "password": password}, frozenset({"password"}))}


def test_the_demo_action_signs_in_and_reads_the_order():
    result = asyncio.run(demo.ORDER_STATUS.run({"order": "1002"}, login(demo.PASSWORD)))
    assert result.data == {"order": "1002", "status": "Out for delivery"}


def test_the_demo_action_reports_a_refused_login():
    with pytest.raises(RuntimeError, match="refused the login"):
        asyncio.run(demo.ORDER_STATUS.run({"order": "1002"}, login("wrong")))


def test_a_secret_is_not_typed_into_another_origin():
    async def go():
        with demo.shop() as origin:
            async with temporary_page() as page:
                await page.goto(origin)
                field = page.locator("[name=password]")
                with pytest.raises(Error) as e:
                    await type_secret(field, "hunter2-secret", "https://shop.example")
                assert "refusing to type" in str(e.value) and "hunter2-secret" not in str(e.value)
                assert await field.input_value() == ""

    asyncio.run(go())


def test_chrome_asks_for_a_device_on_the_enrollment_page(cfg):
    """Without a virtual authenticator, which makes Chrome skip its check of the page's certificate."""
    async def go():
        async with enrollment_page(headless=True) as page:
            making = asyncio.create_task(create_passkey(cfg, Person("emi", "u-emi", ()), page))
            await page.get_by_role("button", name="Create passkey").click()
            await page.wait_for_timeout(1500)
            said = await page.locator("#said").inner_text()
            making.cancel()
            return said

    assert asyncio.run(go()) == ""


def test_a_passkey_made_on_the_local_page_approves_a_request(cfg):
    async def go():
        async with temporary_page() as page:
            cdp = await page.context.new_cdp_session(page)
            await cdp.send("WebAuthn.enable")
            await cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
                "protocol": "ctap2", "transport": "internal", "hasResidentKey": True, "hasUserVerification": True,
                "isUserVerified": True, "automaticPresenceSimulation": True}})
            person = Person("emi", "u-emi", ())
            making = asyncio.create_task(create_passkey(cfg, person, page))
            await page.get_by_role("button", name="Create passkey").click()
            key = await asyncio.wait_for(making, 10)
            approvals = Approvals(ORIGIN, "pris.example")
            pending = approvals.open("r1", Person("emi", "u-emi", (key,)))
            from webauthn.helpers import bytes_to_base64url
            approvals.passkey("r1", await page.evaluate(SIGN, [bytes_to_base64url(pending.challenge), key.id]))
            return (await approvals.wait("r1")).outcome

    assert asyncio.run(go()) == "approved"
