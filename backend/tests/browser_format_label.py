"""The model page of a model the Library records with another format label than its source
gives it now (issue 348): the variant is shown as that model, with its update, and the click
updates it. Run as for browser_download_again.py; BROWSER_SHOTS names a folder for screenshots."""

import os
from pathlib import Path

from browser_support import browser_page
from playwright.sync_api import expect
from test_downloads import REV, REV2
from test_format_label import REPO, SAFETENSORS, _check, _entries, _library
from test_format_label import env as env  # the fixture


def test_a_relabelled_variant_is_the_model_in_the_library(env) -> None:
    client, worker, hub, root = env
    old = _library(root, SAFETENSORS, "mlx")
    hub.content = {**SAFETENSORS, "model.safetensors": b"n" * 2048}
    hub.tags, hub.revision = (), REV2
    hub.card = lambda repo, revision: "Test card"
    hub.search = lambda *args, **kwargs: []
    assert _check(client, old)["state"] == "available"

    with browser_page(client) as page:
        page.goto(f"http://testserver/#model/{REPO}")
        row = page.get_by_role("radio", name="4bit")
        expect(row).to_be_checked()
        expect(row).to_contain_text("in library")
        alias = page.get_by_label("Alias", exact=True)
        expect(alias).to_have_value("m")
        assert not alias.is_editable()
        panel = page.locator(".add-panel")
        expect(panel).to_contain_text("safetensors")
        expect(panel).to_contain_text(f"This updates m from {REV[:8]} to {REV2[:8]}")
        expect(page.locator(".lib-entry")).to_contain_text("A newer revision is on the source.")
        if folder := os.environ.get("BROWSER_SHOTS"):
            page.screenshot(path=Path(folder) / "format-label.png", full_page=True)

        with page.expect_response("http://testserver/api/downloads") as submitted:
            page.get_by_role("button", name="Update", exact=True).click()
        assert submitted.value.status == 201, submitted.value.text()
        assert _entries() == [("m", "mlx", REV, True), ("m", "mlx", REV2, False)]
        worker.tick()

        # The Library's link asks for the recorded label, and finds the same variant.
        page.goto("http://testserver/#library")
        page.goto(f"http://testserver/#model/{REPO}?revision={REV2}&format=mlx&quantization=4bit")
        expect(row).to_be_checked()
        expect(row).to_contain_text("in library")
        expect(page.get_by_text("Its variant is not at this commit", exact=False)).to_have_count(0)
        expect(page.get_by_role("button", name="Already on flash")).to_be_disabled()
