"""API wiring with a fake source and a throwaway database."""

import json
import textwrap

import pytest
from fastapi.testclient import TestClient

from modelharbor.app import create_app
from modelharbor.config import Settings, TierConfig
from modelharbor.sources.base import ModelDetail, ModelSummary, VariantInfo


class FakeSource:
    name = "fake"

    def search(self, query, fmt, sort, limit):
        return [ModelSummary(repo=f"org/{query or 'any'}", formats=[fmt])]

    def detail(self, repo, revision, memory_budget_gb):
        v = VariantInfo(key="Q4_K_M", format="gguf", quantization="Q4_K_M", total_bytes=4 * 10**9,
                        fit="fits", files=[], dependencies=[], include=["m-Q4_K_M.gguf"])
        return ModelDetail(summary=ModelSummary(repo=repo), revision="a" * 40, license="mit",
                           variants=[v])

    def card(self, repo, revision):
        return "# card"


@pytest.fixture
def provisioning_repo(tmp_path):
    root = tmp_path / "provisioning"
    (root / "storage").mkdir(parents=True)
    (root / "storage" / "models.yml").write_text(textwrap.dedent("""
        models:
          big:
            repo: mlx-community/Big-4bit
            format: mlx
            role: target
            storage_policy: pinned
            draft: big-draft
          big-draft:
            repo: incoai/Big-DFlash2
            format: mlx
            role: draft
            storage_policy: pinned
            expected_gb: 1.0
    """), encoding="utf-8")
    lock = {"schema": 1, "models": {"big": {
        "repo": "mlx-community/Big-4bit", "revision": "b" * 40, "total_bytes": 30 * 10**9,
        "files": [{"path": "model.safetensors", "size": 30 * 10**9, "sha256": "c" * 64}]}}}
    (root / "storage" / "models.lock.json").write_text(json.dumps(lock), encoding="utf-8")
    return root


@pytest.fixture
def client(tmp_path, provisioning_repo):
    s = Settings(
        database_url=f"sqlite:///{(tmp_path / 't.db').as_posix()}",
        tiers=[TierConfig(name="mac-ssd", rank=0, host="ai-01", root="/x", budget_gb=300),
               TierConfig(name="nas-flash", rank=1, host="nas", root="/y", budget_gb=800)],
    )
    s.registry.repo = str(provisioning_repo)
    s.llm.enabled = False
    app = create_app(s)
    app.state.hf = FakeSource()
    return TestClient(app)


def test_search_and_detail(client):
    r = client.get("/api/sources/hf/models", params={"q": "qwen", "format": "gguf"})
    assert r.status_code == 200 and r.json()[0]["repo"] == "org/qwen"
    d = client.get("/api/sources/hf/models/org/qwen-GGUF").json()
    assert d["summary"]["repo"] == "org/qwen-GGUF" and d["variants"][0]["fit"] == "fits"


def test_registry_entry_yaml(client):
    r = client.get("/api/sources/hf/registry-entry/org/qwen-GGUF", params={"variant": "Q4_K_M"})
    assert "include:" in r.text and "storage_policy: nas-only" in r.text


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


def test_lookup(client):
    client.post("/api/catalog/import/registry")
    r = client.get("/api/catalog/lookup", params={"repos": "mlx-community/Big-4bit,x/y"})
    assert r.json() == {"mlx-community/Big-4bit": ["big"]}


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
        == {"mlx-community/Big-4bit": ["big"]}

    # Importing again with the same lock changes nothing.
    rep = client.post("/api/catalog/import/registry").json()
    assert rep["superseded"] == [] and "big" in rep["updated"]


def test_only_one_current_artifact_per_alias(client):
    from sqlalchemy.exc import IntegrityError

    from modelharbor.catalog.models import Artifact
    from modelharbor.db import get_session

    session = next(get_session())
    session.add_all([Artifact(alias="dup", repo="a/b", format="mlx", revision="1"),
                     Artifact(alias="dup", repo="a/b", format="mlx", revision="2")])
    with pytest.raises(IntegrityError):
        session.commit()


def test_workload_and_active_profile_make_artifacts_in_use(client):
    from sqlalchemy import select

    from modelharbor.catalog.models import Artifact, Copy, CopyState, EngineProfile, Workload
    from modelharbor.db import get_session

    client.post("/api/catalog/import/registry")
    session = next(get_session())
    big, draft = (session.scalars(select(Artifact).where(Artifact.alias == n)).one()
                  for n in ("big", "big-draft"))
    for a in (big, draft):
        for tier in ("mac-ssd", "nas-flash"):
            session.add(Copy(artifact=a, tier=tier, path="/x", state=CopyState.verified))
        a.storage_policy = a.storage_policy.__class__("cached")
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
    session.add(Workload(name="tiny", artifact=draft, engine="omlx"))
    session.commit()
    prop = client.post("/api/tiers/evaluate",
                       json={"kind": "manual", "op": "demote", "aliases": ["big", "big-draft"]})
    assert [a["alias"] for a in prop.json()["actions"]] == ["big"]
    assert {b["alias"]: b["reason"] for b in prop.json()["blocked"]} == {"big-draft": "in use"}
