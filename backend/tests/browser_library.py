"""Library acceptance in a real browser. Run as for browser_download_again.py."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from browser_support import browser_page
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import Dialog, Page, expect
from test_downloads import REV, REV2, _artifact, _start
from test_hold import _hold, _provisioning
from test_import import REPO, Source, _headed, _make, _one, _put

from modelharbor.agent.local import Worker

Library = tuple[Page, TestClient, Worker, Source, Path]


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    client, worker, hub, root = _make(tmp_path)
    with browser_page(client) as page:
        yield page, client, worker, hub, root


def test_library_note_and_admin_confirmation(
    library: Library, monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, client, worker, _, _ = library
    assert _start(client, alias="eight").status_code == 201
    worker.tick()
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="Add a note for eight").click()
    page.get_by_role("textbox", name="Note for eight").fill("Keep for comparison")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_role("button", name="Note for eight")).to_be_visible()
    page.reload()
    page.get_by_role("button", name="Note for eight").click()
    expect(page.get_by_role("textbox", name="Note for eight")).to_have_value("Keep for comparison")
    page.get_by_role("button", name="eight", exact=True).click()
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", "browser-fixture")
    prompts = []

    def answer(dialog: Dialog) -> None:
        prompts.append(dialog.message)
        dialog.accept("browser-fixture")

    page.on("dialog", answer)
    page.get_by_role("button", name="Remove model…").click()
    page.get_by_label("Type eight to confirm").fill("eight")
    page.get_by_role("button", name="Remove model", exact=True).click()
    expect(page.get_by_text("removing", exact=True).first).to_be_visible()
    assert len(prompts) == 1 and "admin token" in prompts[0]
    worker.tick()
    assert _artifact(client, "eight")["removed"]


def test_found_header_hint(library: Library) -> None:
    page, client, worker, hub, root = library
    hub.results = [REPO]
    data = _headed(hub, general_name="M Chat 8B", general_quantized_by="org")
    _put(root, "flash", "", {"m-Q8.gguf": data})
    _one(client, worker)
    page.goto("http://testserver/#library")
    hint = page.get_by_title("What the file's GGUF header", exact=False)
    expect(hint).to_contain_text("M Chat 8B")
    expect(hint).to_contain_text("by org")


def test_registry_import_explains_held_alias(library: Library) -> None:
    page, client, _, _, root = library
    repo = root / "provisioning"
    _provisioning(repo, REV)
    assert isinstance(client.app, FastAPI)
    client.app.state.settings.registry.repo = str(repo)
    assert client.post("/api/catalog/import/registry").status_code == 200
    assert _hold(client, "big").status_code == 200
    _provisioning(repo, REV2)
    page.goto("http://testserver/#library")
    page.get_by_role("button", name="Import registry").click()
    expect(page.get_by_text(f"big: held at {REV[:8]}", exact=False)).to_be_visible()
    assert _artifact(client, "big")["revision"] == REV
    assert _artifact(client, "small")["revision"] == REV2
