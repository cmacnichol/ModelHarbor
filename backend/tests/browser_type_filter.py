"""Optional Playwright checks for the model type filters of Discover and the Library (issue 286).
Build the UI first. BROWSER_SHOTS names a folder for screenshots."""

import os
from pathlib import Path

import pytest
from browser_support import browser_page
from playwright.sync_api import expect
from test_downloads import _make, _tiers

from modelharbor.catalog.models import Artifact
from modelharbor.db import new_session
from modelharbor.sources.base import ModelSummary

NOTE = "Models that name no task on Hugging Face are not shown while a type is chosen."


def test_type_filter(tmp_path):
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    asked = []

    def search(q, fmts, sort, limit, max_gb=None, kind="any"):
        asked.append((q, max_gb, kind))
        return [ModelSummary(repo=f"org/{kind}-model", family=f"org/{kind}-model",
                             members=[f"org/{kind}-model"],
                             model_type="text" if kind == "any" else kind)]

    source.search = search
    with browser_page(client) as page:
        page.route("**/api/assistant/search", lambda r: r.fulfill(json={
            "query": "coder", "formats": ["mlx"], "sort": "best", "max_gb": None}))
        page.goto("http://testserver/#discover")
        kind = page.get_by_label("Model type")
        expect(kind).to_have_value("any")
        assert kind.locator("option").all_text_contents() == [
            "Any type", "Text", "Embedding", "Reranker", "Image", "Video", "Speech",
            "Transcription", "Audio"]
        expect(page.get_by_text("any-model")).to_be_visible()
        expect(page.get_by_text(NOTE)).to_have_count(0)

        page.get_by_placeholder("any", exact=True).fill("40")
        kind.select_option("reranker")
        expect(page.get_by_text("reranker-model")).to_be_visible()
        expect(page.get_by_text(NOTE)).to_be_visible()
        assert asked[-1] == ("", 40, "reranker")

        # Typing on within the wait sends one search, not one per pause.
        before = len(asked)
        box = page.get_by_placeholder("Search Hugging Face models")
        for text in ("q", "qw", "qwen"):
            box.fill(text)
            page.wait_for_timeout(450)
        page.wait_for_timeout(1500)
        assert asked[before:] == [("qwen", 40, "reranker")]
        box.fill("")

        # A plain-language search names no type: confirming it goes back to Any.
        page.get_by_placeholder("Or describe it", exact=False).fill("a coding model")
        page.get_by_role("button", name="Ask").click()
        expect(kind).to_have_value("reranker")  # nothing changes until it is confirmed
        page.get_by_role("button", name="Search with these").click()
        expect(kind).to_have_value("any")
        expect(page.get_by_text("any-model")).to_be_visible()
        expect(page.get_by_text(NOTE)).to_have_count(0)
        assert asked[-1] == ("coder", None, "any")


@pytest.mark.parametrize("width", [1440, 375])
def test_the_library_filters_by_model_type(tmp_path, width):
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.search = lambda *a, **kw: []
    with new_session() as session:
        session.add_all([
            Artifact(alias=alias, repo=f"org/{alias}", format=fmt, revision="a" * 40,
                     model_type=kind, held=held)
            for alias, fmt, kind, held in (
                ("chat", "gguf", "text", True), ("embed", "mlx", "embedding", True),
                ("embed-two", "gguf", "embedding", False), ("mystery", "mlx", None, False))])
        session.commit()
    with browser_page(client) as page:
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("http://testserver/#library")
        names = page.locator("table.library-models .alias-toggle")
        expect(names).to_have_count(4)
        page.locator(".library-filters summary").click()
        group = page.get_by_role("group", name="Model type")
        expect(group.locator("label")).to_have_text(["Text", "Embedding", "Unknown"])
        chips = page.get_by_label("Active filters").get_by_role("button", name="Remove filter")
        held = page.locator(".view-tabs button", has_text="Held")
        summary = page.locator(".library-filters summary")

        group.get_by_label("Embedding").check()
        expect(names).to_have_text(["embed", "embed-two"])
        expect(held).to_have_text("Held 1")
        group.get_by_label("Unknown").check()
        expect(names).to_have_text(["embed", "embed-two", "mystery"])
        expect(summary).to_have_text("Filters (2)")
        page.get_by_role("group", name="Format").get_by_label("mlx").check()
        expect(names).to_have_text(["embed", "mystery"])
        assert page.evaluate("location.hash") == "#library?format=mlx&type=embedding&type=unknown"
        if folder := os.environ.get("BROWSER_SHOTS"):
            page.screenshot(path=str(Path(folder) / f"library-types-{width}.png"))

        page.reload()
        expect(names).to_have_text(["embed", "mystery"])
        expect(chips).to_have_count(3)
        page.get_by_role("button", name="Remove filter type Unknown").click()
        expect(names).to_have_text(["embed"])
        page.get_by_role("button", name="Clear all").click()
        expect(names).to_have_count(4)
        expect(chips).to_have_count(0)
        assert page.evaluate("location.hash") == "#library"

        # A type this page does not know leaves the rest of the address as it is.
        page.goto("http://testserver/#library?type=hologram&format=gguf")
        page.reload()
        expect(names).to_have_text(["chat", "embed-two"])
        expect(chips).to_have_count(1)
