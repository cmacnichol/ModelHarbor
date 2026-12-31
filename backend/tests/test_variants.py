from modelharbor.sources.variants import (
    RepoFile,
    detect_format,
    fit,
    folder_quant,
    gguf_quant,
    group_variants,
    is_draft,
    is_split_main,
    is_table,
    lacking_last_part,
    least_bytes,
    mlx_quant,
)


def test_gguf_quant_tokens():
    assert gguf_quant("Example-70B-v1.5.Q5_K_M.gguf") == "Q5_K_M"
    assert gguf_quant("model-IQ3_XXS.gguf") == "IQ3_XXS"
    assert gguf_quant("Q2_0/Example-27B-00001-of-00002.gguf") == "Q2_0"
    assert gguf_quant("model-BF16.gguf") == "BF16"
    assert gguf_quant("Qwen3-8B.gguf") is None


def test_mlx_quant_from_repo_name():
    assert mlx_quant("mlx-community/Qwen3-8B-4bit") == "4bit"
    assert mlx_quant("example/Large-122B-MLX-4bit") == "4bit"
    assert mlx_quant("mlx-community/Model-bf16") == "bf16"
    assert mlx_quant("example/Large-35B-DFlash2") is None


def test_mlx_quant_keeps_the_bit_width_beside_a_method():
    assert mlx_quant("mlx-community/Model-it-qat-4bit-DWQ") == "4bit-dwq"
    assert mlx_quant("org/Model-8B-4bit-DWQ-053125") == "4bit-dwq"
    assert mlx_quant("org/Model-4-bit-dwq") == "4bit-dwq"
    assert mlx_quant("org/Model-DWQ") == "dwq"           # a method alone is still a label
    assert mlx_quant("org/Model-mxfp4") == "mxfp4"
    # Only the trailing run of markers is the label; an earlier, separate marker is not.
    assert mlx_quant("org/Model-bf16-distill-8bit") == "8bit"


def test_family_members_share_a_label_only_when_the_quantization_is_the_same():
    from modelharbor.sources.variants import family
    repos = ["org/M-MLX-4bit", "org/M-MLX-4bit-DWQ", "org/M-MLX-6bit", "org/M-MLX-8bit",
             "org/M-MLX-bf16", "org/M-MLX-mxfp4"]
    assert {family(r) for r in repos} == {"org/M-MLX"}
    labels = [mlx_quant(r) for r in repos]
    assert labels == ["4bit", "4bit-dwq", "6bit", "8bit", "bf16", "mxfp4"]
    assert len(set(labels)) == len(labels)
    assert mlx_quant("org/M-MLX-4-bit") == mlx_quant("org/M-MLX-4bit")  # same quantization


def test_suggested_alias_keeps_the_bit_width():
    from modelharbor.catalog.registry import suggest_alias
    repo = "mlx-community/Model-it-qat-4bit-DWQ"
    [v] = group_variants(repo, [RepoFile("model.safetensors", 1)], ["mlx"])
    assert v.quantization == "4bit-dwq"
    assert suggest_alias(repo, v.quantization) == "model-it-qat-4bit-dwq"
    assert suggest_alias("org/Model-MLX", "4bit-dwq") == "model-mlx-4bit-dwq"


def test_upgrade_brings_stored_mlx_labels_up_to_date(tmp_path):
    from databases import database_url
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from modelharbor.catalog.models import Artifact
    from modelharbor.db import Base
    from modelharbor.tiers.upgrade import quantization_labels

    engine = create_engine(database_url(tmp_path))
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        current = Artifact(alias="a", repo="org/M-4bit-DWQ", format="mlx", quantization="dwq")
        s.add(current)
        s.flush()
        s.add_all([
            Artifact(alias="a", repo="org/M-4bit-DWQ", format="mlx", quantization="dwq",
                     superseded_by_id=current.id),
            Artifact(alias="b", repo="org/M-8bit", format="mlx", quantization="8bit"),
            Artifact(alias="c", repo="org/M-bf16-4bit", format="mlx", quantization="bf16"),
            Artifact(alias="g", repo="org/M-4bit-DWQ-GGUF", format="gguf", quantization="dwq"),
            Artifact(alias="l", source="local", repo="Folder-4bit-DWQ", format="mlx",
                     quantization="dwq"),
        ])
        s.flush()
        assert quantization_labels(s) == 2      # the current and the superseded artifact
        got = [(a.alias, a.quantization) for a in s.scalars(select(Artifact).order_by(Artifact.id))]
        assert got == [("a", "4bit-dwq"), ("a", "4bit-dwq"), ("b", "8bit"), ("c", "bf16"),
                       ("g", "dwq"), ("l", "dwq")]
        assert quantization_labels(s) == 0      # a second run changes nothing


def test_gguf_variants_group_shards_and_attach_projector():
    files = [
        RepoFile("README.md", 10),
        RepoFile("m-Q4_K_M.gguf", 40),
        RepoFile("Q8_0/m-Q8_0-00001-of-00002.gguf", 50),
        RepoFile("Q8_0/m-Q8_0-00002-of-00002.gguf", 30),
        RepoFile("mmproj-m-F16.gguf", 2),
    ]
    vs = group_variants("bartowski/m-GGUF", files)
    assert [v.key for v in vs] == ["Q4_K_M", "Q8_0"]
    q8 = vs[1]
    assert len(q8.files) == 2 and q8.total_bytes == 82
    assert q8.dependencies[0].path == "mmproj-m-F16.gguf"
    assert "mmproj-m-F16.gguf" in q8.include


def test_arm_q4_0_repacks_are_their_own_quantization():
    assert gguf_quant("m-Q4_0_4_4.gguf") == "Q4_0_4_4"
    assert gguf_quant("m-Q4_0_4_8.gguf") == "Q4_0_4_8"
    assert gguf_quant("m-q4_0_8_8.gguf") == "Q4_0_8_8"
    assert gguf_quant("Q4_0_8_8/m-Q4_0_8_8-00001-of-00002.gguf") == "Q4_0_8_8"
    assert gguf_quant("m-Q4_0.gguf") == "Q4_0"
    assert gguf_quant("m-Q4_0-00001-of-00002.gguf") == "Q4_0"


def test_arm_q4_0_files_are_separate_variants_with_one_file_each():
    # Issue 102: each of these is a whole model, never a shard of Q4_0.
    names = ["Q4_0", "Q4_0_4_4", "Q4_0_4_8", "Q4_0_8_8"]
    files = [RepoFile(f"SmolLM2-135M-Instruct-{n}.gguf", 90 + i) for i, n in enumerate(names)]
    vs = group_variants("bartowski/SmolLM2-135M-Instruct-GGUF", files)
    assert sorted(v.key for v in vs) == sorted(names)
    for v in vs:
        assert [f.path for f in v.files] == [f"SmolLM2-135M-Instruct-{v.key}.gguf"]
        assert v.quantization == v.key


def test_mlx_repo_is_one_variant_without_docs():
    files = [RepoFile("README.md", 1), RepoFile("model.safetensors", 100),
             RepoFile("config.json", 1), RepoFile(".gitattributes", 1)]
    [v] = group_variants("mlx-community/Qwen3-8B-4bit", files, ["mlx"])
    assert v.format == "mlx" and v.quantization == "4bit"
    assert {f.path for f in v.files} == {"model.safetensors", "config.json"}


def test_detect_format():
    assert detect_format("x/y", [RepoFile("a.safetensors")]) == "safetensors"
    assert detect_format("x/y", [RepoFile("a.gguf")]) == "gguf"
    assert detect_format("x/y", [RepoFile("a.safetensors")], ["mlx"]) == "mlx"


def test_fit_badges():
    assert fit(50 * 10**9, 96) == "fits"
    assert fit(80 * 10**9, 96) == "tight"
    assert fit(100 * 10**9, 96) == "too-large"


def test_best_fit_is_the_largest_variant_that_fits():
    from modelharbor.sources.variants import best_fit
    rows = [("Q4", 20, "fits"), ("Q6", 30, "fits"), ("Q8", 40, "tight"), ("F16", 80, "too-large")]
    assert best_fit(rows) == "Q6"
    assert best_fit([("F16", 80, "too-large")]) is None


def test_capabilities_from_metadata():
    from modelharbor.sources.variants import capabilities
    template = "{% if tools %}...{% endif %}<think>"
    assert capabilities("text-generation", [], template, False) == ["tools", "reasoning"]
    assert capabilities("image-text-to-text", [], "", False) == ["vision"]
    assert capabilities("text-generation", [], "", True) == ["vision"]
    assert capabilities("feature-extraction", [], "", False) == ["embedding"]
    assert capabilities("text-generation", ["conversational"], "plain", False) == []


def test_a_repo_with_adapter_files_only_has_no_variant():
    # Issue 176: mlx-community/Qwen3-0.6B holds a LoRA adapter, not the model.
    mlx_lm = [RepoFile("README.md", 1), RepoFile("adapter_config.json", 1_000),
              RepoFile("adapters.safetensors", 2_628_104)]
    assert group_variants("mlx-community/Qwen3-0.6B", mlx_lm, ["mlx"]) == []
    peft = [RepoFile("adapter_config.json", 1), RepoFile("adapter_model.safetensors", 9),
            RepoFile("adapter_model.bin", 9)]
    assert group_variants("org/Model-lora", peft) == []


def test_a_repo_with_no_weight_files_has_no_variant():
    files = [RepoFile("README.md", 1), RepoFile("config.json", 1), RepoFile("tokenizer.json", 1)]
    assert group_variants("mlx-community/Model-4bit", files, ["mlx"]) == []
    assert group_variants("org/Model", files) == []


def test_a_model_with_an_adapter_beside_it_is_still_one_variant():
    files = [RepoFile("model.safetensors", 100), RepoFile("config.json", 1),
             RepoFile("adapters.safetensors", 2)]
    [v] = group_variants("mlx-community/Model-4bit", files, ["mlx"])
    assert {f.path for f in v.files} == {"model.safetensors", "config.json",
                                         "adapters.safetensors"}


# ---------------------------------------------------------------- issue 249: build folders

def _build(folder: str, shards: int, size: int) -> list[RepoFile]:
    return [RepoFile(f"{folder}/config.json", 1),
            RepoFile(f"{folder}/tokenizer-compat/tokenizer.json", 1),
            *(RepoFile(f"{folder}/model-{i:05d}-of-{shards:05d}.safetensors", size)
              for i in range(1, shards + 1))]


def _mtp(folder: str, size: int) -> list[RepoFile]:
    return [RepoFile(f"{folder}/config.json", 1), RepoFile(f"{folder}/model.safetensors", size)]


def _mlx_builds() -> list[RepoFile]:
    """The shape of a repository with one MLX build per folder and a drafter beside each."""
    return [RepoFile("README.md", 9), RepoFile(".gitattributes", 1),
            RepoFile("assets/banner.svg", 5), RepoFile("gguf-metrics.csv", 3),
            *_build("mlx-8bit", 3, 200), *_mtp("mlx-8bit-mtp", 30),
            *_build("mlx-6bit", 3, 150), *_mtp("mlx-6bit-mtp", 20),
            *_build("mlx-4bit", 3, 100), *_mtp("mlx-4bit-mtp", 10)]


def test_folder_quant_reads_a_build_folder_name():
    assert folder_quant("mlx-8bit") == "8bit"
    assert folder_quant("mlx-4bit-dwq") == "4bit-dwq"
    assert folder_quant("fp8") == "fp8"
    assert folder_quant("BF16") == "bf16"
    for name in ("assets", "tokenizer-compat", "onnx", "openvino", "unet", "2_Dense",
                 "checkpoint-500"):
        assert folder_quant(name) is None


def test_a_repo_with_one_mlx_build_per_folder_has_one_variant_per_build():
    vs = group_variants("org/Model-35B-MLX", _mlx_builds(), ["mlx"])
    assert [(v.key, v.quantization, v.format) for v in vs] == [
        ("mlx-4bit", "4bit", "mlx"), ("mlx-6bit", "6bit", "mlx"), ("mlx-8bit", "8bit", "mlx")]
    eight = vs[2]
    assert all(f.path.startswith("mlx-8bit/") for f in eight.files)
    assert "mlx-8bit/tokenizer-compat/tokenizer.json" in eight.include
    # The root holds no weights, so its loose files belong to no variant.
    assert not any(f.path in ("gguf-metrics.csv", "assets/banner.svg")
                   for v in vs for f in (*v.files, *v.dependencies))
    assert len({v.key for v in vs}) == 3


def test_an_mtp_folder_is_a_dependency_of_its_build_not_a_variant():
    vs = {v.key: v for v in group_variants("org/Model-35B-MLX", _mlx_builds(), ["mlx"])}
    assert not any(k.endswith("-mtp") for k in vs)
    eight = vs["mlx-8bit"]
    assert sorted(f.path for f in eight.dependencies) == [
        "mlx-8bit-mtp/config.json", "mlx-8bit-mtp/model.safetensors"]
    assert eight.total_bytes == 3 * 200 + 2 + 30 + 1
    # The include names the build and its drafter, and nothing of another build.
    assert all(p.startswith(("mlx-8bit/", "mlx-8bit-mtp/")) for p in eight.include)
    assert "mlx-8bit-mtp/model.safetensors" in eight.include


def test_root_weights_beside_a_build_folder_are_two_variants():
    files = [RepoFile("README.md", 9), RepoFile("config.json", 1),
             RepoFile("model-00001-of-00002.safetensors", 400),
             RepoFile("model-00002-of-00002.safetensors", 400),
             RepoFile("assets/banner.svg", 5), RepoFile("tokenizer-compat/vocab.json", 2),
             RepoFile("fp8/config.json", 1), RepoFile("fp8/model-00001-of-00001.safetensors", 300)]
    vs = group_variants("org/Model-35B", files, ["safetensors"])
    assert [(v.key, v.quantization) for v in vs] == [("fp8", "fp8"), ("default", None)]
    fp8, root = vs
    assert sorted(f.path for f in fp8.files) == [
        "fp8/config.json", "fp8/model-00001-of-00001.safetensors"]
    # Folders that hold no build stay with the root.
    assert sorted(f.path for f in root.files) == [
        "assets/banner.svg", "config.json", "model-00001-of-00002.safetensors",
        "model-00002-of-00002.safetensors", "tokenizer-compat/vocab.json"]
    assert fp8.total_bytes == 301 and root.total_bytes == 808


def test_the_root_variant_takes_its_label_from_the_repo_name():
    files = [RepoFile("model.safetensors", 400), RepoFile("fp8/model.safetensors", 300)]
    vs = {v.key: v for v in group_variants("org/Model-35B-bf16", files, ["safetensors"])}
    assert vs["default"].quantization == "bf16" and vs["fp8"].quantization == "fp8"


def test_a_repo_with_weights_in_one_place_is_unchanged():
    # One build folder and nothing else that holds weights: the whole repository, as before.
    files = [RepoFile("README.md", 9), RepoFile("notes.csv", 2),
             *_build("mlx-8bit", 2, 100), *_mtp("mlx-8bit-mtp", 10)]
    [v] = group_variants("org/Model-MLX", files, ["mlx"])
    assert (v.key, v.quantization) == ("default", None)
    assert sorted(f.path for f in v.files) == sorted(
        f.path for f in files if f.path != "README.md")
    assert v.dependencies == []


def test_folders_that_are_not_builds_never_split_a_repo():
    # Components of one model (a pipeline's parts, a sentence-transformers Dense layer, an
    # ONNX export) are not builds: their folder names carry no quantization.
    files = [RepoFile("config.json", 1), RepoFile("model.safetensors", 100),
             RepoFile("2_Dense/model.safetensors", 5), RepoFile("onnx/model.onnx", 90),
             RepoFile("unet/diffusion_pytorch_model.safetensors", 50)]
    [v] = group_variants("org/Embedder", files, ["safetensors"])
    assert v.key == "default" and len(v.files) == 5


def test_build_folders_with_the_same_label_keep_distinct_labels():
    files = [RepoFile("a-8bit/model.safetensors", 10), RepoFile("b-8bit/model.safetensors", 20)]
    vs = group_variants("org/Model-MLX", files, ["mlx"])
    assert [v.key for v in vs] == ["a-8bit", "b-8bit"]
    assert [v.quantization for v in vs] == ["a-8bit", "b-8bit"]  # neither takes the bare label


def test_a_build_folder_holding_only_an_adapter_is_not_a_variant():
    files = [RepoFile("model.safetensors", 100), RepoFile("fp8/adapter_model.safetensors", 5)]
    [v] = group_variants("org/Model", files, ["safetensors"])
    assert v.key == "default" and len(v.files) == 2


def test_gguf_quant_reads_bits_per_weight():
    assert gguf_quant("Model-RCO-Imatrix-4.5bpw.gguf") == "4.5bpw"
    assert gguf_quant("Model-RCO-Imatrix-2.75bpw.gguf") == "2.75bpw"
    assert gguf_quant("Model-3.0BPW.gguf") == "3.0bpw"
    assert gguf_quant("Model-4bpw-00001-of-00002.gguf") == "4bpw"
    assert gguf_quant("Model-35B.gguf") is None


def test_bits_per_weight_gguf_files_are_separate_variants():
    sizes = {"2.75": 35, "3.0": 36, "3.5": 38, "4.0": 40, "4.5": 42}
    files = [RepoFile(f"Model-RCO-Imatrix-{b}bpw.gguf", n) for b, n in sizes.items()]
    files += [RepoFile(f"allocations/Model-RCO-Imatrix-{b}bpw.allocation.txt", 1) for b in sizes]
    files.append(RepoFile("mmproj-Model-BF16.gguf", 1))
    vs = group_variants("org/Model-RCO-Imatrix-GGUF", files, ["gguf"])
    assert [v.key for v in vs] == [f"{b}bpw" for b in sizes]
    assert all(len(v.files) == 1 and v.quantization == v.key for v in vs)
    assert "unknown" not in {v.key for v in vs}


# ------------------------------------------------------------------ companion tables (257)
def _gb(n: float) -> int:
    return int(n * 1e9)


def test_a_companion_table_is_named_by_a_delimited_marker():
    assert is_table("Model-ngram-BF16.gguf") and is_table("engram/Model-ENGRAM-Q8_0.gguf")
    assert is_table("model.ngram.Q8_0.gguf")
    assert not is_table("Model-Q8_0.gguf") and not is_table("engram/Model-Q8_0-main.gguf")
    assert not is_table("Kilngram-Q8_0.gguf") and not is_table("Model-ngrams-Q8_0.gguf")
    assert not is_table("Model-ngram-Q8_0.bin")


def test_a_split_main_is_named_by_its_suffix():
    assert is_split_main("Model-Q8_0-main.gguf")
    assert is_split_main("Model-Q8_0-main-00001-of-00002.gguf")
    assert not is_split_main("Model-main-Q8_0.gguf") and not is_split_main("Maintain-Q8_0.gguf")


def test_tables_beside_complete_builds_are_not_listed():
    """The shape of a repository of single-file builds with n-gram tables (issue 257)."""
    head = "Model-35B-RCO-Imatrix"
    files = [RepoFile(f"{head}-{b}bpw.gguf", _gb(s))
             for b, s in (("3.5", 15), ("4.0", 17), ("4.5", 19), ("5.0", 22), ("6.0", 26))]
    files += [RepoFile("Model-35B-ngram-BF16.gguf", _gb(40.96)),
              RepoFile("Model-35B-ngram-Q8_0.gguf", _gb(21.76)),
              RepoFile("mmproj-Model-35B-F16.gguf", _gb(0.9)), RepoFile("README.md", 100)]
    variants = group_variants("org/Model-35B-RCO-Imatrix-GGUF", files)
    assert [v.key for v in variants] == ["3.5bpw", "4.0bpw", "4.5bpw", "5.0bpw", "6.0bpw"]
    for v in variants:
        assert len(v.files) == 1 and v.tables == [] and v.suggested_table is None
        assert [d.path for d in v.dependencies] == ["mmproj-Model-35B-F16.gguf"]


def _split_repo() -> list[RepoFile]:
    mains = [("Q3_K_M", 17), ("IQ4_XS", 19), ("Q4_K_M", 21), ("Q5_K_M", 25), ("Q6_K", 29),
             ("Q8_0", 38.23), ("RCO-Imatrix-4.5bpw", 20)]
    tables = [("BF16", 40.96), ("IQ4_NL", 11), ("Q4_0", 11.5), ("Q5_0", 14), ("Q5_1", 15),
              ("Q8_0", 21.76)]
    return ([RepoFile(f"Model-35B-{q}-main.gguf", _gb(s)) for q, s in mains]
            + [RepoFile(f"engram/Model-35B-engram-{q}.gguf", _gb(s)) for q, s in tables])


def test_each_main_of_a_split_repo_is_a_variant_offered_every_table():
    variants = group_variants("org/Model-35B-Split-GGUF", _split_repo())
    assert [v.key for v in variants] == [
        "Q3_K_M", "IQ4_XS", "4.5bpw", "Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0"]
    for v in variants:
        assert v.quantization == v.key
        assert len(v.files) == 1 and v.files[0].path.endswith("-main.gguf")  # never merged
        assert v.dependencies == [] and len(v.tables) == 6
        assert [t.path for t in v.tables][0] == "engram/Model-35B-engram-IQ4_NL.gguf"
        assert v.include == [v.files[0].path]              # no table until one is chosen
    q8 = next(v for v in variants if v.key == "Q8_0")
    assert q8.total_bytes == _gb(38.23)
    assert q8.suggested_table.path == "engram/Model-35B-engram-Q8_0.gguf"   # its own
    q6 = next(v for v in variants if v.key == "Q6_K")
    assert q6.suggested_table.path == "engram/Model-35B-engram-IQ4_NL.gguf"  # the smallest
    assert least_bytes(q6) == _gb(29) + _gb(11)


def test_a_split_build_beside_a_complete_one_of_its_quantization_keeps_its_own_name():
    files = [RepoFile("m-Q8_0.gguf", 900), RepoFile("m-Q8_0-main.gguf", 500),
             RepoFile("m-Q4_K_M-main.gguf", 300), RepoFile("m-ngram-Q8_0.gguf", 200),
             RepoFile("mmproj-m-F16.gguf", 10)]
    by_key = {v.key: v for v in group_variants("org/m-GGUF", files)}
    assert sorted(by_key) == ["Q4_K_M", "Q8_0", "Q8_0-main"]
    assert by_key["Q8_0"].tables == [] and by_key["Q8_0-main"].quantization == "Q8_0-main"
    assert [t.path for t in by_key["Q8_0-main"].tables] == ["m-ngram-Q8_0.gguf"]
    assert [d.path for d in by_key["Q4_K_M"].dependencies] == ["mmproj-m-F16.gguf"]


def test_a_split_build_in_a_repo_without_tables_offers_none():
    v, = group_variants("org/m-GGUF", [RepoFile("m-Q8_0-main.gguf", 500)])
    assert (v.key, v.tables, v.suggested_table) == ("Q8_0", [], None)


# ------------------------------------------------------------------ Qwen4 layouts (issue 376)
def test_the_longer_k_labels_are_quantizations_of_their_own():
    for q in ("Q4_K_P", "Q3_K_XXS", "Q3_K_XS", "Q3_K_XXL", "Q3_K_XL", "Q4_K_M", "Q4_K"):
        assert gguf_quant(f"Model-35B-{q}.gguf") == q
        assert gguf_quant(f"Model-35B-{q}-00001-of-00002.gguf") == q
    assert gguf_quant("Model-Q4_K_Plus.gguf") == "Q4_K"
    files = [RepoFile("m-Q4_K.gguf", 4), RepoFile("m-Q4_K_P.gguf", 5)]
    assert [(v.key, len(v.files)) for v in group_variants("org/m-GGUF", files)] == [
        ("Q4_K", 1), ("Q4_K_P", 1)]


def test_only_a_set_without_its_last_part_and_no_other_lacks_the_last_part():
    def part(n: int, of: int, q: str = "Q8_0") -> str:
        return f"{q}/m-{q}-{n:05}-of-{of:05}.gguf"
    assert lacking_last_part([part(1, 2)]) == {part(1, 2)}
    assert lacking_last_part([part(1, 3), part(2, 3)]) == {part(1, 3), part(2, 3)}
    for complete_or_broken in ([part(1, 1)], [part(1, 2), part(2, 2)], [part(1, 3)],
                               [part(2, 3), part(3, 3)], [part(2, 2)], ["m-Q8_0.gguf"], []):
        assert lacking_last_part(complete_or_broken) == set()
    # Each set is judged by itself.
    assert lacking_last_part([part(1, 2), part(1, 2, "Q4_0"), part(2, 2, "Q4_0")]) == {part(1, 2)}


def _numbered_repo() -> list[RepoFile]:
    """Every build is part 1 of 2; part 2 is the table, kept once for all of them."""
    builds = [("IQ2_S", 13.4), ("Q3_K_XXS", 14.5), ("Q3_K", 16.6), ("Q4_K_S", 20.9)]
    return ([RepoFile(f"Model-35B-RCO-{q}-00001-of-00002.gguf", _gb(s)) for q, s in builds]
            + [RepoFile("ngram/Model-35B-ngram-BF16.gguf", _gb(40.96)),
               RepoFile("ngram/Model-35B-ngram-Q8_0.gguf", _gb(21.76)),
               RepoFile("mmproj-Model-35B-BF16.gguf", _gb(0.9))])


def test_a_numbered_set_whose_last_part_is_the_shared_table_is_a_split_build():
    variants = group_variants("org/Model-35B-RCO-GGUF", _numbered_repo())
    assert [v.key for v in variants] == ["IQ2_S", "Q3_K_XXS", "Q3_K", "Q4_K_S"]
    for v in variants:
        assert v.quantization == v.key and len(v.files) == 1
        assert [t.path for t in v.tables] == ["ngram/Model-35B-ngram-Q8_0.gguf",
                                              "ngram/Model-35B-ngram-BF16.gguf"]
        assert v.suggested_table.path == "ngram/Model-35B-ngram-Q8_0.gguf"
        assert not any("ngram" in p for p in v.include)


def test_a_complete_numbered_set_beside_tables_takes_none():
    files = [RepoFile("Q8_0/m-Q8_0-00001-of-00002.gguf", 38), RepoFile("m-ngram-Q8_0.gguf", 21),
             RepoFile("Q8_0/m-Q8_0-00002-of-00002.gguf", 21)]
    v, = group_variants("org/m-GGUF", files)
    assert (v.key, len(v.files), v.tables) == ("Q8_0", 2, [])


def test_an_unfinished_numbered_set_in_a_repo_without_tables_is_no_split_build():
    v, = group_variants("org/m-GGUF", [RepoFile("m-Q8_0-00001-of-00002.gguf", 38)])
    assert (v.key, v.tables) == ("Q8_0", [])


def test_a_draft_is_named_by_its_first_word():
    assert is_draft("MTP/mtp-Model-Q8_0.gguf") and is_draft("dflash-Model-Q4_K_M.gguf")
    assert is_draft("DFlash2-Model-Q8_0.gguf")
    assert not is_draft("Model-MTP-Q4_K_M.gguf") and not is_draft("MTP/Model-Q8_0.gguf")
    assert not is_draft("mtpish-Q8_0.gguf") and not is_draft("mtp-Model.safetensors")


def test_drafts_beside_a_model_are_neither_variants_nor_part_of_one():
    drafts = [RepoFile(f"MTP/{n}.gguf", 2) for n in
              ("mtp-m-Q4_K", "mtp-m-Q8_0", "dflash-m-Q8_0")]
    model = [RepoFile("Q8_0/m-Q8_0-00001-of-00002.gguf", 38),
             RepoFile("Q8_0/m-Q8_0-00002-of-00002.gguf", 21)]
    v, = group_variants("org/m-GGUF", drafts + model)
    assert v.key == "Q8_0" and v.files == model
    # A repository of drafts only is the place to get one.
    alone = group_variants("org/m-MTP-GGUF", drafts[:2])
    assert sorted(x.key for x in alone) == ["Q4_K", "Q8_0"]


def _separate(repo, *paths, tags=None):
    return {v.key: v.separate_files
            for v in group_variants(repo, [RepoFile(p, 1) for p in paths], tags)}


def test_several_models_of_one_quantization_are_counted_and_stay_one_variant():
    paths = ["a/one-F16.gguf", "b/two-F16.gguf", "b/two-Q8_0.gguf",
             "c/three-F16-00001-of-00002.gguf", "c/three-F16-00002-of-00002.gguf"]
    assert _separate("org/pack-GGUF", *paths) == {"F16": 3, "Q8_0": 0}   # a set counts once


def test_one_model_file_with_its_shards_projector_and_drafts_is_not_several():
    assert _separate("org/m-GGUF", "Q8_0/m-Q8_0-00001-of-00002.gguf",
                     "Q8_0/m-Q8_0-00002-of-00002.gguf", "mmproj-m-F16.gguf",
                     "mmproj-m-Q8_0.gguf", "mtp-m-Q8_0.gguf") == {"Q8_0": 0}


def test_a_split_build_is_not_several_model_files():
    assert _separate("org/m-GGUF", "m-Q8_0-main.gguf", "m-ngram-Q8_0.gguf",
                     "m-ngram-BF16.gguf") == {"Q8_0": 0}


def test_ggml_files_of_several_sizes_are_counted():
    assert _separate("org/whisper", "ggml-tiny.bin", "ggml-base.bin",
                     "ggml-base-encoder.mlmodelc.zip") == {"default": 2}


def test_a_config_at_the_top_of_another_format_says_it_is_one_model():
    assert _separate("org/m", "config.json", "model.safetensors", "onnx/model.onnx",
                     "training_args.bin") == {"default": 0}
    assert _separate("org/image", "model_index.json", "unet/config.json",
                     "unet/model.safetensors", "vae/model.safetensors") == {"default": 0}
    assert _separate("org/m-mlx", "mlx-4bit/config.json", "mlx-4bit/a.safetensors",
                     "mlx-4bit/b.safetensors", "mlx-8bit/a.safetensors",
                     "mlx-8bit/b.safetensors") == {"mlx-4bit": 0, "mlx-8bit": 2}


def test_a_config_in_one_of_several_folders_does_not_speak_for_the_others():
    assert _separate("org/pack", "one/config.json", "one/model.safetensors",
                     "two/model.safetensors") == {"default": 2}


def test_numbered_safetensors_and_an_adapter_are_not_several():
    assert _separate("org/m", "model-00001-of-00002.safetensors",
                     "model-00002-of-00002.safetensors", "adapter_model.bin") == {"default": 0}
