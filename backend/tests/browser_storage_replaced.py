"""Optional Playwright check of Storage replaced on the Tiers page and the Library's mark for
a missing copy (issue 459). Build the UI first."""

import os

from browser_support import browser_page
from playwright.sync_api import expect
from test_automation import _add, env  # noqa: F401
from test_storage_replaced import _assign, _copies


def test_storage_is_marked_replaced_after_its_preview(env):  # noqa: F811
    client, _, _ = env
    _add("pinned", on=("ssd", "flash"))
    _add("only", on=("ssd",))
    _assign("pinned", "ssd")
    shots = os.environ.get("SHOTS")
    with browser_page(client) as page:
        page.goto("http://testserver/#tiers")
        button = page.get_by_role("button", name="Storage replaced…").first
        button.click()
        panel = page.get_by_role("group", name="Storage of ssd was replaced")
        expect(panel.get_by_role("list", name="Models with no other copy")).to_contain_text("only")
        expect(panel.get_by_role("list", name="Other models")).to_contain_text(
            "copied from flash without a further approval")
        if shots:
            page.screenshot(path=f"{shots}/tiers.png", full_page=True)
        panel.get_by_role("button", name="Cancel").click()
        assert _copies(client, "only") == {"ssd": "verified"}

        button.click()
        panel.get_by_role("button", name="Mark copies missing").click()
        expect(panel).to_have_count(0)
        assert _copies(client, "only") == {"ssd": "missing"}
        button.click()
        expect(panel).to_contain_text("there is nothing to mark")
        panel.get_by_role("button", name="Close").click()

        page.goto("http://testserver/#library")
        expect(page.get_by_text("no verified copy", exact=True)).to_be_visible()
        expect(page.get_by_text("copy missing", exact=True)).to_be_visible()
        if shots:
            page.get_by_text("only", exact=True).first.click()
            page.wait_for_timeout(300)
            page.screenshot(path=f"{shots}/library.png", full_page=True)
