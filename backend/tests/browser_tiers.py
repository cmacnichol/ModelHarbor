"""Optional Playwright checks for the Tiers page's refresh (issue 305). Build the UI first."""

from browser_support import browser_page
from playwright.sync_api import expect
from test_downloads import _make, _tiers

LOST = "linux-01 does not reach fast: the share is not mounted there"


def test_an_open_tiers_page_follows_what_agents_report(tmp_path):
    client, _, source, _ = _make(tmp_path, _tiers(tmp_path))
    source.search = lambda *a, **kw: []   # Discover is loaded with every page
    tiers = client.get("/api/tiers").json()
    agents = client.get("/api/agents").json()
    state = {"lost": False, "down": False, "asked": 0, "hold": False, "held": None}

    def answer(route):
        if route.request.method != "GET":
            return route.fallback()
        state["asked"] += 1
        if state["hold"]:
            state["held"] = route
            return None
        if state["down"]:
            return route.fulfill(status=503, json={"detail": "the service is starting"})
        shown = [dict(t, agent_warning=LOST if state["lost"] and i == 0 else None)
                 for i, t in enumerate(tiers)]
        return route.fulfill(json=shown)

    with browser_page(client) as page:
        page.clock.install()
        page.route("**/api/tiers", answer)
        page.route("**/api/agents", lambda r: r.fulfill(json=agents | {"ping_interval_s": 15}))
        page.goto("http://testserver/#tiers")
        edit = page.get_by_role("button", name="Edit", exact=True)
        expect(edit).to_have_count(len(tiers))
        warning = page.get_by_text(LOST)
        expect(warning).to_have_count(0)

        state["lost"] = True   # the share goes, and comes back, while the page is left open
        page.clock.run_for(16_000)
        expect(warning).to_be_visible()
        state["lost"] = False
        page.clock.run_for(16_000)
        expect(warning).to_have_count(0)

        # A form that is open is left alone: what was typed stays and nothing is read.
        edit.first.click()
        name = page.locator(".tier.editing input").first
        name.fill("typed")
        state["lost"], before = True, state["asked"]
        page.clock.run_for(60_000)
        expect(name).to_have_value("typed")
        assert state["asked"] == before
        page.get_by_role("button", name="Cancel").click()   # read at once, not 15 s later
        expect(warning).to_be_visible()

        # An answer that was still on its way when the form opened is not used either: the
        # form would be compared with a tier the user never saw.
        state["lost"] = False
        page.clock.run_for(16_000)
        expect(warning).to_have_count(0)
        state["hold"] = True
        with page.expect_request("**/api/tiers"):
            page.clock.run_for(16_000)
        page.wait_for_timeout(200)
        assert state["held"] is not None
        edit.nth(1).click()   # the first tier's card, which would show the warning, stays
        state["hold"], state["lost"] = False, True
        answer(state["held"])
        page.wait_for_timeout(300)
        expect(warning).to_have_count(0)
        page.get_by_role("button", name="Cancel").click()
        expect(warning).to_be_visible()

        # A service that does not answer is said, with the last tiers still shown.
        state["down"] = True
        page.clock.run_for(16_000)
        expect(page.locator(".error")).to_contain_text("the service is starting")
        expect(edit).to_have_count(len(tiers))
        state["down"] = False
        page.clock.run_for(16_000)
        expect(page.locator(".error")).to_have_count(0)
