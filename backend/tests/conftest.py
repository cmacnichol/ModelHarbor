"""Shared fixtures: a fake source, a throwaway database and provisioning repo."""

import json
import textwrap

import pytest
from databases import database_url, drop_test_databases
from fastapi.testclient import TestClient

from modelharbor.app import create_app
from modelharbor.config import Settings, TierConfig
from modelharbor.sources.base import ModelDetail, ModelSummary, VariantInfo


class FakeSource:
    name = "fake"

    def search(self, query, fmts, sort, limit, max_gb=None):
        tags = [f"max_gb={max_gb}"] if max_gb else []
        return [ModelSummary(repo=f"org/{query or 'any'}", formats=list(fmts), tags=tags)]

    def detail(self, repo, revision, memory_budget_gb):
        from modelharbor.sources.variants import fit
        size = 4 * 10**9
        v = VariantInfo(key="Q4_K_M", format="gguf", quantization="Q4_K_M", total_bytes=size,
                        fit=fit(size, memory_budget_gb), files=[], dependencies=[],
                        include=["m-Q4_K_M.gguf"])
        return ModelDetail(summary=ModelSummary(repo=repo), revision="a" * 40, license="mit",
                           variants=[v])

    def revisions(self, repo, limit=None):
        return ["a" * 40][:limit]

    def card(self, repo, revision):
        return "# card"


@pytest.fixture(autouse=True)
def _drop_test_databases():
    """On PostgreSQL, each test's schemas go when it ends (tests/databases.py)."""
    yield
    drop_test_databases()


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
