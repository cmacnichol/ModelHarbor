"""Check now at a rate limit (issue 314; docs/tiering.md, "Update check"): it stops at the
first 429, keeps the results before it, and leaves what it did not reach as it was. Through
the real route and the real Hugging Face source, pointed at a stand-in on this machine."""

from __future__ import annotations

import datetime as dt

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from source_stand_in import standing_in

from modelharbor.app import create_app
from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile, utcnow
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.sources.base import SourceRateLimited
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.tiers.automation import Automation

REPOS = [f"org/r{n}-mlx-4bit" for n in range(1, 5)]
REV, REV2, REV3 = "1" * 40, "2" * 40, "3" * 40
OLD = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)   # the check before: long ago, so all are due


class Hub:
    """Answers each repository's latest commit, REV3, whose tokenizer changed, or `refuse`s:
    repository -> (status, headers)."""

    def __init__(self, server) -> None:
        self.server = server
        self.refuse: dict[str, tuple[int, dict[str, str]]] = {}
        server.answer = self.answer

    def answer(self, handler) -> None:
        repo = handler.path.partition("/api/models/")[2].partition("?")[0]
        if repo in self.refuse:
            status, headers = self.refuse[repo]
            return self.server.send_json(handler, {"error": "no"}, status, **headers)
        self.server.send_json(handler, {
            "id": repo, "modelId": repo, "sha": REV3, "pipeline_tag": "text-generation",
            "tags": ["mlx"], "siblings": [
                {"rfilename": "model.safetensors", "size": 1000, "blobId": "a" * 40,
                 "lfs": {"sha256": "a" * 64, "size": 1000, "pointerSize": 100}},
                {"rfilename": "tokenizer.json", "size": 70, "blobId": "c" * 40}]})

    @property
    def asked(self) -> list[str]:
        return [p.partition("/api/models/")[2].partition("?")[0] for p in self.server.paths]


@pytest.fixture
def server(monkeypatch):
    with standing_in(monkeypatch) as server:
        yield server


@pytest.fixture
def env(tmp_path, server):
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="local",
                                   root=str(tmp_path / "ssd"))])
    s.llm.enabled = False
    app = create_app(s)
    app.state.hf = HuggingFaceSource(endpoint=server.url)
    return TestClient(app), Hub(server), s


def _add_all() -> list[int]:
    """An artifact per repository, locked at REV, whose last check, long ago, found an
    update to REV2."""
    with new_session() as session:
        rows = [Artifact(
            alias=f"m{n}", repo=repo, format="mlx", quantization="4bit", revision=REV,
            total_bytes=1070, include=["model.safetensors", "tokenizer.json"],
            model_type="text", update_state="available", update_revision=REV2,
            update_files=["model.safetensors"], update_checked_at=OLD,
            files=[ArtifactFile(path="model.safetensors", size=1000, sha256="a" * 64),
                   ArtifactFile(path="tokenizer.json", size=70, blob_id="b" * 40)])
            for n, repo in enumerate(REPOS, start=1)]
        session.add_all(rows)
        session.commit()
        return [a.id for a in rows]


def _check_now(client, **body) -> dict:
    r = client.post("/api/catalog/updates/check", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _updates(client) -> dict[str, dict]:
    return {a["alias"]: a["update"] for a in client.get("/api/catalog/artifacts").json()}


def _due(settings) -> list[str]:
    with new_session() as session:
        return [a.alias for a in updates.due(session, settings, Automation(), utcnow())]


def _names(rows: list[dict]) -> list[str]:
    return [a["alias"] for a in rows]


LIMIT = (429, {"Retry_After": "120"})


def test_check_now_stops_at_the_first_rate_limit(env):
    client, hub, settings = env
    _add_all()
    before = _updates(client)
    assert _due(settings) == ["m1", "m2", "m3", "m4"]
    hub.refuse = {repo: LIMIT for repo in REPOS[1:]}
    out = _check_now(client)
    assert hub.asked == REPOS[:2]
    assert _names(out["checked"]) == ["m1"]
    assert out["rate_limited"] is True and out["retry_after"] == 120
    assert _names(out["not_reached"]) == ["m2", "m3", "m4"]
    after = _updates(client)
    # The one before it has its new result ...
    assert (after["m1"]["state"], after["m1"]["latest_revision"], after["m1"]["files"]) == (
        "available", REV3, ["tokenizer.json"])
    # ... and the others keep theirs, the time of the last check included: an update found
    # before is still offered, and what was due still is.
    for name in ("m2", "m3", "m4"):
        assert after[name] == before[name] and after[name]["state"] == "available"
    assert _due(settings) == ["m2", "m3", "m4"]
    assert [a["update"] for a in out["not_reached"]] == [before[n] for n in ("m2", "m3", "m4")]


def test_one_artifact_is_left_as_it_was_at_a_rate_limit(env):
    client, hub, settings = env
    ids = _add_all()
    before = _updates(client)
    hub.refuse = {REPOS[1]: (429, {})}   # a source that says nothing about the wait
    out = _check_now(client, artifact_id=ids[1])
    assert (out["checked"], out["rate_limited"], out["retry_after"]) == ([], True, None)
    assert _names(out["not_reached"]) == ["m2"]
    assert _updates(client) == before and _due(settings) == ["m1", "m2", "m3", "m4"]


def test_a_model_pages_check_changes_nothing_at_a_rate_limit(env):
    client, hub, settings = env
    _add_all()
    before = _updates(client)
    hub.refuse = {repo: LIMIT for repo in REPOS}
    out = _check_now(client, repos=[*REPOS[1:3], "org/not-in-the-library"])
    assert hub.asked == [REPOS[1]]
    assert out["checked"] == [] and _names(out["not_reached"]) == ["m2", "m3"]
    assert _updates(client) == before and _due(settings) == ["m1", "m2", "m3", "m4"]


def test_the_locks_own_commit_can_be_what_the_source_refuses(env):
    # Two artifacts of one repository: the first needs only its latest commit, the second
    # also its own, for the blob ids its lock lacks. The result of the first is kept.
    client, hub, _ = env
    ids = _add_all()
    with new_session() as session:
        two = session.get(Artifact, ids[1])
        two.repo = REPOS[0]
        next(f for f in two.files if f.path == "tokenizer.json").blob_id = None
        session.commit()
    before = _updates(client)
    hub.refuse = {f"{REPOS[0]}/revision/{REV}": LIMIT}
    out = _check_now(client, repos=[REPOS[0]])
    assert _names(out["checked"]) == ["m1"] and _names(out["not_reached"]) == ["m2"]
    assert _updates(client)["m2"] == before["m2"]


def test_without_a_rate_limit_nothing_is_left_out(env):
    client, _, settings = env
    _add_all()
    out = _check_now(client)
    assert _names(out["checked"]) == ["m1", "m2", "m3", "m4"]
    assert (out["rate_limited"], out["not_reached"], out["retry_after"]) == (False, [], None)
    assert _due(settings) == []


def test_any_other_source_error_is_recorded_and_the_check_goes_on(env):
    client, hub, settings = env
    _add_all()
    hub.refuse = {REPOS[1]: (500, {}), REPOS[2]: (404, {"X_Error_Code": "RepoNotFound"})}
    out = _check_now(client)
    assert hub.asked == REPOS and out["rate_limited"] is False and out["not_reached"] == []
    assert {n: u["state"] for n, u in _updates(client).items()} == {
        "m1": "available", "m2": "error", "m3": "error", "m4": "available"}
    assert _due(settings) == []


def test_a_rate_limit_through_a_proxy_is_one_too(env, server, monkeypatch):
    # The stand-in is the proxy: a plain-HTTP request is sent to it whole.
    client, hub, settings = env
    monkeypatch.setenv("HTTP_PROXY", server.url)
    source = client.app.state.hf = HuggingFaceSource(endpoint="http://hub.example.test")
    _add_all()
    before = _updates(client)
    hub.refuse = {repo: LIMIT for repo in REPOS[1:]}
    out = _check_now(client)
    assert server.paths[0].startswith("http://hub.example.test/api/models/")
    assert _names(out["checked"]) == ["m1"] and out["retry_after"] == 120
    assert _names(out["not_reached"]) == ["m2", "m3", "m4"]
    # The regular check reads the same way: it rests the source and records nothing.
    server.paths.clear()
    with new_session() as session, pytest.raises(SourceRateLimited) as e:
        updates.check_due(session, source, settings, Automation(), utcnow())
    assert e.value.retry_after == 120 and hub.asked == [REPOS[1]]
    after = _updates(client)
    assert all(after[name] == before[name] for name in ("m2", "m3", "m4"))
