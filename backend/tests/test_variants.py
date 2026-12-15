from modelharbor.sources.variants import (
    RepoFile,
    detect_format,
    fit,
    gguf_quant,
    group_variants,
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
