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
        assert kw["author"] == "org"
        if "filter" in kw:  # no repository here declares a base model
            return []
        assert kw["search"] in ("M-MLX", "M-big")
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


class SearchHub:
    """Stands in for HfApi in a search: one result list per format tag, and file sizes."""

    rows = {  # repo, downloads, size of its one MLX variant in GB
        "mlx": [("org/A-MLX-4bit", 50, 20), ("org/A-MLX-8bit", 40, 60), ("org/C-MLX", 5, 30)],
        "gguf": [("org/B-GGUF", 45, None), ("org/A-MLX-4bit", 50, 20)],
    }
    gguf_files = {"org/B-GGUF": [("b-Q4_K_M.gguf", 18), ("b-Q8_0.gguf", 35),
                                 ("mmproj-b.gguf", 1)]}

    def __init__(self):
        self.calls: list[dict] = []
        self.infos: list[str] = []

    def list_models(self, **kw):
        self.calls.append(kw)
        tag = kw.get("filter") or "mlx"
        out = [SimpleNamespace(id=r, downloads=d, likes=0, tags=[tag])
               for r, d, _ in self.rows[tag]]
        if kw.get("sort") == "downloads":
            out.sort(key=lambda m: -m.downloads)
        return out

    def model_info(self, repo, revision=None, files_metadata=False):
        self.infos.append(repo)
        if repo in self.gguf_files:
            files, tags = self.gguf_files[repo], ["gguf"]
        else:
            size = next(s for rows in self.rows.values() for r, _, s in rows if r == repo)
            files, tags = [("model.safetensors", size)], ["mlx"]
        return SimpleNamespace(
            id=repo, sha="a" * 40, tags=tags,
            siblings=[SimpleNamespace(rfilename=f, size=s * GB, lfs=None) for f, s in files])


def _search_source() -> HuggingFaceSource:
    src = HuggingFaceSource()
    src.api = SearchHub()
    return src


def test_search_with_several_formats_runs_one_search_per_format():
    src = _search_source()
    out = src.search("a", ["mlx", "gguf"], "downloads", 30)
    assert sorted(c["filter"] for c in src.api.calls) == ["gguf", "mlx"]
    # Merged by the sort key, each repository once, then folded into families.
    assert [m.repo for m in out] == ["org/A-MLX-4bit", "org/B-GGUF", "org/C-MLX"]
    assert out[0].members == ["org/A-MLX-4bit", "org/A-MLX-8bit"]
    assert src.api.infos == []  # no size limit: no per-repository lookups


def test_search_with_no_format_or_any_sends_no_filter():
    src = _search_source()
    src.search("", [], "best", 30)
    src.search("", ["any", "mlx"], "best", 30)
    src.search("", "any", "best", 30)
    src.search("", "gguf", "best", 30)  # one format on its own, as found-model matching asks
    assert [c.get("filter") for c in src.api.calls] == [None, None, None, "gguf"]


def test_size_limit_keeps_repos_with_a_variant_under_it():
    src = _search_source()
    out = src.search("a", ["mlx", "gguf"], "downloads", 30, max_gb=25)
    # A-MLX-8bit (60 GB) and C-MLX (30 GB) are over; B-GGUF's Q4_K_M plus projector is 19 GB.
    assert [m.repo for m in out] == ["org/A-MLX-4bit", "org/B-GGUF"]
    assert out[0].members == ["org/A-MLX-4bit"]
    assert (out[0].smallest_bytes, out[1].smallest_bytes) == (20 * GB, 19 * GB)


def test_size_limit_applies_before_the_cut_to_limit():
    # A-MLX-4bit (20 GB, most downloads) is over the limit; B-GGUF (19 GB) from the other
    # format's search must still be found when only one result is asked for.
    src = _search_source()
    out = src.search("a", ["mlx", "gguf"], "downloads", 1, max_gb=19.5)
    assert [m.repo for m in out] == ["org/B-GGUF"]


def test_size_limit_stops_looking_once_enough_rows_qualify():
    src = _search_source()
    out = src.search("a", ["mlx", "gguf"], "downloads", 1, max_gb=100)
    assert [m.repo for m in out] == ["org/A-MLX-4bit"]
    assert len(src.api.infos) < 4  # not every merged candidate is looked up


def test_a_variant_with_a_file_of_unknown_size_does_not_count():
    src = _search_source()
    real = src.api.model_info

    def info(repo, revision=None, files_metadata=False):
        out = real(repo, revision, files_metadata)
        if repo == "org/A-MLX-4bit":  # weights of unknown size beside a small known file
            out.siblings = [SimpleNamespace(rfilename="config.json", size=100, lfs=None),
                            SimpleNamespace(rfilename="model.safetensors", size=None, lfs=None)]
        return out

    src.api.model_info = info
    out = src.search("a", ["mlx"], "downloads", 30, max_gb=100)
    assert "org/A-MLX-4bit" not in [r for m in out for r in m.members]
    assert [m.repo for m in out] == ["org/A-MLX-8bit", "org/C-MLX"]


def test_size_limit_leaves_out_a_repo_whose_size_cannot_be_read():
    src = _search_source()

    def broken(repo, revision=None, files_metadata=False):
        raise RuntimeError("gated")

    src.api.model_info = broken
    assert src.search("a", ["mlx"], "downloads", 30, max_gb=100) == []


def test_search_endpoint_takes_several_formats_and_a_size_limit(client):
    r = client.get("/api/sources/hf/models",
                   params=[("q", "qwen"), ("format", "mlx"), ("format", "gguf"), ("max_gb", "40")])
    assert r.status_code == 200
    assert r.json()[0]["formats"] == ["mlx", "gguf"] and r.json()[0]["tags"] == ["max_gb=40.0"]
    assert client.get("/api/sources/hf/models").json()[0]["formats"] == ["any"]
    assert client.get("/api/sources/hf/models", params={"max_gb": "0"}).status_code == 422
    assert client.get("/api/sources/hf/models", params={"format": "exe"}).status_code == 422


def test_a_pinned_revision_and_a_repo_with_no_sibling_stay_single():
    src = _source()
    assert src.detail("org/M-big", None, 96).repos == ["org/M-big"]
    src.api.list_models = None  # a pinned revision is that repository alone: no family read
    assert src.detail("org/M-MLX-4bit", "a" * 40, 96).repos == ["org/M-MLX-4bit"]


class AdapterHub(FakeHub):
    """Issue 176: the repository with no suffix holds only a LoRA adapter."""

    sizes = {"org/M-MLX": 0, "org/M-MLX-4bit": 20, "org/M-MLX-8bit": 40}

    def model_info(self, repo, revision=None, files_metadata=False):
        info = super().model_info(repo, revision, files_metadata)
        if repo == "org/M-MLX":
            info.siblings = [SimpleNamespace(rfilename=f, size=s, lfs=None) for f, s in
                             [("adapter_config.json", 1_000), ("adapters.safetensors", 2_628_104)]]
        return info


def test_an_adapter_only_repo_is_not_a_variant_of_its_family():
    src = HuggingFaceSource()
    src.api = AdapterHub()
    d = src.detail("org/M-MLX-4bit", None, 96)
    assert [(v.repo, v.quantization) for v in d.variants] == [
        ("org/M-MLX-4bit", "4bit"), ("org/M-MLX-8bit", "8bit")]
    assert d.repos == ["org/M-MLX-4bit", "org/M-MLX-8bit"] == d.summary.members
    assert d.best_fit == "org/M-MLX-8bit#default"


def test_an_adapter_only_repo_opened_on_its_own_has_no_variant():
    src = HuggingFaceSource()
    src.api = AdapterHub()
    d = src.detail("org/M-MLX", None, 96)
    assert d.variants == [] and d.best_fit is None and d.repos == ["org/M-MLX"]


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
