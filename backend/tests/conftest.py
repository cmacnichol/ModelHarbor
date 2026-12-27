"""Shared fixtures: a fake source, a throwaway database and provisioning repo."""

import json
import textwrap

import pytest
from databases import database_url, drop_test_databases
from fastapi.testclient import TestClient

from modelharbor.agent import runner
from modelharbor.agent.local import LocalAgent
from modelharbor.app import create_app
from modelharbor.config import Settings, TierConfig
from modelharbor.sources.base import (
    ModelDetail,
    ModelSummary,
    SourceGated,
    SourceNotFound,
    SourceUnavailable,
    VariantInfo,
)


@pytest.fixture(autouse=True)
def no_read_test(request, monkeypatch):
    """An idle agent writes 4 GB to measure a drive: only test_read_speed.py lets it."""
    if request.module.__name__ != "test_read_speed":
        for agent in (runner.Agent, LocalAgent):
            monkeypatch.setattr(agent, "measure_speed", lambda *args: None)


# Repositories and a revision the fake source cannot read, and how it says so.
MISSING_REPO, GATED_REPO, DOWN_REPO = "org/missing", "org/gated", "org/down"
UNKNOWN_REVISION = "f" * 40


def _read(repo, revision=None):
    if repo == MISSING_REPO:
        raise SourceNotFound(f"{repo} not found", repo)
    if repo == GATED_REPO:
        raise SourceGated(f"{repo} is gated; set HF_TOKEN with access", repo)
    if repo == DOWN_REPO:
        raise SourceUnavailable(f"the source did not answer for {repo}", repo)
    if revision == UNKNOWN_REVISION:
        raise SourceNotFound(f"{repo} has no revision {revision}", repo, revision)


class FakeSource:
    name = "fake"

    def search(self, query, fmts, sort, limit, max_gb=None):
        if query == "down":
            raise SourceUnavailable("the source did not answer for the search")
        tags = [f"max_gb={max_gb}"] if max_gb else []
        return [ModelSummary(repo=f"org/{query or 'any'}", formats=list(fmts), tags=tags)]

    def detail(self, repo, revision, memory_budget_gb):
        from modelharbor.sources.variants import fit
        _read(repo, revision)
        size = 4 * 10**9
        v = VariantInfo(key="Q4_K_M", format="gguf", quantization="Q4_K_M", total_bytes=size,
                        fit=fit(size, memory_budget_gb), files=[], dependencies=[],
                        include=["m-Q4_K_M.gguf"])
        return ModelDetail(summary=ModelSummary(repo=repo), revision="a" * 40, license="mit",
                           variants=[v])

    def repo_detail(self, repo, revision, memory_budget_gb):
        return self.detail(repo, revision, memory_budget_gb)

    def revisions(self, repo, limit=None):
        _read(repo)
        return ["a" * 40][:limit]

    def card(self, repo, revision):
        _read(repo, revision)
        return "# card"


@pytest.fixture(autouse=True)
def _drop_test_databases():
    """On PostgreSQL, each test's schemas go when it ends (tests/databases.py)."""
    yield
    drop_test_databases()


@pytest.fixture(autouse=True)
def _known_test_host(monkeypatch):
    """The service refuses a host name it does not know, and the test client's is `testserver`."""
    monkeypatch.setenv("MODELHARBOR_ALLOWED_HOSTS", "testserver")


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
def settings(tmp_path, provisioning_repo):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name="mac-ssd", level=1, role="serving", host="ai-01", root="/x",
                          budget_gb=300),
               TierConfig(name="nas-flash", level=2, host="nas", root="/y", budget_gb=800)],
    )
    s.registry.repo = str(provisioning_repo)
    s.llm.enabled = False
    return s


@pytest.fixture
def client(settings):
    app = create_app(settings)
    app.state.hf = FakeSource()
    return TestClient(app)
