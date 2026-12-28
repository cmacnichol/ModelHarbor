"""Optional Playwright checks for the navigation: a tier's warning on every page (issue 336), a
full drive's in words (issue 337), the mark of the current page, the headings and the titles
(issue 341). Build the UI first. Run as for browser_download_again.py; BROWSER_SHOTS names a folder
for screenshots."""

import datetime as dt
import os
import re
from pathlib import Path

import pytest
from browser_support import browser_page
from playwright.sync_api import Page, expect
from test_automation import _add
from test_downloads import _make, _start, _tiers
from test_engines_page import LLAMA, _agent, _report
from test_import import REPO

from modelharbor import release
from modelharbor.catalog.models import Agent, utcnow
from modelharbor.db import new_session

GB = 10**9
PAGES = ["Discover", "Library", "Transfers", "Tiers", "Agents", "Engines", "Settings"]
FULL = "flash's disk is 95% full (5.0 GB free), past the tier's high-water mark of 90%"


def _shot(page: Page, name: str) -> None:
    if folder := os.environ.get("BROWSER_SHOTS"):
        page.screenshot(path=str(Path(folder) / f"{name}.png"))


def _free(gigabytes: int) -> None:
    """An agent reports this much free space of 100 GB on the drive of tier `flash`."""
    with new_session() as session:
        session.query(Agent).delete()
        session.add(Agent(name="nas-01", token_sha256="0" * 64, last_ping=utcnow(), tiers={
            "flash": {"reached": True, "free": gigabytes * GB, "total": 100 * GB,
                      "reported": dt.datetime.now(dt.UTC).isoformat()}}))
        session.commit()


@pytest.mark.parametrize("width", [1440, 375])
def test_a_tiers_warning_shows_on_every_page_and_goes_away(tmp_path: Path, width: int) -> None:
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path), enabled=False)
    source.search = lambda *a, **kw: []   # Discover is loaded with every page
    _free(5)
    with browser_page(client) as page:
        page.clock.install()
        page.set_viewport_size({"width": width, "height": 900})
        nav = page.get_by_role("navigation")
        link = nav.get_by_role("button", name="Tiers")
        mark = nav.get_by_role("img", name="1 tier has a warning")
        banner = page.get_by_role("region", name="Full drive warning")
        for name in PAGES:
            page.goto(f"http://testserver/#{name.lower()}")
            expect(mark).to_be_visible()
            expect(mark).to_be_in_viewport(ratio=1)   # also where the links scroll sideways
            expect(link).to_have_accessible_name(re.compile("1 tier has a warning"))
            expect(link).to_have_accessible_description(FULL)
            if name == "Tiers":   # it shows the warning under the tier itself
                expect(banner).to_have_count(0)
                expect(page.get_by_text(FULL)).to_be_visible()
            else:
                expect(banner).to_contain_text(FULL)
                expect(banner).to_be_in_viewport(ratio=1)
            _shot(page, f"nav-{name.lower()}-{width}")
        page.goto("http://testserver/#library")
        link.click()
        expect(page).to_have_url(re.compile("#tiers$"))
        expect(page.get_by_text(FULL)).to_be_visible()

        # The Tiers page and its link follow the same answer, and so does any other page.
        _free(50)
        page.clock.run_for(35_000)
        expect(page.get_by_text(FULL)).to_have_count(0)
        expect(mark).to_have_count(0)
        nav.get_by_role("button", name="Settings").click()
        _free(5)
        page.clock.run_for(35_000)
        expect(mark).to_be_visible()
        expect(banner).to_contain_text(FULL)
        _free(50)
        page.clock.run_for(35_000)
        expect(mark).to_have_count(0)
        expect(banner).to_have_count(0)
        expect(link).to_have_accessible_description("")


@pytest.mark.parametrize("width", [1440, 375])
def test_the_repository_and_version_are_on_every_page(tmp_path: Path, width: int) -> None:
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path), enabled=False)
    source.search = lambda *a, **kw: []
    settings = client.app.state.settings
    settings.agents.repo_url = "https://git.example.lan/fork/ModelHarbor"
    version = client.get("/api/health").json()["version"]
    with browser_page(client) as page:
        page.clock.install()
        page.set_viewport_size({"width": width, "height": 900})
        about = page.get_by_role("navigation").get_by_role("group", name="About")
        link = about.get_by_role("link", name="Repository")
        for name in PAGES:
            page.goto(f"http://testserver/#{name.lower()}")
            expect(link).to_have_attribute("href", settings.agents.repo_url)
            expect(link).to_have_attribute("target", "_blank")
            expect(about.get_by_text(version, exact=True)).to_be_visible()
        _shot(page, f"nav-about-{width}")

        # The release check is off until it is turned on; a newer release then shows.
        expect(about.get_by_text("is available")).to_have_count(0)
        page.goto("http://testserver/#settings")
        page.get_by_label("Check for a newer ModelHarbor").check()
        box = page.locator("section", has_text="Release check")
        box.get_by_role("button", name="Save").click()
        expect(box.get_by_text("Saved.")).to_be_visible()
        with new_session() as session:
            release.check_due(session, settings.agents.repo_url, utcnow(),
                              fetch=lambda _: ["v999.0.0"])
        page.clock.run_for(35_000)
        newer = about.get_by_role("link", name="999.0.0 is available")
        expect(newer).to_have_attribute(
            "href", f"{settings.agents.repo_url}/releases/tag/v999.0.0")
        _shot(page, f"nav-newer-{width}")


# A card with a second title, a level left out and a heading in HTML.
CARD = """# About it

Text.

#### Deep

<h2>Raw</h2>

# Another title
"""


def _headings(page: Page) -> list[tuple[int, str]]:
    """What a screen reader lists: a heading in a hidden part is not there."""
    return [(int(h.evaluate("e => e.tagName[1]")), h.text_content() or "")
            for h in page.get_by_role("heading").all()]


def _check(page: Page, h1: str, title: str, current: str) -> list[tuple[int, str]]:
    expect(page.get_by_role("heading", level=1)).to_have_text(h1)   # one, and only one
    expect(page).to_have_title(f"{title} · ModelHarbor")
    marked = page.get_by_role("navigation").locator("[aria-current]")
    expect(marked).to_have_count(1)
    expect(marked).to_have_attribute("aria-current", "page")
    expect(marked).to_contain_text(current)
    found = _headings(page)
    assert found[0][0] == 1, found
    for (above, _), (level, text) in zip(found, found[1:], strict=False):
        assert level <= above + 1, f"{text!r} skips a level: {found}"
    return found


def test_every_page_is_marked_named_and_has_its_headings_in_order(tmp_path: Path) -> None:
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.search = lambda *a, **kw: []
    source.card = lambda repo, revision: CARD
    _add("chat-small")
    assert _start(client, variant="Q8", alias="eight").status_code == 201   # waits in Transfers
    _report(client, _agent(client, "ai-01"), LLAMA)
    with browser_page(client) as page:
        page.goto("http://testserver/")
        _check(page, "Discover", "Discover", "Discover")

        page.goto(f"http://testserver/#model/{REPO}")
        expect(page.get_by_role("heading", name="About it")).to_be_visible()
        got = _check(page, REPO.split("/")[1], REPO, "Discover")
        assert [h for h in got if h[1] in ("About it", "Deep", "Raw", "Another title")] == [
            (3, "About it"), (4, "Deep"), (4, "Raw"), (3, "Another title")]

        page.goto("http://testserver/#library")
        page.get_by_role("button", name="chat-small", exact=True).click()
        expect(page.get_by_role("heading", name="chat-small", level=2)).to_be_visible()
        assert (3, "Copies") in _check(page, "Library", "Library", "Library")

        page.goto("http://testserver/#transfers")
        expect(page.get_by_role("heading", name="Statistics")).to_be_visible()
        _check(page, "Transfers", "Transfers", "Transfers")

        page.goto("http://testserver/#tiers")
        page.get_by_role("button", name="Evaluate").click()
        expect(page.get_by_role("heading", name="Actions")).to_be_visible()
        _check(page, "Storage tiers", "Tiers", "Tiers")

        page.goto("http://testserver/#agents")
        expect(page.get_by_role("heading", name="ai-01", level=2)).to_be_visible()
        page.get_by_role("button", name="Replace token").click()
        _check(page, "Agents", "Agents", "Agents")

        page.goto("http://testserver/#engines")
        expect(page.get_by_role("heading", name="ai-01")).to_be_visible()
        _check(page, "Engines", "Engines", "Engines")

        page.goto("http://testserver/#settings")
        expect(page.get_by_role("heading", name="Automation")).to_be_visible()
        _check(page, "Settings", "Settings", "Settings")


def test_a_page_that_waits_or_fails_still_has_its_heading(tmp_path: Path) -> None:
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.search = lambda *a, **kw: []
    source.card = lambda repo, revision: CARD
    with browser_page(client) as page:
        page.route(re.compile(r"/api/(agents|engines|settings|sources/hf/models/)"), lambda r:
                   r.fulfill(status=503, json={"detail": "the service is starting"}))
        for name in ("Agents", "Engines", "Settings"):
            page.goto(f"http://testserver/#{name.lower()}")
            expect(page.get_by_text("the service is starting")).to_be_visible()
            _check(page, name, name, name)
        page.goto(f"http://testserver/#model/{REPO}")
        expect(page.get_by_text("the service is starting")).to_be_visible()
        _check(page, REPO, REPO, "Discover")
