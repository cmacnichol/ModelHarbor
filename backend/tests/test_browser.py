"""Model families (sibling repos shown as one model) and the memory budget setting."""

from __future__ import annotations

from types import SimpleNamespace

from modelharbor.sources.base import ModelSummary
from modelharbor.sources.huggingface import HuggingFaceSource, group_families
from modelharbor.sources.variants import family

GB = 10**9


def test_family_strips_only_a_quantization_suffix():
    assert family("org/Model-27B-MLX-4bit") == "org/Model-27B-MLX"
    assert family("org/Model-27B-MLX-8bit") == "org/Model-27B-MLX"
    assert family("org/Model-8B-4bit") == "org/Model-8B"       # 8B is a size, not a quant
    assert family("org/Model-it-qat-4bit-DWQ") == "org/Model-it-qat"
    assert family("org/Model-bf16") == "org/Model"
    assert family("other/Model-27B-MLX-4bit") != family("org/Model-27B-MLX-4bit")
    assert family("org/Model-GGUF") == "org/Model-GGUF"
    assert family("org/4bit") == "org/4bit"


def test_search_results_fold_into_families():
    rows = [ModelSummary(repo="org/M-MLX-4bit", downloads=10, likes=3, formats=["mlx"]),
            ModelSummary(repo="org/Other", downloads=5),
            ModelSummary(repo="org/M-MLX-8bit", downloads=7, likes=9, formats=["mlx"]),
            ModelSummary(repo="else/M-MLX-4bit", downloads=1)]
    out = group_families(rows)
    assert [m.repo for m in out] == ["org/M-MLX-4bit", "org/Other", "else/M-MLX-4bit"]
    head = out[0]
    assert head.family == "org/M-MLX" and head.members == ["org/M-MLX-4bit", "org/M-MLX-8bit"]
    assert head.quantizations == ["4bit", "8bit"]
    assert (head.downloads, head.likes) == (17, 9)
    assert out[1].members == ["org/Other"] and out[1].quantizations == []


class FakeHub:
    """Stands in for HfApi: three sibling repos and one unrelated repo by the same author."""

    sizes = {"org/M-MLX-4bit": 20, "org/M-MLX-6bit": 30, "org/M-MLX-8bit": 200, "org/M-big": 1}

    def list_models(self, **kw):
        assert kw["author"] == "org" and kw["search"] == "M-MLX"
        return [SimpleNamespace(id=r) for r in self.sizes]

    def model_info(self, repo, revision=None, files_metadata=False):
        if repo == "org/M-MLX-6bit" and getattr(self, "broken", False):
            raise RuntimeError("gated")
        return SimpleNamespace(
            id=repo, sha="a" * 40, tags=["mlx"], card_data=None, pipeline_tag="text-generation",
            siblings=[SimpleNamespace(rfilename="model.safetensors", size=self.sizes[repo] * GB,
                                      lfs=None)],
        )


def _source() -> HuggingFaceSource:
    src = HuggingFaceSource()
    src.api = FakeHub()
    return src


def test_detail_combines_sibling_repos_on_one_page():
    d = _source().detail("org/M-MLX-6bit", None, memory_budget_gb=96)
    assert d.summary.repo == "org/M-MLX-6bit" and d.summary.family == "org/M-MLX"
    assert d.repos == ["org/M-MLX-6bit", "org/M-MLX-4bit", "org/M-MLX-8bit"]
    assert [(v.repo, v.quantization, v.fit) for v in d.variants] == [
        ("org/M-MLX-4bit", "4bit", "fits"), ("org/M-MLX-6bit", "6bit", "fits"),
        ("org/M-MLX-8bit", "8bit", "too-large")]
    assert len({v.id for v in d.variants}) == 3      # every variant key is "default"
    assert d.best_fit == "org/M-MLX-6bit#default"    # the largest that fits, across repos
    assert all(v.revision == "a" * 40 for v in d.variants)


def test_each_family_variant_carries_its_own_repository_and_commit():
    class DwqHub(FakeHub):
        sizes = {"org/M-MLX-4bit": 20, "org/M-MLX-4bit-DWQ": 21}

        def model_info(self, repo, revision=None, files_metadata=False):
            info = super().model_info(repo, revision, files_metadata)
            info.sha = ("d" if repo.endswith("DWQ") else "b") * 40
            return info

    src = HuggingFaceSource()
    src.api = DwqHub()
    d = src.detail("org/M-MLX-4bit", None, 96)
    assert [(v.repo, v.quantization, v.revision) for v in d.variants] == [
        ("org/M-MLX-4bit", "4bit", "b" * 40), ("org/M-MLX-4bit-DWQ", "4bit-dwq", "d" * 40)]


def test_a_broken_sibling_does_not_hide_the_page():
    src = _source()
    src.api.broken = True
    d = src.detail("org/M-MLX-4bit", None, 96)
    assert d.repos == ["org/M-MLX-4bit", "org/M-MLX-8bit"]


def test_pinned_revision_and_unquantized_repos_stay_single():
    src = _source()
    assert src.detail("org/M-MLX-4bit", "a" * 40, 96).repos == ["org/M-MLX-4bit"]
    src.api.list_models = None  # must not be called for a repo with no quantization suffix
    assert src.detail("org/M-big", None, 96).repos == ["org/M-big"]


# ------------------------------------------------------------------ memory budget
def test_memory_budget_setting_changes_the_fit_badge(client):
    out = client.get("/api/settings").json()
    assert out["hardware"] == {"memory_gb": 128, "memory_budget_gb": 96, "source": "config"}
    assert (out["fit_overhead"], out["fits_below"]) == (1.1, 0.85)

    def fit():  # the fake source returns one 4 GB variant with the budget it was given
        return client.get("/api/sources/hf/models/org/x").json()["variants"][0]["fit"]

    assert fit() == "fits"
    r = client.put("/api/settings/hardware", json={"memory_gb": 8, "memory_budget_gb": 4.2})
    assert r.status_code == 200 and r.json()["source"] == "manual"
    assert fit() == "too-large"
    client.put("/api/settings/hardware", json={"memory_gb": 8, "memory_budget_gb": 5})
    assert fit() == "tight"

    assert client.delete("/api/settings/hardware").json()["source"] == "config"
    assert fit() == "fits"


def test_memory_budget_validation(client):
    bad = client.put("/api/settings/hardware", json={"memory_gb": 16, "memory_budget_gb": 32})
    assert bad.status_code == 422 and "larger than" in bad.json()["detail"]
    assert client.put("/api/settings/hardware",
                      json={"memory_gb": 0, "memory_budget_gb": 0}).status_code == 422
