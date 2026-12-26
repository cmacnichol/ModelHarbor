"""Optional Playwright checks for a front door's workloads on the Engines page (issue 335). Build
the UI first. Run as for browser_download_again.py; BROWSER_SHOTS names a folder for screenshots."""

import datetime as dt
import os
from pathlib import Path

import pytest
from browser_support import browser_page
from playwright.sync_api import Page, expect
from sqlalchemy import select
from test_downloads import _make, _tiers
from test_engines_page import LLAMA, _agent, _report

from modelharbor.catalog.models import Artifact, EngineStatus, utcnow
from modelharbor.db import new_session

BERTH = {"name": "berth", "type": "berth", "url": "http://127.0.0.1:8769", "activity": "api"}
WORKLOADS = [
    {"name": "coding-default", "alias": "coder-large", "draft": "coder-draft"},
    {"name": "writing-quality-with-a-long-name", "draft": None,
     "alias": "an-alias-that-no-artifact-in-the-library-has-had-yet-8bit"}]


def _shot(page: Page, name: str) -> None:
    if folder := os.environ.get("BROWSER_SHOTS"):
        page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("width", [1440, 375])
def test_a_front_door_lists_its_workloads(tmp_path: Path, width: int) -> None:
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.search = lambda *a, **kw: []   # Discover is loaded with every page
    with new_session() as session:
        session.add_all([Artifact(alias=a, repo=f"org/{a}", format="gguf", revision="a" * 40)
                         for a in ("coder-large", "coder-draft")])
        session.commit()
    token = _agent(client, "ai-01")
    idle = LLAMA | {"models": []}
    _report(client, token, BERTH | {"workloads": WORKLOADS}, idle)

    with browser_page(client) as page:
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("http://testserver/#engines")
        door = page.locator("section.agent", has_text="berth").first
        other = page.locator("section.agent", has_text="llama-server")
        rows = door.get_by_role("list", name="Workloads of berth").get_by_role("listitem")
        expect(rows).to_have_count(2)
        expect(rows.nth(0)).to_have_text("coding-default → coder-large · draft coder-draft")
        expect(rows.nth(1)).to_contain_text(f"{WORKLOADS[1]['alias']} (no artifact has this alias)")
        expect(door.get_by_text("From its last answer")).to_have_count(0)
        expect(other).to_be_visible()
        expect(other.get_by_text("Workloads")).to_have_count(0)
        # Nothing is cut off or pushed past the edge of the page.
        assert page.locator(".page.agents").evaluate("e => e.scrollWidth <= e.clientWidth")
        _shot(page, f"engines-{width}")

        # It stops answering: what it last named stays, with its age.
        _report(client, token, BERTH | {"reachable": False, "error": "refused"}, idle)
        with new_session() as session:
            row = session.scalars(select(EngineStatus).where(EngineStatus.engine == "berth")).one()
            row.answered = utcnow() - dt.timedelta(minutes=7)
            session.commit()
        page.reload()
        expect(door.get_by_text("From its last answer, 7m ago.")).to_be_visible()
        expect(rows).to_have_count(2)
        _shot(page, f"engines-old-{width}")

        _report(client, token, BERTH | {"workloads": []}, idle)
        page.reload()
        expect(door.get_by_text("It has no workloads.")).to_be_visible()
        expect(rows).to_have_count(0)
