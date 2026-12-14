"""The Agents page's install links (issue 143): the version, the ref the links point at, the
`uv tool install` source and the per-OS pages."""

from __future__ import annotations

from modelharbor import __version__

REPO = "https://github.com/cmacnichol/ModelHarbor"


def test_with_no_release_tag_the_links_point_at_the_default_branch(client):
    r = client.get("/api/agents/install")
    assert r.status_code == 200
    body = r.json()
    assert body["version"] == __version__
    assert (body["ref"], body["ref_is_tag"]) == ("main", False)
    assert body["uv_source"] == f"git+{REPO}@main#subdirectory=backend"
    assert body["common"] == f"{REPO}/blob/main/deploy/agent/README.md"
    assert body["example"] == f"{REPO}/blob/main/deploy/agent/agent.example.yml"


def test_every_os_has_its_readme_and_service_file(client):
    systems = {s["id"]: s for s in client.get("/api/agents/install").json()["systems"]}
    assert set(systems) == {"macos", "windows", "linux"}
    assert systems["windows"]["readme"].endswith("/deploy/agent/windows/README.md")
    assert systems["windows"]["files"][0]["url"].endswith("/windows/install-agent.ps1")
    assert systems["linux"]["files"][0]["url"].endswith("/linux/modelharbor-agent.service")
    assert systems["macos"]["files"][0]["url"].endswith(".plist")


def test_a_configured_release_tag_is_the_ref(client, settings):
    settings.agents.release_tag = "v0.1.0"
    body = client.get("/api/agents/install").json()
    assert (body["ref"], body["ref_is_tag"]) == ("v0.1.0", True)
    assert body["uv_source"].endswith("@v0.1.0#subdirectory=backend")
    assert "/blob/v0.1.0/deploy/agent/" in body["common"]


def test_the_service_address_says_whether_an_agent_accepts_it(client):
    body = client.get("/api/agents/install").json()
    assert body["service"].startswith("http://testserver")
    assert body["https"] is False   # an agent refuses plain http unless allow_http is set
