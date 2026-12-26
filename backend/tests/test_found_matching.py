"""Matching new found models in the worker pass is bounded (issue 155): a cap per pass, a
stop at the source's first rate limit without waiting it out, and a found model the user
ignored since the pass began is not searched for. A fake source; no network."""

from __future__ import annotations

import httpx2
import pytest
from databases import database_url
from fastapi.testclient import TestClient
from source_stand_in import PROXIES
from sqlalchemy import select
from test_hubnet import V4, Net

from modelharbor.agent import hubnet, local, scan
from modelharbor.agent.hubnet import FamilyFallback
from modelharbor.agent.local import Worker
from modelharbor.app import create_app
from modelharbor.catalog import found
from modelharbor.catalog.models import FoundModel, FoundState, Tier
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.sources.base import (
    ModelSummary,
    SourceNotFound,
    SourceRateLimited,
    no_waiting,
    waits_on_rate_limit,
)


class Source:
    """Searches find nothing. `limited_from`: the search (counted from 0) at which the
    source starts answering 429. `during`: called with each query, before it answers."""

    name = "fake"

    def __init__(self, limited_from: int | None = None, retry_after: float | None = 252.0):
        self.queries: list[str] = []
        self.waits: list[bool] = []
        self.limited_from, self.retry_after = limited_from, retry_after
        self.during = lambda query: None

    def search(self, query, fmts, sort, limit, max_gb=None):
        self.waits.append(waits_on_rate_limit())
        if self.limited_from is not None and len(self.queries) >= self.limited_from:
            self.queries.append(query)
            raise SourceRateLimited("the source answered 429", self.retry_after)
        self.queries.append(query)
        self.during(query)
        return [ModelSummary(repo="org/unrelated")]

    def detail(self, repo, revision, memory_budget_gb):
        raise SourceNotFound(f"{repo} not found", repo)

    def repo_detail(self, repo, revision, memory_budget_gb):
        return self.detail(repo, revision, memory_budget_gb)

    def revisions(self, repo, limit=None):
        raise SourceNotFound(f"{repo} not found", repo)


@pytest.fixture
def client(tmp_path):
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="flash", level=1, role="serving", host="nas",
                                   root="/volume1/models", budget_gb=1)])
    s.llm.enabled = False
    return TestClient(create_app(s))


@pytest.fixture
def settings(client):
    return client.app.state.settings


def _add(n: int) -> list[int]:
    """`n` new found models, each a loose GGUF file of its own name."""
    with new_session() as session:
        tier = session.scalars(select(Tier)).one()
        rows = [FoundModel(tier=tier, path=f"loose/m{i}", key="Q4_K_M", layout="flat",
                           format="gguf", quantization="Q4_K_M",
                           files=[{"path": f"model{i}-Q4_K_M.gguf", "size": 1000 + i}])
                for i in range(n)]
        session.add_all(rows)
        session.commit()
        return [r.id for r in rows]


def _matched() -> dict[int, bool]:
    with new_session() as session:
        return {r.id: r.candidates is not None for r in session.scalars(select(FoundModel))}


def test_a_pass_matches_at_most_the_cap_and_the_rest_wait_oldest_first(settings):
    ids = _add(5)
    src = Source()
    with new_session() as session:
        assert found.match_new(session, src, limit=2) == 2
    assert _matched() == {i: i in ids[:2] for i in ids}
    assert len(src.queries) == 2
    with new_session() as session:
        assert found.match_new(session, src, limit=2) == 2
        assert found.match_new(session, src, limit=2) == 1
        assert found.match_new(session, src, limit=2) == 0
    assert all(_matched().values()) and len(src.queries) == 5


def test_the_cap_is_a_setting_with_a_default():
    assert Settings().jobs.match_per_pass == 5
    with pytest.raises(ValueError):
        Settings(jobs={"match_per_pass": 0})


def test_matching_never_waits_out_a_rate_limit(settings):
    _add(1)
    src = Source()
    with new_session() as session:
        found.match_new(session, src, limit=5)
    assert src.waits == [False]
    assert waits_on_rate_limit()   # only inside matching


def test_the_first_rate_limit_stops_matching_and_keeps_what_was_matched(settings):
    ids = _add(4)
    src = Source(limited_from=1)
    with new_session() as session, pytest.raises(SourceRateLimited):
        found.match_new(session, src, limit=10)
    # One match made, then one search refused, then nothing more asked of the source.
    assert len(src.queries) == 2
    # The refused one keeps no "no match" for a 429: it is matched again later.
    assert _matched() == {ids[0]: True, ids[1]: False, ids[2]: False, ids[3]: False}


def test_a_found_model_ignored_since_the_pass_began_is_not_searched_for(settings):
    ids = _add(3)
    src = Source()

    def ignore_the_last(query):
        with new_session() as other:   # the user, through the API, mid-pass
            other.get(FoundModel, ids[2]).state = FoundState.ignored.value
            other.commit()

    src.during = ignore_the_last
    with new_session() as session:
        assert found.match_new(session, src, limit=10) == 2
    assert len(src.queries) == 2
    assert _matched() == {ids[0]: True, ids[1]: True, ids[2]: False}


def _rescan(*listing: tuple[str, int]):
    # A second session records the agent's scan while the worker awaits the source.
    with new_session() as session:
        tier = session.scalars(select(Tier)).one()
        found.record(session, tier, scan.recognise(list(listing), set()))
        session.commit()


def test_rescan_drops_model_during_search_and_worker_matches_next(client, settings):
    keep = ("second/model2-Q4_K_M.gguf", 1002)
    _rescan(("first/model1-Q4_K_M.gguf", 1001), keep)
    src = Source()
    src.during = lambda query: _rescan(keep)
    Worker(settings, source=src).tick()
    [remaining] = client.get("/api/found").json()
    assert remaining["path"] == "second"
    assert remaining["match"] is not None
    assert len(src.queries) == 2


@pytest.mark.parametrize("drop_first", [False, True], ids=["same-row", "reused-id"])
def test_rescan_replaces_files_during_search_and_old_match_is_discarded(
        client, settings, drop_first):
    path = "first/model1-Q4_K_M.gguf"
    _rescan((path, 1001))
    src = Source()

    def replace_files(query):
        if drop_first:
            _rescan()  # SQLite can give the next scan the deleted model's id.
        _rescan((path, 2002))

    src.during = replace_files
    worker = Worker(settings, source=src)
    worker.tick()
    [replacement] = client.get("/api/found").json()
    assert replacement["total_bytes"] == 2002
    assert replacement["match"] is None
    src.during = lambda query: None
    worker.tick()
    assert client.get("/api/found").json()[0]["match"] is not None


def test_ignore_during_search_keeps_the_found_model_unmatched(client, settings):
    _rescan(("first/model1-Q4_K_M.gguf", 1001))
    [model] = client.get("/api/found").json()
    src = Source()
    src.during = lambda query: client.post(f"/api/found/{model['id']}/ignore")
    Worker(settings, source=src).tick()
    [ignored] = client.get("/api/found").json()
    assert ignored["state"] == "ignored"
    assert ignored["match"] is None


def test_a_rate_limited_pass_goes_on_and_the_source_rests(settings, monkeypatch):
    _add(3)
    src = Source(limited_from=0, retry_after=120)
    worker = Worker(settings, source=src)
    clock = [1000.0]
    monkeypatch.setattr(local.time, "monotonic", lambda: clock[0])
    ran: list[bool] = []
    monkeypatch.setattr(worker.agent, "next_job",
                        lambda session: None if ran else ran.append(True))
    worker.tick()
    assert ran == [True]   # the pass went on to its jobs
    assert worker.source_resting() and len(src.queries) == 1
    worker.tick()          # resting: the source is not asked again
    assert len(src.queries) == 1
    clock[0] += 121
    src.limited_from = None
    worker.tick()
    assert not worker.source_resting() and all(_matched().values())


@pytest.mark.parametrize(("given", "rest"), [(None, local.RATE_LIMIT_REST_S),
                                             (10**6, local.RATE_LIMIT_MAX_REST_S)])
def test_the_rest_has_a_default_and_a_ceiling(settings, monkeypatch, given, rest):
    _add(1)
    worker = Worker(settings, source=Source(limited_from=0, retry_after=given))
    monkeypatch.setattr(local.time, "monotonic", lambda: 0.0)
    worker.tick()
    assert worker._source_rest_until == rest


# ---------------------------------------------------------------- the Hub client's 429
def _limited_client(monkeypatch, proxied: bool):
    """The client `huggingface_hub` gets, on the direct route or a proxy's (issue 314)."""
    calls: list[str] = []

    def handler(request):
        calls.append(request.url.path)
        return httpx2.Response(429, headers={"Retry-After": "30"}, text="slow down")

    for name in PROXIES:
        monkeypatch.delenv(name, raising=False)
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    client = hubnet.client()
    if proxied:
        client._mounts = {k: httpx2.MockTransport(handler) for k in client._mounts}
    else:
        client._transport = FamilyFallback(
            httpx2.MockTransport(handler), httpx2.MockTransport(handler),
            resolve=Net([V4]).resolve, connect=Net([V4]).connect)
    return client, calls


ROUTES = pytest.mark.parametrize("proxied", [False, True], ids=["direct", "proxy"])


@ROUTES
def test_inside_no_waiting_a_429_from_the_hub_raises_at_once(monkeypatch, proxied):
    client, calls = _limited_client(monkeypatch, proxied)
    with no_waiting(), pytest.raises(SourceRateLimited) as e:
        client.get("https://hub.example.test/api/models")
    assert e.value.retry_after == 30 and calls == ["/api/models"]


@ROUTES
def test_outside_no_waiting_a_429_is_left_to_the_hub_client(monkeypatch, proxied):
    client, _ = _limited_client(monkeypatch, proxied)
    assert client.get("https://hub.example.test/api/models").status_code == 429
