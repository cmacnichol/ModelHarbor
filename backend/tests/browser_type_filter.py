"""Optional Playwright checks for Discover's model type filter. Build the UI first."""

from browser_support import browser_page
from playwright.sync_api import expect
from test_downloads import _make, _tiers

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
            "Any type", "Text", "Embedding", "Reranker", "Image", "Video", "Audio"]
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
