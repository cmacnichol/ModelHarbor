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
