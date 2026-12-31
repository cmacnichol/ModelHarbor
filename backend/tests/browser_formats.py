"""Optional Playwright checks for Discover format sections. Build the UI first."""

import re

from browser_support import browser_page
from playwright.sync_api import expect
from test_downloads import REV, REV2, _make, _tiers

from modelharbor.sources.base import ModelDetail, ModelSummary, VariantInfo

REPO = "org/M"


def test_format_sections(tmp_path):
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.card = lambda repo, revision: "Card"
    source.search = lambda *args, **kwargs: []

    def detail(repo, revision, memory_budget_gb):
        rows = [
            VariantInfo(repo=REPO + "-GGUF", revision=REV2, key=f"g{i}", format="gguf",
                        quantization=f"Q{i}", fit="fits", files=[], dependencies=[],
                        include=[], total_bytes=i * 1000)
            for i in reversed(range(10))
        ]
        rows.append(VariantInfo(repo=REPO, revision=REV, key="mlx", format="mlx",
                                quantization="Q4", fit="fits", files=[], dependencies=[],
                                include=[], total_bytes=500))
        if repo.endswith("empty"):
            rows = []
        if repo.endswith("single"):
            rows = rows[-1:]
        return ModelDetail(summary=ModelSummary(repo=repo, family=REPO), revision=REV,
                           license="mit", variants=rows, repos=[REPO, REPO + "-GGUF"],
                           best_fit=f"{REPO}-GGUF#g8" if len(rows) > 1 else None)

    source.detail = detail
    with browser_page(client) as page:
        page.route("**/api/assistant/recommend", lambda r: r.fulfill(
            json={"variant": f"{REPO}#mlx", "valid": True, "reason": "Fits"}))
        url = f"http://testserver/#model/{REPO}"
        downloads = []

        def capture_download(route):
            downloads.append(route.request.post_data_json)
            route.fulfill(status=409, json={"detail": "Test captured request"})

        page.route("**/api/downloads", capture_download)
        page.goto(url)
        mlx = page.get_by_role("button", name=re.compile(r"MLX \(1\)"))
        gguf = page.get_by_role("button", name=re.compile(r"GGUF \(10\)"))
        expect(mlx).to_have_attribute("aria-expanded", "false")
        expect(gguf).to_have_attribute("aria-expanded", "true")
        expect(page.get_by_role("radio", name="Q8")).to_be_checked()
        page.get_by_text("Show all 10 options").click()
        expect(page.get_by_role("radio").first).to_contain_text("Q0")
        mlx.press("Enter")
        expect(page.get_by_role("radio", name="Q4")).to_have_count(2)
        page.get_by_role("radio", name="Q4").first.click()
        expect(page.locator(".add-panel")).to_contain_text(REPO + "-GGUF")
        page.get_by_role("radio", name="Q4").last.click()
        expect(page.locator(".add-panel")).to_contain_text("mlx")
        expect(page.get_by_role("radio", checked=True)).to_have_count(1)
        mlx.press("Space")
        expect(mlx).to_contain_text("Selected")
        gguf.click()
        expect(gguf).to_contain_text("best fit")
        page.get_by_role("button", name="Ask the assistant").click()
        expect(mlx).to_have_attribute("aria-expanded", "true")
        expect(page.get_by_role("radio", name="Q4")).to_be_checked()
        gguf.click()
        expect(page.get_by_role("radio")).to_have_count(11)
        assert not downloads
        with page.expect_response("http://testserver/api/downloads"):
            page.get_by_role("button", name="Download", exact=True).click()
        [request] = downloads
        assert (request["repo"], request["variant"], request["revision"]) == (REPO, "mlx", REV)
        page.goto(url + f"?revision={REV}&format=mlx&quantization=Q4")
        expect(page.get_by_text("Showing commit", exact=False)).to_contain_text(REV[:10])
        expect(page.get_by_role("radio", name="Q4")).to_be_checked()
        expect(gguf).to_have_attribute("aria-expanded", "true")
        page.goto(url + "single")
        expect(page.get_by_role("radio")).to_have_count(1)
        expect(mlx).to_have_count(0)
        page.goto(url + "empty")
        expect(page.get_by_text("This repository has no downloadable weights.")).to_be_visible()
        expect(page.get_by_role("radio")).to_have_count(0)


def test_a_video_model_shows_sizes_and_no_fit(tmp_path):
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.card = lambda repo, revision: "Card"
    source.search = lambda *args, **kwargs: []

    def detail(repo, revision, memory_budget_gb):
        rows = [VariantInfo(repo=REPO, revision=REV, key=q, format="mlx", quantization=q,
                            fit="fits", files=[], dependencies=[], include=[],
                            total_bytes=size * 10**9) for q, size in (("4bit", 32), ("8bit", 64))]
        kind = "video" if repo == REPO else "image"
        return ModelDetail(summary=ModelSummary(repo=repo, family=REPO, model_type=kind),
                           revision=REV, license="mit", variants=rows, repos=[REPO],
                           best_fit=f"{REPO}#8bit")

    source.detail = detail
    with browser_page(client) as page:
        page.goto(f"http://testserver/#model/{REPO}")
        row = page.get_by_role("radio", name="8bit")
        expect(row).to_contain_text("64")
        expect(page.locator(".model-page .fit")).to_have_count(0)
        expect(page.get_by_text("best fit")).to_have_count(0)
        expect(page.get_by_text("depends on the length and the picture size")).to_be_visible()
        expect(page.get_by_role("radio", checked=True)).to_have_count(0)
        row.click()
        expect(page.get_by_role("button", name="Download", exact=True)).to_be_enabled()
        page.goto("http://testserver/#model/org/image")
        expect(page.locator(".model-page .fit")).to_have_count(2)
        expect(page.get_by_text("Fit compares size")).to_be_visible()


def test_several_separate_model_files_are_said_before_the_download(tmp_path):
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.card = lambda repo, revision: "Card"
    source.search = lambda *args, **kwargs: []

    def detail(repo, revision, memory_budget_gb):
        rows = [VariantInfo(repo=REPO, revision=REV, key=q, format="gguf", quantization=q,
                            fit="fits", files=[], dependencies=[], include=[],
                            total_bytes=size * 10**9, separate_files=count)
                for q, size, count in (("Q8_0", 4, 0), ("F16", 138, 65))]
        return ModelDetail(summary=ModelSummary(repo=repo, family=REPO), revision=REV,
                           license="mit", variants=rows, repos=[REPO], best_fit=f"{REPO}#Q8_0")

    source.detail = detail
    with browser_page(client) as page:
        page.goto(f"http://testserver/#model/{REPO}")
        panel = page.locator(".add-panel")
        expect(panel).to_contain_text("Q8_0")
        expect(panel).not_to_contain_text("separate model files")
        page.get_by_role("radio", name="F16").click()
        expect(panel).to_contain_text("65 separate model files")
        expect(panel).to_contain_text("138.0 GB in total")
        expect(page.get_by_role("button", name="Download", exact=True)).to_be_enabled()
