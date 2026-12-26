"""A temporary Chrome context for one action, and the only way a secret gets typed into a page."""
import contextlib
from collections.abc import AsyncIterator

from playwright.async_api import Locator, Page, async_playwright

# The origin is checked in the same step that types: the page cannot navigate in between. Errors thrown here name
# no value, unlike those of Locator.fill, whose call log can hold what was typed.
_TYPE = """(el, [value, origin]) => {
  if (location.origin !== origin) throw new Error(`refusing to type a secret into ${location.origin}`);
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
}"""


@contextlib.asynccontextmanager
async def temporary_page() -> AsyncIterator[Page]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=True)
        try:
            yield await browser.new_page()
        finally:
            await browser.close()


async def type_secret(field: Locator, value: str, origin: str) -> None:
    await field.evaluate(_TYPE, [value, origin])
