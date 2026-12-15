"""Layout recognition: a tier's file listing in, found models out. Pure; no filesystem."""

from __future__ import annotations

from modelharbor.agent.scan import recognise

GB = 10**9


def _found(listing, covered=frozenset()):
    return {(f.path, f.key): f for f in recognise(listing, covered)}


def test_the_library_layout_names_the_repository():
    found = _found([("hf/org/m-GGUF/m-Q4_K_M.gguf", 4 * GB), ("hf/org/m-GGUF/README.md", 10)])
    f = found[("hf/org/m-GGUF", "Q4_K_M")]
    assert (f.layout, f.repo, f.revision, f.format, f.quantization) == (
        "library", "org/m-GGUF", None, "gguf", "Q4_K_M")
    assert [(x.path, x.size) for x in f.files] == [("m-Q4_K_M.gguf", 4 * GB)]
    assert f.total_bytes == 4 * GB


def test_a_hugging_face_cache_snapshot_names_the_repository_and_commit():
    rev = "c" * 40
    base = f"models--mlx-community--Big-4bit/snapshots/{rev}"
    found = _found([(f"{base}/model.safetensors", 3 * GB), (f"{base}/config.json", 50),
                    ("models--mlx-community--Big-4bit/blobs/abc", 3 * GB),
                    ("models--mlx-community--Big-4bit/refs/main", 40)])
    assert list(found) == [(base, "default")]
    f = found[(base, "default")]
    assert (f.layout, f.repo, f.revision, f.format, f.quantization) == (
        "hf-cache", "mlx-community/Big-4bit", rev, "mlx", "4bit")
    assert sorted(x.path for x in f.files) == ["config.json", "model.safetensors"]


def test_an_owner_repo_folder_is_a_repository_hint():
    found = _found([("lmstudio-community/Small-GGUF/Small-Q8_0.gguf", GB)])
    f = found[("lmstudio-community/Small-GGUF", "Q8_0")]
    assert (f.layout, f.repo) == ("owner-repo", "lmstudio-community/Small-GGUF")


def test_a_loose_file_and_a_single_folder_have_no_repository():
    found = _found([("stray-Q4_0.gguf", GB), ("mine/tuned.safetensors", GB)])
    assert (found[("", "Q4_0")].layout, found[("", "Q4_0")].repo) == ("loose", None)
    assert (found[("mine", "default")].layout, found[("mine", "default")].repo) == ("folder", None)
    assert found[("mine", "default")].format == "safetensors"


def test_a_folder_holding_only_an_adapter_is_not_a_found_model():
    # Issue 176: an adapter is not a variant, so it is not a found model either.
    found = _found([("hf/mlx-community/M/adapters.safetensors", 2_628_104),
                    ("hf/mlx-community/M/adapter_config.json", 1_000),
                    ("hf/mlx-community/M-4bit/model.safetensors", GB)])
    assert list(found) == [("hf/mlx-community/M-4bit", "default")]


def test_shards_are_one_found_model_and_each_quantization_is_its_own():
    found = _found([
        ("hf/org/m-GGUF/m-Q4_K_M-00001-of-00002.gguf", GB),
        ("hf/org/m-GGUF/m-Q4_K_M-00002-of-00002.gguf", GB),
        ("hf/org/m-GGUF/m-Q8_0.gguf", 3 * GB),
    ])
    assert sorted(k for _, k in found) == ["Q4_K_M", "Q8_0"]
    assert len(found[("hf/org/m-GGUF", "Q4_K_M")].files) == 2


def test_a_projector_and_small_files_come_with_each_gguf_variant():
    found = _found([("hf/org/m-GGUF/m-Q4_0.gguf", GB), ("hf/org/m-GGUF/mmproj-F16.gguf", 500),
                    ("hf/org/m-GGUF/config.json", 20), ("hf/org/m-GGUF/photo.png", 20)])
    assert list(found) == [("hf/org/m-GGUF", "Q4_0")]
    f = found[("hf/org/m-GGUF", "Q4_0")]
    assert sorted(x.path for x in f.files) == ["m-Q4_0.gguf", "mmproj-F16.gguf"]
    assert [x.path for x in f.extras] == ["config.json"]


def test_staging_temp_folders_and_partial_files_are_skipped():
    found = _found([
        (".modelharbor-staging/job3/m-Q4_0.gguf", GB),
        ("hf/org/m-GGUF/.modelharbor-job7.tmp/m-Q4_0.gguf", GB),
        ("hf/org/other/m-Q4_0.gguf.part", GB),
        ("hf/org/other/m-Q4_0.gguf.incomplete", GB),
        ("manifests/chat-small.yml", 100),
        ("notes/readme.txt", 5),
    ])
    assert found == {}


def test_files_a_copy_record_covers_are_not_found():
    listing = [("hf/org/m-GGUF/m-Q4_0.gguf", GB), ("hf/org/m-GGUF/m-Q8_0.gguf", 2 * GB)]
    found = _found(listing, covered=frozenset({"hf/org/m-GGUF/m-Q4_0.gguf"}))
    assert list(found) == [("hf/org/m-GGUF", "Q8_0")]
