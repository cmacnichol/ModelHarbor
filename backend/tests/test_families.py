"""Model families across formats (issue 250): repositories of one author that declare the
same base model are one family, whichever of them is opened."""

from types import SimpleNamespace

from modelharbor.sources.base import ModelSummary
from modelharbor.sources.huggingface import (
    MAX_SIBLINGS,
    HuggingFaceSource,
    family_of,
    group_families,
)

GB = 10**9
BASE = "org/M-Chiseled"
QUANTIZED = [f"base_model:{BASE}", f"base_model:quantized:{BASE}"]


def test_a_declared_base_of_the_same_author_names_the_family():
    assert family_of("org/M-Chiseled-GGUF", QUANTIZED) == BASE
    assert family_of("org/Renamed-MLX", QUANTIZED) == BASE
    assert family_of("org/M-Chiseled-GGUF", [f"base_model:quantized:{BASE}-bf16"]) == BASE
    # Nothing declared: the name decides, as before.
    assert family_of("org/M-Chiseled-NVFP4", []) == BASE
    assert family_of("org/M-Chiseled-GGUF", ["gguf"]) == "org/M-Chiseled-GGUF"


def test_another_author_or_another_relation_never_names_the_family():
    assert family_of("else/M-Chiseled-GGUF", QUANTIZED) == "else/M-Chiseled-GGUF"
    for relation in ("finetune", "adapter", "merge"):
        tags = [f"base_model:{BASE}", f"base_model:{relation}:{BASE}"]
        assert family_of("org/M-Chiseled-Tuned", tags) == "org/M-Chiseled-Tuned"
    # The base's own base, by another author, is not its family.
    assert family_of(BASE, ["base_model:finetune:up/M", "base_model:quantized:up/M"]) == BASE


def test_search_folds_every_format_into_one_entry():
    rows = [
        ModelSummary(repo=BASE, downloads=10, formats=["safetensors"],
                     tags=["base_model:finetune:up/M"]),
        ModelSummary(repo="org/M-Chiseled-GGUF", downloads=5, formats=["gguf"], tags=QUANTIZED),
        ModelSummary(repo="org/Small-Chiseled", downloads=1),
        ModelSummary(repo="org/M-Chiseled-MLX", downloads=2, formats=["mlx"], tags=QUANTIZED),
        ModelSummary(repo="org/M-Chiseled-NVFP4", downloads=1, formats=["safetensors"]),
        ModelSummary(repo="else/M-Chiseled-GGUF", downloads=1, formats=["gguf"], tags=QUANTIZED),
        ModelSummary(repo="org/M-Chiseled-Tuned", tags=[f"base_model:finetune:{BASE}"]),
    ]
    out = group_families(rows)
    assert [m.repo for m in out] == [BASE, "org/Small-Chiseled", "else/M-Chiseled-GGUF",
                                     "org/M-Chiseled-Tuned"]
    head = out[0]
    assert head.family == BASE and head.downloads == 18
    assert head.members == [BASE, "org/M-Chiseled-GGUF", "org/M-Chiseled-MLX",
                            "org/M-Chiseled-NVFP4"]
    assert head.formats == ["gguf", "mlx", "safetensors"]
    assert head.quantizations == ["nvfp4"]


def test_search_folds_siblings_when_the_base_is_not_among_the_results():
    rows = [ModelSummary(repo="org/M-Chiseled-GGUF", tags=QUANTIZED),
            ModelSummary(repo="org/M-Chiseled-MLX", tags=QUANTIZED)]
    [head] = group_families(rows)
    assert head.family == BASE and len(head.members) == 2


class FormatHub:
    """Stands in for HfApi: one model published as a repository per format, beside the
    same author's unrelated repositories and a fine-tune."""

    repos = {
        BASE: ["safetensors", "base_model:finetune:up/M"],
        "org/M-Chiseled-NVFP4": ["safetensors", *QUANTIZED],
        "org/M-Chiseled-GGUF": ["gguf", *QUANTIZED],
        "org/M-Chiseled-MLX": ["mlx", *QUANTIZED],
        "org/Renamed-GGUF": ["gguf", *QUANTIZED],                 # found by its tag only
        "org/M-Chiseled-Tuned": ["safetensors", f"base_model:finetune:{BASE}"],
        "org/Small-Chiseled": ["safetensors"],
        "org/Small-Chiseled-GGUF": ["gguf", "base_model:quantized:org/Small-Chiseled"],
        "org/M-Chiseled-Tuned-GGUF": ["gguf", "base_model:quantized:org/M-Chiseled-Tuned"],
    }
    broken: set[str] = set()

    def __init__(self):
        self.lists: list[dict] = []

    def list_models(self, **kw):
        self.lists.append(kw)
        assert kw["author"] == "org"
        if "filter" in kw:
            tag = kw["filter"]
            return [SimpleNamespace(id=r, tags=t) for r, t in self.repos.items() if tag in t]
        return [SimpleNamespace(id=r, tags=t) for r, t in self.repos.items()
                if kw["search"].lower() in r.lower()]

    def model_info(self, repo, revision=None, files_metadata=False):
        if repo in self.broken:
            raise RuntimeError("gated")
        tags = self.repos[repo]
        name = "model.Q4_K_M.gguf" if "gguf" in tags else "model.safetensors"
        return SimpleNamespace(
            id=repo, sha="a" * 40, tags=tags, card_data=None, pipeline_tag="text-generation",
            siblings=[SimpleNamespace(rfilename=name, size=GB, lfs=None)])


FAMILY = {BASE, "org/M-Chiseled-NVFP4", "org/M-Chiseled-GGUF", "org/M-Chiseled-MLX",
          "org/Renamed-GGUF"}


def _source(hub=None) -> HuggingFaceSource:
    src = HuggingFaceSource()
    src.api = hub or FormatHub()
    return src


def test_the_page_is_the_same_family_whichever_member_is_opened():
    for opened in sorted(FAMILY):
        d = _source().detail(opened, None, 96)
        assert d.repos[0] == opened == d.summary.repo
        assert set(d.repos) == FAMILY == set(d.summary.members), opened
        assert d.summary.family == BASE
        assert {v.repo for v in d.variants} == FAMILY


def test_finding_the_family_costs_two_list_requests():
    hub = FormatHub()
    _source(hub).detail("org/M-Chiseled-GGUF", None, 96)
    assert len(hub.lists) == 2
    assert {kw.get("filter") for kw in hub.lists} == {None, f"base_model:quantized:{BASE}"}


def test_variant_ids_stay_unique_when_two_repositories_hold_the_same_quantization():
    d = _source().detail(BASE, None, 96)
    q4 = [v for v in d.variants if v.quantization == "Q4_K_M"]
    assert {v.repo for v in q4} == {"org/M-Chiseled-GGUF", "org/Renamed-GGUF"}
    assert len({v.id for v in d.variants}) == len(d.variants) == 5
    assert {v.id for v in q4} == {"org/M-Chiseled-GGUF#Q4_K_M", "org/Renamed-GGUF#Q4_K_M"}


def test_a_fine_tune_and_unrelated_repositories_keep_their_own_families():
    assert _source().detail("org/Small-Chiseled", None, 96).repos == [
        "org/Small-Chiseled", "org/Small-Chiseled-GGUF"]
    assert _source().detail("org/M-Chiseled-Tuned", None, 96).repos == [
        "org/M-Chiseled-Tuned", "org/M-Chiseled-Tuned-GGUF"]


def test_a_sibling_that_fails_to_load_is_left_out():
    hub = FormatHub()
    hub.broken = {"org/M-Chiseled-MLX"}
    assert set(_source(hub).detail(BASE, None, 96).repos) == FAMILY - {"org/M-Chiseled-MLX"}


class BigHub(FormatHub):
    repos = {BASE: ["safetensors"],
             **{f"org/M-Chiseled-v{i:02}-GGUF": ["gguf", *QUANTIZED] for i in range(20)}}


def test_past_the_cap_the_first_by_name_are_shown_and_the_opened_one_always():
    first = sorted(BigHub.repos)[:MAX_SIBLINGS + 1]
    assert set(_source(BigHub()).detail(BASE, None, 96).repos) == set(first)
    assert set(_source(BigHub()).detail(first[3], None, 96).repos) == set(first)
    last = "org/M-Chiseled-v19-GGUF"
    d = _source(BigHub()).detail(last, None, 96)
    assert d.repos[0] == last and set(d.repos) == {*first[:MAX_SIBLINGS], last}


def test_pinned_mixed_detail_reports_both_formats_and_counts_dependencies():
    class MixedHub(FormatHub):
        def model_info(self, repo, revision=None, files_metadata=False):
            info = super().model_info(repo, revision, files_metadata)
            info.siblings.extend([
                SimpleNamespace(rfilename="mmproj.gguf", size=GB, lfs=None),
                SimpleNamespace(rfilename="MLX/model.safetensors", size=GB, lfs=None),
            ])
            return info

    repo = "org/M-Chiseled-GGUF"
    detail = _source(MixedHub()).detail(repo, "a" * 40, 1.5)
    assert detail.repos == [repo]
    assert set(detail.summary.formats) >= {"mlx", "gguf"}
    assert [(v.id, v.total_bytes, v.fit) for v in detail.variants] == [
        (f"{repo}#MLX", GB, "fits"), (f"{repo}#Q4_K_M", 2 * GB, "too-large")]
    assert detail.best_fit == f"{repo}#MLX"
