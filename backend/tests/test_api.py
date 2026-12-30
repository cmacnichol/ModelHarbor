"""API wiring with a fake source and a throwaway database."""

import json

import httpx
import pytest
from conftest import DOWN_REPO, GATED_REPO, MISSING_REPO, UNKNOWN_REVISION
from front_door import FrontDoor

from modelharbor.agent.local import Worker
from modelharbor.catalog.models import RevisionEvent
from modelharbor.config import LLMConfig
from modelharbor.db import init_db, new_session
from modelharbor.llm.client import LLMClient


def test_search_and_detail(client):
    r = client.get("/api/sources/hf/models", params={"q": "qwen", "format": "gguf"})
    assert r.status_code == 200 and r.json()[0]["repo"] == "org/qwen"
    d = client.get("/api/sources/hf/models/org/qwen-GGUF").json()
    assert d["summary"]["repo"] == "org/qwen-GGUF" and d["variants"][0]["fit"] == "fits"


def test_unknown_revision_answers_404_naming_repo_and_revision(client):
    for route in ("models", "card"):
        r = client.get(f"/api/sources/hf/{route}/org/qwen-GGUF",
                       params={"revision": UNKNOWN_REVISION})
        assert r.status_code == 404, route
        assert "org/qwen-GGUF" in r.json()["detail"] and UNKNOWN_REVISION in r.json()["detail"]


@pytest.mark.parametrize("route", ["models", "card"])
@pytest.mark.parametrize(("repo", "status", "says"), [
    (MISSING_REPO, 404, "not found"),
    (GATED_REPO, 403, "gated"),
    (DOWN_REPO, 502, "did not answer"),
])
def test_source_errors_on_detail_and_card(client, route, repo, status, says):
    r = client.get(f"/api/sources/hf/{route}/{repo}")
    assert r.status_code == status and says in r.json()["detail"]
    assert repo in r.json()["detail"]


def test_card_reads_at_a_known_revision(client):
    r = client.get("/api/sources/hf/card/org/qwen-GGUF", params={"revision": "a" * 40})
    assert r.status_code == 200 and r.text == "# card"


def test_search_with_the_source_down_answers_502(client):
    r = client.get("/api/sources/hf/models", params={"q": "down"})
    assert r.status_code == 502 and "did not answer" in r.json()["detail"]


@pytest.mark.parametrize(("repo", "revision", "status"), [
    (MISSING_REPO, None, 404), (GATED_REPO, None, 403), (DOWN_REPO, None, 502),
    ("org/qwen-GGUF", UNKNOWN_REVISION, 404),
])
def test_download_maps_source_errors(client, repo, revision, status):
    r = client.post("/api/downloads",
                    json={"repo": repo, "variant": "Q4_K_M", "revision": revision})
    assert r.status_code == status and repo in r.json()["detail"]


@pytest.mark.parametrize("route", ["summarize", "recommend"])
@pytest.mark.parametrize(("repo", "revision", "status"), [
    (MISSING_REPO, None, 404), (GATED_REPO, None, 403), (DOWN_REPO, None, 502),
    ("org/qwen-GGUF", UNKNOWN_REVISION, 404),
])
def test_assistant_maps_source_errors(client, route, repo, revision, status):
    # The source is read before the model is asked: a call to the gateway fails the test.
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"the gateway was called: {request.url}")

    client.app.state.llm = LLMClient(LLMConfig(), None, httpx.MockTransport(never))
    r = client.post(f"/api/assistant/{route}", json={"repo": repo, "revision": revision})
    assert r.status_code == status and repo in r.json()["detail"]


def test_import_then_catalog_and_tiers(client):
    rep = client.post("/api/catalog/import/registry").json()
    assert sorted(rep["created"]) == ["big", "big-draft"] and rep["unlocked"] == ["big-draft"]
    arts = {a["alias"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert arts["big"]["dependencies"] == ["big-draft"]
    assert arts["big"]["revision"] == "b" * 40

    # No copies yet: pinned promotions are blocked for lack of a source, not executed.
    prop = client.post("/api/tiers/evaluate", json={"kind": "schedule"}).json()
    assert prop["actions"] == []
    assert {b["alias"] for b in prop["blocked"]} == {"big-draft", "big"}


def test_assistant_reports_disabled(client):
    r = client.post("/api/assistant/search", json={"text": "small coding model"})
    assert r.status_code == 503


MCP_ASSISTANT_DEFAULTS = {"mcp_notes": True, "assistant_notes": True, "mcp_tags": True,
                          "assistant_tags": True, "mcp_usage": False}


def test_mcp_and_assistant_switches_default_and_save(client):
    """A database without the row (every install before this setting) gets the defaults:
    notes go to both paths, usage reports from MCP clients are off."""
    assert client.get("/api/settings").json()["mcp_assistant"] == MCP_ASSISTANT_DEFAULTS

    changed = {"mcp_notes": False, "assistant_notes": False, "mcp_tags": True,
               "assistant_tags": False, "mcp_usage": True}
    r = client.put("/api/settings/mcp-assistant", json=changed)
    assert r.status_code == 200 and r.json() == changed
    assert client.get("/api/settings").json()["mcp_assistant"] == changed

    back = {"mcp_notes": True, "assistant_notes": False, "mcp_tags": False,
            "assistant_tags": True, "mcp_usage": False}
    assert client.put("/api/settings/mcp-assistant", json=back).json() == back
    assert client.get("/api/settings").json()["mcp_assistant"] == back
    assert client.put("/api/settings/mcp-assistant",
                      json=back | {"mcp_usage": "maybe"}).status_code == 422


def test_lookup(client):
    client.post("/api/catalog/import/registry")
    r = client.get("/api/catalog/lookup", params={"repos": "mlx-community/Big-4bit,x/y"})
    assert r.json() == {"mlx-community/Big-4bit": [{"alias": "big", "tiers": []}]}


def test_lookup_names_the_tiers_holding_a_verified_copy(client):
    from sqlalchemy import select

    from modelharbor.catalog.models import Artifact, Copy, CopyState, Tier
    from modelharbor.db import get_session

    client.post("/api/catalog/import/registry")
    session = next(get_session())
    big, draft = (session.scalars(select(Artifact).where(Artifact.alias == n)).one()
                  for n in ("big", "big-draft"))
    hot, cold = sorted(session.scalars(select(Tier)).all(), key=lambda t: t.level)
    session.add_all([
        Copy(artifact=big, tier=cold, path="/x", state=CopyState.verified),
        Copy(artifact=big, tier=hot, path="/x", state=CopyState.verified),
        Copy(artifact=draft, tier=hot, path="/x", state=CopyState.transferring),
    ])
    session.commit()
    r = client.get("/api/catalog/lookup",
                   params={"repos": "mlx-community/Big-4bit," + draft.repo}).json()
    # Only verified copies count, hottest tier first.
    assert r["mlx-community/Big-4bit"] == [{"alias": "big", "tiers": [hot.name, cold.name]}]
    assert {"alias": "big-draft", "tiers": []} in r[draft.repo]


def _relock(root, alias, revision):
    path = root / "storage" / "models.lock.json"
    lock = json.loads(path.read_text(encoding="utf-8"))
    lock["models"][alias]["revision"] = revision
    path.write_text(json.dumps(lock), encoding="utf-8")


def test_new_revision_supersedes_and_keeps_one_current(client, provisioning_repo):
    client.post("/api/catalog/import/registry")
    _relock(provisioning_repo, "big", "d" * 40)
    rep = client.post("/api/catalog/import/registry").json()
    assert rep["superseded"] == ["big: bbbbbbbb -> dddddddd"]

    arts = {a["label"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert arts["big"]["revision"] == "d" * 40 and not arts["big"]["superseded"]
    old = arts["big@bbbbbbbb"]
    assert old["superseded"] and old["superseded_by"] == "big"
    assert arts["big"]["dependencies"] == ["big-draft"]
    # Browser badges only count the current artifact.
    assert client.get("/api/catalog/lookup", params={"repos": "mlx-community/Big-4bit"}).json() \
        == {"mlx-community/Big-4bit": [{"alias": "big", "tiers": []}]}

    # Importing again with the same lock changes nothing.
    rep = client.post("/api/catalog/import/registry").json()
    assert rep["superseded"] == [] and "big" in rep["updated"]


def test_legacy_history_survives_rollback_and_restart(client, provisioning_repo, settings):
    url = "/api/catalog/import/registry"
    client.post(url)
    _relock(provisioning_repo, "big", "d" * 40)
    client.post(url)
    with new_session() as session:
        # Simulate an older catalog with both artifacts but no recorded times.
        session.execute(RevisionEvent.__table__.delete())
        session.commit()
    rows = client.get("/api/catalog/artifacts").json()
    current = next(a for a in rows if a["label"] == "big")
    path = f"/api/catalog/artifacts/{current['id']}/history"
    undated = [{"revision": c * 40, "became_current": None} for c in "db"]
    assert client.get(path).json() == undated
    _relock(provisioning_repo, "big", "b" * 40)
    client.post(url)
    init_db(settings.database_url)
    first, *rest = client.get(path).json()
    assert first["revision"] == "b" * 40 and first["became_current"]
    assert rest == undated


def test_registry_rollback_revives_the_same_artifact_and_holds_it(client, provisioning_repo):
    url = "/api/catalog/import/registry"
    client.post(url)
    [original] = [a for a in client.get("/api/catalog/artifacts").json() if a["alias"] == "big"]
    _relock(provisioning_repo, "big", "d" * 40)
    client.post(url)
    _relock(provisioning_repo, "big", "b" * 40)
    report = client.post(url).json()
    assert report["restored_held"] == ["big: " + "b" * 40]
    rows = client.get("/api/catalog/artifacts").json()
    [current] = [a for a in rows if a["alias"] == "big" and not a["superseded"]]
    assert current["id"] == original["id"]
    assert current["held"] and current["dependencies"] == ["big-draft"]
    assert [a["label"] for a in rows if a["superseded"]] == ["big@dddddddd"]
    assert client.post(url).json()["restored_held"] == []
    history = client.get(f"/api/catalog/artifacts/{original['id']}/history").json()
    assert [row["revision"] for row in history] == ["b" * 40, "d" * 40, "b" * 40]
    dates = [row["became_current"] for row in history]
    assert all(dates) and dates == sorted(dates, reverse=True)
    _relock(provisioning_repo, "big", "d" * 40)
    assert "held" in client.post(url).json()["skipped"][0]


@pytest.mark.parametrize("repeat", [False, True], ids=["rollback", "held"])
@pytest.mark.parametrize(("field", "replacement"), [
    ("repo: mlx-community/Big-4bit", "repo: other/Big-4bit"),
    ("format: mlx", "format: gguf"),
    ("format: mlx", "format: mlx\n    include: [different.safetensors]"),
])
def test_registry_rejects_identity_changes_before_reusing_a_lock(
        client, provisioning_repo, repeat, field, replacement):
    url = "/api/catalog/import/registry"
    client.post(url)
    _relock(provisioning_repo, "big", "d" * 40)
    client.post(url)
    _relock(provisioning_repo, "big", "b" * 40)
    if repeat:
        assert client.post(url).json()["restored_held"]
    before = client.get("/api/catalog/artifacts").json()
    path = provisioning_repo / "storage" / "models.yml"
    path.write_text(path.read_text(encoding="utf-8").replace(field, replacement, 1),
                    encoding="utf-8")
    report = client.post(url).json()
    assert len(report["skipped"]) == 1 and report["skipped"][0].startswith("big:")
    assert report["updated"] == ["big-draft"] and not report["restored_held"]
    assert client.get("/api/catalog/artifacts").json() == before


def test_registry_rollback_keeps_the_library_lock_on_repeat_import(client, provisioning_repo):
    url = "/api/catalog/import/registry"
    client.post(url)
    _relock(provisioning_repo, "big", "d" * 40)
    client.post(url)

    # The provisioning lock has lost the digest and size of the original file.
    path = provisioning_repo / "storage" / "models.lock.json"
    lock = json.loads(path.read_text(encoding="utf-8"))
    lock["models"]["big"].update(revision="b" * 40, files=[], total_bytes=0)
    path.write_text(json.dumps(lock), encoding="utf-8")
    for _ in range(2):
        assert client.post(url).status_code == 200
        [art] = [a for a in client.get("/api/catalog/artifacts").json() if a["label"] == "big"]
        assert art["files"] == [
            {"path": "model.safetensors", "size": 30 * 10**9, "sha256": "c" * 64}]
        assert art["total_bytes"] == 30 * 10**9 and art["held"]


def test_registry_rollback_does_not_link_a_removed_draft(client, provisioning_repo):
    url = "/api/catalog/import/registry"
    client.post(url)
    rows = client.get("/api/catalog/artifacts").json()
    [draft] = [a for a in rows if a["alias"] == "big-draft"]
    path = provisioning_repo / "storage" / "models.yml"
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("big-draft", "other-draft"), encoding="utf-8")
    _relock(provisioning_repo, "big", "d" * 40)
    client.post(url)
    response = client.post(f"/api/catalog/artifacts/{draft['id']}/remove",
                           json={"confirm": "big-draft"})
    assert response.status_code == 200
    path.write_text(original, encoding="utf-8")
    _relock(provisioning_repo, "big", "b" * 40)
    assert client.post(url).json()["warnings"]
    [art] = [a for a in client.get("/api/catalog/artifacts").json() if a["label"] == "big"]
    assert art["dependencies"] == ["other-draft"]


def test_only_one_current_artifact_per_alias(client):
    from sqlalchemy.exc import IntegrityError

    from modelharbor.catalog.models import Artifact
    from modelharbor.db import get_session

    session = next(get_session())
    session.add_all([Artifact(alias="dup", repo="a/b", format="mlx", revision="1"),
                     Artifact(alias="dup", repo="a/b", format="mlx", revision="2")])
    with pytest.raises(IntegrityError):
        session.commit()


@pytest.fixture
def door(client, settings, monkeypatch) -> FrontDoor:
    return FrontDoor(monkeypatch, Worker(settings))


def test_workload_and_active_profile_make_artifacts_in_use(client, door):
    from sqlalchemy import select

    from modelharbor.catalog.models import (
        Artifact,
        Copy,
        CopyState,
        EngineProfile,
        Tier,
    )
    from modelharbor.db import get_session

    client.post("/api/catalog/import/registry")
    session = next(get_session())
    big, draft = (session.scalars(select(Artifact).where(Artifact.alias == n)).one()
                  for n in ("big", "big-draft"))
    tiers = session.scalars(select(Tier)).all()
    for a in (big, draft):
        for tier in tiers:
            session.add(Copy(artifact=a, tier=tier, path="/x", state=CopyState.verified))
        a.assigned_tier = None
    session.add(EngineProfile(host="ai-01", engine="splash", name="default",
                              artifact=big, active=True))
    session.commit()

    prop = client.post("/api/tiers/evaluate",
                       json={"kind": "manual", "op": "demote", "aliases": ["big", "big-draft"]})
    reasons = {b["alias"]: b["reason"] for b in prop.json()["blocked"]}
    assert prop.json()["actions"] == []
    assert reasons == {"big": "in use", "big-draft": "in use as a dependency"}

    # A workload pointing at the draft alone also counts.
    profile = session.scalars(select(EngineProfile)).one()
    profile.active = False
    session.commit()
    door.report(("tiny", "big-draft", None))
    prop = client.post("/api/tiers/evaluate",
                       json={"kind": "manual", "op": "demote", "aliases": ["big", "big-draft"]})
    assert [a["alias"] for a in prop.json()["actions"]] == ["big"]
    assert {b["alias"]: b["reason"] for b in prop.json()["blocked"]} == {"big-draft": "in use"}


def _in_use(client) -> dict[str, list[tuple[str, str]]]:
    return {a["label"]: [(r["kind"], r["name"]) for r in a["in_use"]]
            for a in client.get("/api/catalog/artifacts").json()}


def _guard_reasons(client) -> dict[str, str]:
    """What the in-use guard says about removing big and big-draft from the serving tier."""
    prop = client.post("/api/tiers/evaluate", json={
        "kind": "manual", "op": "demote", "aliases": ["big", "big-draft"]}).json()
    return {b["alias"]: b["reason"] for b in prop["blocked"]
            if b["reason"].startswith("in use")}


def _in_use_world(client):
    from sqlalchemy import select

    from modelharbor.catalog.models import Artifact, Copy, CopyState, Tier
    from modelharbor.db import get_session

    client.post("/api/catalog/import/registry")
    session = next(get_session())
    big, draft = (session.scalars(select(Artifact).where(Artifact.alias == n)).one()
                  for n in ("big", "big-draft"))
    for a in (big, draft):
        for tier in session.scalars(select(Tier)).all():
            session.add(Copy(artifact=a, tier=tier, path="/x", state=CopyState.verified))
        a.assigned_tier = None
    session.commit()
    return session, big, draft


@pytest.mark.parametrize("kind", ["loaded", "profile", "workload"])
def test_the_library_says_why_an_artifact_is_in_use(client, door, kind):
    """Each direct reason, and the dependency it makes of big-draft, as the guard sees it."""
    from modelharbor.catalog.models import EngineProfile, EngineState

    session, big, _ = _in_use_world(client)
    assert _in_use(client) == {"big": [], "big-draft": []}
    assert _guard_reasons(client) == {}
    if kind == "loaded":
        session.add(EngineState(engine="splash", model="Big-4bit", artifact=big, loaded=True))
        name = "splash"
    elif kind == "profile":
        session.add(EngineProfile(host="ai-01", engine="splash", name="default",
                                  artifact=big, active=True))
        name = "splash/default"
    else:
        door.report(("coding-default", "big", "big-draft"))
        name = "coding-default"
    session.commit()
    assert _in_use(client) == {"big": [(kind, name)], "big-draft": [("dependency", "big")]}
    # The screen and the guard agree.
    assert _guard_reasons(client) == {"big": "in use", "big-draft": "in use as a dependency"}
    one = client.get("/api/catalog/by-repo/mlx-community/Big-4bit").json()[0]
    assert one["in_use"] == [{"kind": kind, "name": name}]


def test_an_in_use_dependency_lists_its_own_reason_and_its_users(client, door):
    from modelharbor.catalog.models import EngineProfile

    session, big, _ = _in_use_world(client)
    door.report(("tiny", "big-draft", None))
    session.add(EngineProfile(host="ai-01", engine="splash", name="default",
                              artifact=big, active=False))  # inactive: not a reason
    session.commit()
    assert _in_use(client) == {"big": [], "big-draft": [("workload", "tiny")]}
    door.report(("tiny", "big-draft", None), ("writing", "big", "big-draft"))
    assert _in_use(client) == {"big": [("workload", "writing")],
                               "big-draft": [("workload", "tiny"), ("dependency", "big")]}


def test_protected_is_set_and_cleared_but_not_on_a_superseded_artifact(client, provisioning_repo):
    client.post("/api/catalog/import/registry")
    _relock(provisioning_repo, "big", "d" * 40)
    client.post("/api/catalog/import/registry")
    arts = {a["label"]: a for a in client.get("/api/catalog/artifacts").json()}
    url = f"/api/catalog/artifacts/{arts['big']['id']}"
    assert client.patch(url, json={"protected": True}).json()["protected"] is True
    assert client.patch(url, json={"protected": False}).json()["protected"] is False
    old = f"/api/catalog/artifacts/{arts['big@bbbbbbbb']['id']}"
    r = client.patch(old, json={"protected": True})
    assert r.status_code == 409 and "read-only" in r.json()["detail"]


def test_catalog_by_repo_lists_current_and_superseded(client, provisioning_repo):
    client.post("/api/catalog/import/registry")
    _relock(provisioning_repo, "big", "d" * 40)
    client.post("/api/catalog/import/registry")
    rows = client.get("/api/catalog/by-repo/mlx-community/Big-4bit").json()
    assert [(a["label"], a["superseded"]) for a in rows] == [("big", False),
                                                            ("big@bbbbbbbb", True)]
    assert rows[0]["dependencies"] == ["big-draft"] and rows[1]["superseded_by"] == "big"
    assert client.get("/api/catalog/by-repo/org/none").json() == []


# The Hugging Face source turns the Hub client's errors into source-neutral ones.

def _hub_error(cls, status=404):
    import httpx2
    return cls("hub says no", response=httpx2.Response(
        status, request=httpx2.Request("GET", "https://hub.example.lan/api/models/org/m")))


class _RaisingHub:
    def __init__(self, error):
        self.error = error

    def model_info(self, *a, **kw):
        raise self.error

    def list_models(self, **kw):
        raise self.error

    def list_repo_commits(self, *a, **kw):
        raise self.error


def _hf(error):
    from modelharbor.sources.huggingface import HuggingFaceSource
    src = HuggingFaceSource(endpoint="https://hub.example.lan")
    src.api = _RaisingHub(error)
    return src


def test_hub_errors_become_source_errors():
    import httpx2
    from huggingface_hub.errors import (
        GatedRepoError,
        HfHubHTTPError,
        RepositoryNotFoundError,
        RevisionNotFoundError,
    )

    from modelharbor.sources.base import SourceGated, SourceNotFound, SourceUnavailable

    with pytest.raises(SourceNotFound) as e:
        _hf(_hub_error(RevisionNotFoundError)).detail("org/m", "f" * 40)
    assert e.value.revision == "f" * 40 and str(e.value) == f"org/m has no revision {'f' * 40}"
    with pytest.raises(SourceNotFound, match="org/m not found"):
        _hf(_hub_error(RepositoryNotFoundError)).detail("org/m", None)
    with pytest.raises(SourceGated):
        _hf(_hub_error(GatedRepoError, 403)).detail("org/m", None)
    with pytest.raises(SourceUnavailable):
        _hf(_hub_error(HfHubHTTPError, 503)).revisions("org/m")
    with pytest.raises(SourceUnavailable):
        _hf(httpx2.ConnectError("refused")).search("q", ["any"], "best", 5)
    with pytest.raises(KeyError):   # a bug stays a bug, not a source error
        _hf(KeyError("x")).detail("org/m", None)


def test_hub_card_tells_a_missing_readme_from_an_unknown_revision(monkeypatch):
    import httpx
    from huggingface_hub.errors import RevisionNotFoundError

    from modelharbor.sources import huggingface
    from modelharbor.sources.base import SourceGated, SourceNotFound, SourceUnavailable

    def answer(status, code=None):
        headers = {"X-Error-Code": code} if code else {}
        monkeypatch.setattr(huggingface.httpx, "get",
                            lambda *a, **kw: httpx.Response(status, headers=headers, text="x"))

    class Hub:  # the repository and revision exist
        def model_info(self, *a, **kw):
            return None

    src = _hf(None)
    src.api = Hub()
    answer(404, "EntryNotFound")
    assert src.card("org/m", "a" * 40) == ""          # no README at a known revision
    answer(401, "GatedRepo")
    with pytest.raises(SourceGated):
        src.card("org/m", None)
    answer(503)
    with pytest.raises(SourceUnavailable):
        src.card("org/m", None)
    answer(200)
    assert src.card("org/m", None) == "x"

    # The file endpoint says EntryNotFound for an unknown revision too: metadata decides.
    src = _hf(_hub_error(RevisionNotFoundError))
    answer(404, "EntryNotFound")
    with pytest.raises(SourceNotFound, match="no revision"):
        src.card("org/m", "f" * 40)


def _addresses(monkeypatch) -> list[str]:
    """Every address the source asks for, answered with a text."""
    import httpx

    from modelharbor.sources import huggingface

    asked: list[str] = []

    def get(url, **kw):
        asked.append(str(httpx.URL(url)))
        return httpx.Response(200, text="{}")

    monkeypatch.setattr(huggingface.httpx, "get", get)
    return asked


@pytest.mark.parametrize("repo", ["api/whoami-v2?x=", "org/m#", "org/../m", "../api", "a/b/c",
                                  "org/m/resolve/main/x?", ""])
def test_a_name_that_is_no_repository_asks_the_source_nothing(monkeypatch, repo):
    from modelharbor.sources.base import SourceNotFound

    asked = _addresses(monkeypatch)
    src = _hf(None)
    for read in (src.card, src.repo_config, lambda r, rev: src.file_start(r, "main", "f", 1),
                 lambda r, rev: src.revisions(r, 1)):
        with pytest.raises(SourceNotFound):
            read(repo, None)
    assert asked == []


def test_a_revision_stays_one_part_of_the_address(monkeypatch):
    from modelharbor.sources.base import SourceNotFound

    asked = _addresses(monkeypatch)
    src = _hf(None)
    for revision in (None, "refs/pr/1", "../../../../api/whoami-v2?x="):
        src.card("org/m", revision)
    base = f"{src.endpoint}/org/m/resolve/"
    assert asked == [f"{base}main/README.md", f"{base}refs%2Fpr%2F1/README.md",
                     f"{base}..%2F..%2F..%2F..%2Fapi%2Fwhoami-v2%3Fx%3D/README.md"]
    with pytest.raises(SourceNotFound, match="no revision"):
        src.card("org/m", "..")
    assert len(asked) == 3


def test_the_card_route_refuses_a_name_that_leads_elsewhere(client, monkeypatch):
    asked = _addresses(monkeypatch)
    client.app.state.hf = _hf(None)
    r = client.get("/api/sources/hf/card/api/whoami-v2%3Fx=")
    assert r.status_code == 404 and asked == []
