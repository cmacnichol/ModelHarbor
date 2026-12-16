"""Optional browser regression for Download again (#195, #104).

Build frontend/dist first (npm ci && npm run build in frontend). From backend:
    uv run --with playwright playwright install chromium
    uv run --with playwright pytest -q tests/browser_download_again.py

Set BROWSER_CHANNEL=msedge to use an installed Edge instead of installing Chromium.
All browser requests go to TestClient. Only the test worker writes fake model bytes.
"""

import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Route, expect, sync_playwright
from test_downloads import REV, REV2, _artifact, _copies, _start
from test_import import REPO, _make
from test_remove import _remove

from modelharbor.sources.base import ModelDetail


def test_download_again_restores_original_variant_commit_and_alias(tmp_path: Path) -> None:
    client, worker, source, _ = _make(tmp_path)
    alias = "my-eight"
    response = _start(client, variant="Q8", alias=alias)
    assert response.status_code == 201, response.text
    original = response.json()["artifact"]
    worker.tick()
    assert _remove(client, alias).status_code == 200
    worker.tick()
    assert _artifact(client, alias)["removed"] == "removed"

    # Ordinary navigation recommends Q4 on a newer commit. The Library link must
    # select Q8 at the removed commit and leave final approval to the user.
    source.revision = REV2
    detail = source.detail

    def with_best_fit(repo: str, revision: str | None, memory_budget_gb: float) -> ModelDetail:
        model = detail(repo, revision, memory_budget_gb)
        model.best_fit = f"{repo}#Q4"
        return model

    source.detail = with_best_fit
    source.search = lambda query, fmt, sort, limit, max_gb: []
    source.card = lambda repo, revision: "Test card"
    downloads = []
    pending_options: list[Route] = []
    delay_options = True

    def serve(route: Route) -> None:
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "testserver":
            route.abort()
            return
        # Delay Q8's suggested alias until the Library has identified the removed entry.
        if delay_options and url.path == "/api/downloads/options" and "Q8" in url.query:
            pending_options.append(route)
            return
        if request.method == "POST" and url.path == "/api/downloads":
            downloads.append(request.post_data_json)
        result = client.request(request.method, request.url, content=request.post_data_buffer,
                                headers={"content-type": "application/json"})
        route.fulfill(status=result.status_code, body=result.content,
                      content_type=result.headers.get("content-type"))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("BROWSER_CHANNEL"))
        page = browser.new_page()
        page.route("**/*", serve)
        page.goto(f"http://testserver/#model/{REPO}")
        expect(page.get_by_role("radio", name="Q4")).to_be_checked()
        page.goto("http://testserver/#library")
        page.get_by_role("checkbox", name="Show removed").check()
        page.get_by_role("link", name="Download again").click()
        expect(page.get_by_role("radio", name="Q8")).to_be_checked()
        expect(page.get_by_role("radio", name="Q8")).to_contain_text("removed")
        delay_options = False
        for route in pending_options:
            route.fulfill(json=client.get(route.request.url).json())
        expect(page.get_by_label("Alias", exact=True)).to_have_value(alias)
        expect(page.get_by_text("Showing commit", exact=False)).to_contain_text(REV[:10])
        assert not downloads
        with page.expect_response("http://testserver/api/downloads") as submitted:
            page.get_by_role("button", name="Download", exact=True).click()
        assert submitted.value.status == 201, submitted.value.text()
        browser.close()

    [request] = downloads
    assert (request["variant"], request["revision"], request["alias"]) == ("Q8", REV, alias)
    worker.tick()
    restored = _artifact(client, alias)
    assert restored["id"] == original["id"]
    assert (restored["revision"], restored["removed"]) == (REV, None)
    assert _copies(client, alias) == {"flash": "verified", "archive": "verified"}
