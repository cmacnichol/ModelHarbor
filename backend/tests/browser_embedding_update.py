"""The Library's update text for an embedding model, in a real browser (issue 236). Run as for
browser_download_again.py."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from browser_support import browser_page
from playwright.sync_api import Page, expect
from test_apply_updates import REV2, _check, _current, _install, _jobs, _make, _rule, _set
from test_artifact_type import _put_type

WARNING = "Indexes built with the older revision may have to be rebuilt"
ITSELF = "applies it automatically"


@pytest.fixture
def library(tmp_path: Path) -> Iterator[tuple]:
    client, _, hub, _ = _make(tmp_path)
    _install(hub, ("flash",))
    hub.commit(REV2)
    _check(client)
    with browser_page(client) as page:
        yield page, client, hub


def _open(page: Page):
    page.goto("http://testserver/#library")
    page.reload()
    page.get_by_role("button", name="m", exact=True).click()
    return page.get_by_role("complementary", name="Inspector")


@pytest.mark.parametrize(("kind", "why"), [("embedding", "this is an embedding model"),
                                           (None, "not settled what type of model")])
def test_an_update_that_asks_first_offers_update(library, kind, why) -> None:
    page, client, hub = library
    _put_type(kind)
    _set(client, update="auto")
    if kind:
        _rule(hub)   # the proposal waits
    panel = _open(page)
    expect(panel.get_by_text(why)).to_be_visible()
    expect(panel.get_by_text(ITSELF)).to_have_count(0)
    expect(panel.get_by_text(WARNING)).to_have_count(1 if kind else 0)
    panel.get_by_role("button", name="Update", exact=True).click()
    expect(page.get_by_text("Updating m to")).to_be_visible()
    assert _current(client)["revision"] == REV2
    assert _jobs(client)[-1] == ("download", "m", "flash", "update", "queued")


def test_other_updates_say_what_they_did_before(library) -> None:
    page, client, _ = library
    _put_type("text")
    _set(client, update="auto")
    panel = _open(page)
    expect(panel.get_by_text(ITSELF)).to_be_visible()
    expect(panel.get_by_role("button", name="Update", exact=True)).to_have_count(0)
    _set(client, update="propose")
    panel = _open(page)
    expect(panel.get_by_role("button", name="Update", exact=True)).to_be_visible()
    expect(panel.get_by_text(WARNING)).to_have_count(0)


def test_with_the_rule_on_propose_only_the_warning_is_added(library) -> None:
    page, client, _ = library
    _put_type("embedding")
    _set(client, update="propose")
    panel = _open(page)
    expect(panel.get_by_text(WARNING)).to_be_visible()
    expect(panel.get_by_text("by itself")).to_have_count(0)
    page.goto("http://testserver/#settings")
    expect(page.get_by_text("an embedding model's update still waits for your")).to_be_visible()
