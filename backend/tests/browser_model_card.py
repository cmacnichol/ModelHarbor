"""The Library's Model card link in a real browser (#283). How to run: README, "Browser checks"."""

import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from browser_support import browser_page
from fastapi.testclient import TestClient
from playwright.sync_api import Locator, Page, Route, expect
from test_downloads import REV, REV2, _artifact, _start
from test_import import REPO, _make
from test_remove import _remove

from modelharbor.catalog.models import Artifact
from modelharbor.db import new_session

Library = tuple[Page, TestClient, list[Route], list[str]]
CARD = "# About this model\n\n" + "A paragraph of the card.\n\n" * 120


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    """Q8 superseded at REV and current at REV2, Q4 removed at REV, one entry with no commit and
    one local artifact. The card's answers are held in `cards` until a test sends them."""
    client, worker, hub, _ = _make(tmp_path)
    assert _start(client, variant="Q4", alias="gone").status_code == 201
    assert _start(client, variant="Q8", alias="eight").status_code == 201
    worker.tick()
    assert _remove(client, "gone").status_code == 200
    worker.tick()
    assert _artifact(client, "gone")["removed"] == "removed"
    hub.revision = REV2
    assert _start(client, variant="Q8", alias="eight").status_code == 201
    worker.tick()
    with new_session() as session:
        session.add(Artifact(alias="unlocked", repo="org/n-GGUF", format="gguf", quantization="Q8"))
        session.add(Artifact(alias="loose", repo="local/loose", format="gguf", quantization="Q8"))
        session.commit()
    hub.known.add("org/n-GGUF")
    hub.search = lambda query, fmt, sort, limit, max_gb: []
    hub.card = lambda repo, revision: CARD

    cards: list[Route] = []
    posts: list[str] = []

    def serve(route: Route) -> None:
        url = urlsplit(route.request.url)
        if route.request.method != "GET":
            posts.append(url.path)
        if "/card/" in url.path:
            cards.append(route)
        else:
            route.fallback()

    with browser_page(client) as page:
        page.set_viewport_size({"width": 1400, "height": 700})
        page.route("http://testserver/api/**", serve)
        yield page, client, cards, posts


def _inspector(page: Page) -> Locator:
    return page.get_by_role("complementary", name="Inspector")


def _open_card(page: Page, label: str) -> None:
    page.get_by_role("button", name=label, exact=True).click()
    expect(_inspector(page).get_by_role("heading", name=label, exact=True)).to_be_visible()
    _inspector(page).get_by_role("link", name="Model card", exact=True).click()


def _send(page: Page, cards: list[Route]) -> dict[str, list[str]]:
    """Answer the held card request; returns what it asked for."""
    expect(page.get_by_text("Loading card…")).to_be_attached()
    query = parse_qs(urlsplit(cards[-1].request.url).query)
    for route in cards:
        route.fallback()
    cards.clear()
    expect(page.get_by_role("heading", name="About this model")).to_be_attached()
    return query


def _top(page: Page) -> float:
    """The heading's distance below the top of the pane that scrolls it: a full drive's warning
    above the page (#337) moves the pane, and these tiers measure this machine's real drive."""
    box = page.get_by_role("heading", name="Model card", exact=True).bounding_box()
    pane = page.locator(".detail-pane").bounding_box()
    assert box and pane
    return box["y"] - pane["y"]


@pytest.mark.parametrize(("label", "quantization", "commit"), [
    ("eight", "Q8", REV2), (f"eight@{REV[:8]}", "Q8", REV), ("gone", "Q4", REV),
    ("unlocked", "Q8", None)])
def test_model_card_opens_at_the_models_commit_and_variant(
    library: Library, label: str, quantization: str, commit: str | None, tmp_path: Path,
) -> None:
    page, _, cards, posts = library
    page.goto("http://testserver/#library?showSuperseded=1&showRemoved=1")
    _open_card(page, label)
    expect(page.get_by_role("radio", name=quantization)).to_be_checked()
    expect(page.get_by_label("Alias", exact=True)).to_be_visible()
    assert page.locator(".detail-pane").evaluate("e => e.scrollTop") == 0   # not before it loads
    assert _send(page, cards) == ({"revision": [commit]} if commit else {})
    page.wait_for_function("document.querySelector('.detail-pane').scrollTop > 0")
    assert 0 <= _top(page) < 40
    page.screenshot(path=tmp_path / "card.png")
    note = page.get_by_text("Showing commit", exact=False)
    if commit:
        expect(note).to_contain_text(commit[:10])
    else:
        expect(note).to_have_count(0)
    expect(page.locator(".model-head")).to_contain_text(f"@{(commit or REV2)[:10]}")
    # Opening the page only refreshes the update check.
    assert set(posts) <= {"/api/catalog/updates/check"}, posts


def test_the_card_stays_in_view_while_the_rest_loads_until_the_user_scrolls(
    library: Library,
) -> None:
    page, client, cards, _ = library
    held: list[Route] = []
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="eight", exact=True).click()
    page.route(re.compile(r"/api/catalog/(by-repo|artifacts)"), held.append)
    # A browser without scroll anchoring (Safari) moves the text when something above it grows.
    page.add_style_tag(content="* { overflow-anchor: none !important; }")
    _inspector(page).get_by_role("link", name="Model card", exact=True).click()
    _send(page, cards)
    page.wait_for_function("document.querySelector('.detail-pane').scrollTop > 0")
    before = page.locator(".detail-pane").evaluate("e => e.scrollTop")
    assert held and page.get_by_label("Alias", exact=True).count() == 0
    page.unroute(re.compile(r"/api/catalog/(by-repo|artifacts)"))
    for route in held:
        route.fallback()
    expect(page.get_by_label("Alias", exact=True)).to_be_attached()   # the download form, above
    page.wait_for_function(f"document.querySelector('.detail-pane').scrollTop > {before}")
    assert 0 <= _top(page) < 40

    page.mouse.move(500, 400)
    page.mouse.wheel(0, -5000)
    page.wait_for_function("document.querySelector('.detail-pane').scrollTop === 0")
    page.locator(".model-head").evaluate("e => { e.style.paddingBottom = '50px' }")
    page.wait_for_timeout(200)
    assert page.locator(".detail-pane").evaluate("e => e.scrollTop") == 0


def test_a_local_artifact_has_no_model_card_link(library: Library) -> None:
    page, _, _, _ = library
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="loose", exact=True).click()
    expect(_inspector(page).get_by_role("heading", name="loose", exact=True)).to_be_visible()
    expect(_inspector(page).get_by_role("link", name="Model card")).to_have_count(0)


def test_back_returns_to_the_library_as_it_was(library: Library, tmp_path: Path) -> None:
    page, _, cards, _ = library
    page.goto("http://testserver/#library")
    search = page.get_by_role("searchbox", name="Filter models", exact=False)
    search.fill("m-GGUF")
    page.get_by_role("checkbox", name="Show removed").check()
    page.get_by_role("combobox", name="Sort models").select_option("size")
    rows = page.locator("table.library-models tbody tr")
    expect(rows).to_have_count(2)
    address = page.evaluate("location.hash")
    order = rows.all_inner_texts()
    _open_card(page, "gone")
    _send(page, cards)
    page.go_back()
    expect(search).to_have_value("m-GGUF")
    expect(page.get_by_role("checkbox", name="Show removed")).to_be_checked()
    expect(rows).to_have_count(2)
    assert page.evaluate("location.hash") == address == (
        "#library?q=m-GGUF&showRemoved=1&sort=size&desc=1")
    assert rows.all_inner_texts() == order
    page.screenshot(path=tmp_path / "library.png")


@pytest.mark.parametrize("extra", ["", "&show=files"])
def test_other_links_open_the_page_at_the_top(library: Library, extra: str) -> None:
    page, _, cards, _ = library
    page.goto(f"http://testserver/#model/{REPO}?revision={REV}&format=gguf&quantization=Q8{extra}")
    expect(page.get_by_role("radio", name="Q8")).to_be_checked()
    _send(page, cards)
    page.wait_for_timeout(200)
    assert page.locator(".detail-pane").evaluate("e => e.scrollTop") == 0
