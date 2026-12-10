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
