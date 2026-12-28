"""The release check (issue 385), and what the sidebar reads from the health answer (384)."""

import datetime as dt

import httpx
import pytest

from modelharbor import buildinfo, release
from modelharbor.agent.local import Worker
from modelharbor.catalog.models import utcnow
from modelharbor.db import new_session

REPO = "https://git.example.lan/fork/ModelHarbor"
NOW = utcnow()


@pytest.mark.parametrize(("current", "tags", "found"), [
    # A candidate hears of newer candidates and of final releases.
    ("1.0.0rc3", ["v1.0.0rc2", "v1.0.0rc3"], None),
    ("1.0.0rc3", ["v1.0.0rc3", "v1.0.0rc4", "v1.0.0rc10"], "v1.0.0rc10"),
    ("1.0.0rc3", ["v1.0.0rc4", "v1.0.0"], "v1.0.0"),
    ("1.0.0rc3", ["v1.0.0", "v1.1.0rc1"], "v1.1.0rc1"),
    # A final release only of final releases.
    ("1.0.0", ["v1.0.0rc9", "v1.0.1rc1", "v1.0.0"], None),
    ("1.0.0", ["v1.0.1rc1", "v1.0.1", "v0.9.0"], "v1.0.1"),
    ("1.9.0", ["v1.10.0"], "v1.10.0"),
    ("1.0.0", ["2.0.0", "nightly", "v3", "v3.0.0-beta"], "2.0.0"),
    ("unknown", ["v9.0.0"], None),
])
def test_what_counts_as_newer(current: str, tags: list[str], found: str | None) -> None:
    assert release.newer(current, tags) == found


def _advertisement(*refs: str) -> bytes:
    """What `GET <repo>.git/info/refs?service=git-upload-pack` answers."""
    lines = ["# service=git-upload-pack\n"]
    lines += [f"{'a' * 40} {ref}\n" for ref in refs]
    return "".join(f"{len(line) + 4:04x}{line}" for line in lines).encode()


def test_the_tags_are_read_over_gits_http_protocol() -> None:
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, content=_advertisement(
            "HEAD\0multi_ack", "refs/heads/main", "refs/tags/v1.0.0rc1", "refs/tags/v1.0.0",
            "refs/tags/v1.0.0^{}", "refs/tags/other"))

    tags = release.read_tags(REPO + ".git/", httpx.MockTransport(answer))
    assert tags == ["v1.0.0", "v1.0.0rc1"]
    assert asked == [REPO + ".git/info/refs?service=git-upload-pack"]


def test_an_error_answer_is_not_a_list_of_tags() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        release.read_tags(REPO, httpx.MockTransport(lambda _: httpx.Response(404)))


class Tags:
    """Stands in for the repository."""

    def __init__(self, *tags: str):
        self.tags, self.asked, self.down = list(tags), [], False

    def __call__(self, repo: str) -> list[str]:
        self.asked.append(repo)
        if self.down:
            raise httpx.ConnectError("unreachable")
        return self.tags


def _check(fetch: Tags, after: dt.timedelta = dt.timedelta(), repo: str = REPO) -> dict | None:
    with new_session() as session:
        release.check_due(session, repo, NOW + after, fetch)
        return release.notice(session, repo, "1.0.0")


def _turn(client, on: bool) -> None:
    r = client.put("/api/settings/release-check", json={"enabled": on})
    assert r.status_code == 200 and r.json() == {"enabled": on}
    assert client.get("/api/settings").json()["release_check"] is on


def test_off_by_default_and_off_asks_nothing(client) -> None:
    assert client.get("/api/settings").json()["release_check"] is False
    repo = Tags("v2.0.0")
    assert _check(repo) is None
    assert repo.asked == []


def test_it_checks_once_a_week(client) -> None:
    _turn(client, True)
    repo = Tags("v1.1.0")
    found = {"version": "1.1.0", "url": f"{REPO}/releases/tag/v1.1.0"}
    assert _check(repo) == found
    repo.tags = ["v1.1.0", "v1.2.0"]
    assert _check(repo, dt.timedelta(days=6, hours=23)) == found
    assert _check(repo, dt.timedelta(days=7))["version"] == "1.2.0"
    assert repo.asked == [REPO, REPO]
    _turn(client, False)
    assert _check(repo, dt.timedelta(days=30)) is None
    assert len(repo.asked) == 2
    _turn(client, True)                              # turned on again: asked at once
    assert _check(repo, dt.timedelta(days=7))["version"] == "1.2.0"
    assert len(repo.asked) == 3


def test_an_unreachable_repository_shows_nothing_and_is_tried_a_week_later(client) -> None:
    _turn(client, True)
    repo = Tags("v1.1.0")
    repo.down = True
    assert _check(repo) is None
    assert _check(repo, dt.timedelta(days=1)) is None
    assert len(repo.asked) == 1
    repo.down = False
    assert _check(repo, dt.timedelta(days=7))["version"] == "1.1.0"
    repo.down = True                                 # what was found before stays
    assert _check(repo, dt.timedelta(days=14))["version"] == "1.1.0"


def test_another_repository_is_checked_at_once(client) -> None:
    _turn(client, True)
    assert _check(Tags("v1.1.0"))["version"] == "1.1.0"
    other = "https://git.example.lan/other/ModelHarbor"
    with new_session() as session:
        assert release.notice(session, other, "1.0.0") is None
    assert _check(Tags("v1.2.0"), repo=other)["version"] == "1.2.0"


def test_the_health_answer_names_the_repository_and_a_newer_release(
        client, settings, monkeypatch) -> None:
    settings.agents.repo_url = REPO + "/"
    health = client.get("/api/health").json()
    assert health["repo_url"] == REPO
    assert health["version"] == buildinfo.THIS.version
    assert health["newer_release"] is None

    monkeypatch.setattr(release, "read_tags", Tags("v999.0.0"))
    _turn(client, True)
    Worker(settings).tick()                          # a worker pass does the check
    assert client.get("/api/health").json()["newer_release"] == {
        "version": "999.0.0", "url": f"{REPO}/releases/tag/v999.0.0"}
    _turn(client, False)
    assert client.get("/api/health").json()["newer_release"] is None
