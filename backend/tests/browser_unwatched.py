"""Optional Playwright checks for the unwatched serving tier (issue 309): the Engines page, the
Library's inspector, the removal confirmation and the starter agent.yml. Build the UI first."""

import os
from pathlib import Path

from browser_support import browser_page
from playwright.sync_api import Page, expect
from test_unwatched import LLAMA, World


def _shot(page: Page, name: str) -> None:
    if folder := os.environ.get("BROWSER_SHOTS"):
        page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=True)


def test_the_pages_say_that_use_is_not_known_until_an_engine_is_listed(tmp_path):
    world = World(tmp_path)
    world.client.app.state.hf.search = lambda *a, **kw: []   # Discover loads with every page
    world.agent("ai-01")
    world.agent("workstation", tiers=("flash",), engines=[LLAMA])
    world.model("chat-small")
    with browser_page(world.client) as page:
        page.goto("http://testserver/#engines")
        warning = page.get_by_text("Not known what is loaded on ssd.")
        expect(warning).to_be_visible()
        expect(page.get_by_text("in the agent.yml of ai-01")).to_be_visible()
        expect(page.get_by_role("heading", name="workstation")).to_be_visible()
        _shot(page, "engines")

        page.goto("http://testserver/#library")
        page.get_by_text("chat-small", exact=True).first.click()
        expect(page.get_by_text("Not known", exact=True)).to_be_visible()
        expect(page.get_by_text("Not in use", exact=True)).to_have_count(0)
        page.get_by_role("button", name="Remove model…").click()
        expect(page.get_by_text("It is not known whether chat-small is in use")).to_be_visible()
        _shot(page, "library")

        page.goto("http://testserver/#agents")
        page.get_by_text("Install an agent").click()
        expect(page.get_by_text("#engines:")).to_be_visible()
        _shot(page, "agents")

        assert world.hello("ai-01", engines=[LLAMA]) == 200
        page.goto("http://testserver/#engines")
        page.reload()
        expect(page.get_by_role("heading", name="ai-01")).to_be_visible()
        expect(warning).to_have_count(0)
        page.goto("http://testserver/#library")
        page.get_by_text("chat-small", exact=True).first.click()
        expect(page.get_by_text("Not in use", exact=True)).to_be_visible()


def test_with_no_engine_anywhere_only_the_warning_is_shown(tmp_path):
    world = World(tmp_path)
    world.client.app.state.hf.search = lambda *a, **kw: []
    with browser_page(world.client) as page:
        page.goto("http://testserver/#engines")
        expect(page.get_by_text("Choose an agent for ssd on the Tiers page")).to_be_visible()
        expect(page.get_by_text("No engines reported")).to_have_count(0)
        world.tier(role="ready")
        page.reload()
        expect(page.get_by_text("No engines reported")).to_be_visible()
