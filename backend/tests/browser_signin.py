"""Who may change things, as the UI shows it (issue 375): the sign-in in the navigation, and no
question about the admin token that nobody's click led to. How to run: README, "Browser checks"."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from browser_support import browser_page
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import Page, expect
from test_import import REPO, _make

from modelharbor.config import OidcConfig
from modelharbor.oidc import SignIn

Ui = tuple[Page, TestClient, list[str]]


@pytest.fixture
def ui(tmp_path: Path) -> Iterator[Ui]:
    """The page, the client that answers it, and what the page asked in dialogs."""
    client, _, hub, _ = _make(tmp_path)
    hub.card = lambda repo, revision: "# card"
    asked: list[str] = []
    with browser_page(client) as page:
        page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
        yield page, client, asked


def _configure(client: TestClient) -> SignIn:
    # http and localhost: the cookies' names are then without `__Host-`, which needs https.
    signin = SignIn(OidcConfig(issuer="http://localhost:9/", client_id="modelharbor",
                               public_url="http://localhost", allowed_group="admins"), "secret")
    assert isinstance(client.app, FastAPI)
    client.app.state.signin = signin
    return signin


def _session(client: TestClient, signin: SignIn) -> None:
    # As the service sets it, so that its answer to Sign out finds it (the jar's name for the host).
    client.cookies.set(signin.session_cookie, signin.session_value("Alex Example"),
                       domain="testserver.local", path="/")


def _change(page: Page, budget: int) -> None:
    page.get_by_label("Memory budget for models (GB)").fill(str(budget))
    section = page.locator("section").filter(has_text="Inference host memory")
    section.get_by_role("button", name="Save", exact=True).click()


def test_sign_in_and_out_in_the_navigation(ui: Ui) -> None:
    page, client, asked = ui
    signin = _configure(client)
    page.goto("http://testserver/")
    page.evaluate("localStorage.setItem('modelharbor.adminToken', 'from before')")
    page.goto("http://testserver/#settings")
    page.reload()
    box = page.get_by_role("group", name="Sign-in")
    expect(box).to_contain_text("Signed out")
    assert page.evaluate("localStorage.getItem('modelharbor.adminToken')") is None

    # A change is refused with words, not with a question for the token.
    _change(page, 90)
    expect(page.get_by_text("Sign in to do this.").first).to_be_visible()

    with page.expect_request("**/api/auth/login*") as login:
        box.get_by_role("button", name="Sign in").click()
    assert login.value.url.endswith("/api/auth/login?next=settings")

    _session(client, signin)
    page.goto("http://testserver/#settings")
    expect(box).to_contain_text("Alex Example")
    _change(page, 91)
    expect(page.get_by_text("Saved. Fit badges use the new budget", exact=False)).to_be_visible()

    # The session ends on the server: the first refused change shows it.
    client.cookies.clear()
    _change(page, 92)
    expect(box).to_contain_text("Signed out")

    _session(client, signin)
    page.reload()
    box.get_by_role("button", name="Sign out").click()
    expect(box).to_contain_text("Signed out")
    assert asked == []


@pytest.mark.parametrize("oidc", [False, True])
def test_opening_a_model_page_asks_for_nothing(
    ui: Ui, monkeypatch: pytest.MonkeyPatch, oidc: bool,
) -> None:
    page, client, asked = ui
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", "browser-fixture")
    if oidc:
        _configure(client)
    with page.expect_response("**/api/catalog/updates/check") as check:
        page.goto(f"http://testserver/#model/{REPO}")
    assert check.value.status == 401
    expect(page.get_by_role("heading", name="Download options")).to_be_visible()
    expect(page.get_by_role("group", name="Sign-in")).to_have_count(int(oidc))
    assert asked == []
