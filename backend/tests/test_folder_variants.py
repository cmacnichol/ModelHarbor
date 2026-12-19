"""A build folder variant after the model page (issue 249): the download and its include,
the library folder on a tier, the update check, the scan and what an engine reports.

A fake source serves a repository with one MLX build per folder and a drafter beside each;
its variants come from `group_variants`, as the Hugging Face source makes them."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from test_downloads import REV, REV2, _make, _tiers, sha

from modelharbor.agent.scan import recognise
from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile, Copy, CopyState, Tier
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo
from modelharbor.sources.variants import RepoFile, group_variants
from modelharbor.tiers.engines import matching_copies

REPO = "org/M-MLX"
FOLDER = "hf/org/M-MLX"
CONTENT = {
    "README.md": b"# card",
    "metrics.csv": b"a,b",
    "mlx-8bit/config.json": b'{"bits": 8}',
    "mlx-8bit/model.safetensors": b"8" * 4096,
    "mlx-8bit-mtp/config.json": b'{"mtp": 8}',
    "mlx-8bit-mtp/model.safetensors": b"d" * 512,
    "mlx-4bit/config.json": b'{"bits": 4}',
    "mlx-4bit/model.safetensors": b"4" * 2048,
    "mlx-4bit-mtp/config.json": b'{"mtp": 4}',
    "mlx-4bit-mtp/model.safetensors": b"d" * 256,
}


def _variants(content: dict[str, bytes]) -> list[VariantInfo]:
    files = [RepoFile(path=p, size=len(b), sha256=sha(b)) for p, b in content.items()]
    return [VariantInfo(key=v.key, format=v.format, quantization=v.quantization,
                        total_bytes=v.total_bytes, fit="fits", include=v.include,
                        files=[FileInfo(**f.__dict__) for f in v.files],
                        dependencies=[FileInfo(**f.__dict__) for f in v.dependencies])
            for v in group_variants(REPO, files, ["mlx"])]


def _env(tmp_path):
    client, worker, hub, root = _make(tmp_path, _tiers(tmp_path))
    hub.content = dict(CONTENT)
    hub.detail = lambda repo, revision, budget: ModelDetail(
        summary=ModelSummary(repo=repo), revision=revision or hub.revision, license="mit",
        variants=_variants(hub.content))
    return client, worker, hub, root


def _download(client, worker, key: str) -> dict:
    r = client.post("/api/downloads", json={"repo": REPO, "variant": key})
    assert r.status_code == 201, r.text
    worker.tick()
    return r.json()["artifact"]


def _on_disk(root, tier: str) -> list[str]:
    base = root / tier / "hf" / "org" / "M-MLX"
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())


def test_downloading_a_build_fetches_that_build_and_its_drafter_only(tmp_path):
    client, worker, hub, root = _env(tmp_path)
    art = _download(client, worker, "mlx-8bit")
    mine = ["mlx-8bit-mtp/config.json", "mlx-8bit-mtp/model.safetensors",
            "mlx-8bit/config.json", "mlx-8bit/model.safetensors"]
    assert sorted(hub.fetched) == mine
    # The build keeps its folder inside the repository's library folder.
    assert _on_disk(root, "flash") == mine
    assert (art["quantization"], art["format"]) == ("8bit", "mlx")
    assert art["label"] == "m-mlx-8bit"
    with new_session() as s:
        row = s.get(Artifact, art["id"])
        assert sorted(row.include) == mine and sorted(f.path for f in row.files) == mine
        assert row.library_folder == FOLDER
        assert row.copies and all(c.state == CopyState.verified for c in row.copies)


def test_two_builds_of_one_repository_are_two_artifacts_in_one_library_folder(tmp_path):
    client, worker, hub, root = _env(tmp_path)
    eight = _download(client, worker, "mlx-8bit")
    four = _download(client, worker, "mlx-4bit")
    assert eight["id"] != four["id"] and four["quantization"] == "4bit"
    assert _on_disk(root, "flash") == sorted(p for p in CONTENT if "/" in p)
    again = client.post("/api/downloads", json={"repo": REPO, "variant": "mlx-8bit"})
    assert again.status_code == 409   # the same variant, not a third entry

    # A scan of the folder reads the same two variants and finds nothing new: every weight
    # file belongs to a copy.
    listing = [(f"{FOLDER}/{p}", len(b)) for p, b in CONTENT.items() if "/" in p]
    covered = {path for path, _ in listing}
    assert recognise(listing, covered) == []
    found = {f.key: f for f in recognise(listing)}
    assert sorted(found) == ["mlx-4bit", "mlx-8bit"]
    assert found["mlx-8bit"].quantization == "8bit" and found["mlx-8bit"].path == FOLDER


def test_the_update_check_follows_each_build_on_its_own(tmp_path):
    client, worker, hub, _ = _env(tmp_path)
    eight = _download(client, worker, "mlx-8bit")
    four = _download(client, worker, "mlx-4bit")
    now = dt.datetime(2026, 12, 19, tzinfo=dt.UTC)

    def check() -> dict[int, tuple[str, list[str]]]:
        with new_session() as s:
            arts = s.scalars(select(Artifact)).all()
            updates.check(s, hub, arts, now)
            s.commit()
            return {a.id: (a.update_state, list(a.update_files or [])) for a in arts}

    hub.revision = REV2   # a newer commit with the same files is not an update
    assert check() == {eight["id"]: ("current", []), four["id"]: ("current", [])}
    hub.content["mlx-4bit/model.safetensors"] = b"5" * 2048
    hub.content["mlx-8bit-mtp/config.json"] = b'{"mtp": 9}'
    assert check() == {eight["id"]: ("available", ["mlx-8bit-mtp/config.json"]),
                       four["id"]: ("available", ["mlx-4bit/model.safetensors"])}
    # A folder added for another build changes neither.
    hub.content = dict(CONTENT) | {"mlx-6bit/model.safetensors": b"6" * 3000}
    assert check() == {eight["id"]: ("current", []), four["id"]: ("current", [])}


def test_a_whole_repository_artifact_from_before_the_split(tmp_path):
    """An artifact downloaded as the one `default` variant of a repository that is now read
    as several builds. With no weights at the root there is no variant like it: the check
    records an error and changes nothing. With weights at the root it is the root variant,
    and the other builds' files show as gone: an update."""
    client, _, hub, _ = _env(tmp_path)
    now = dt.datetime(2026, 12, 19, tzinfo=dt.UTC)
    with new_session() as s:
        art = Artifact(alias="whole", repo=REPO, format="mlx", quantization=None, revision=REV,
                       include=sorted(p for p in CONTENT if p != "README.md"))
        for p, b in CONTENT.items():
            if p != "README.md":
                art.files.append(ArtifactFile(path=p, size=len(b), sha256=sha(b)))
        s.add(art)
        s.commit()
        hub.revision = REV2
        updates.check(s, hub, [art], now)
        assert art.update_state == "error" and "no mlx default variant" in art.update_error

        hub.content = dict(CONTENT) | {"model.safetensors": b"r" * 100}
        art.files.append(ArtifactFile(path="model.safetensors", size=100, sha256=sha(b"r" * 100)))
        updates.check(s, hub, [art], now)
        assert art.update_state == "available"
        assert "mlx-8bit/model.safetensors" in art.update_files
        assert "model.safetensors" not in art.update_files


def test_an_engine_reporting_a_build_folder_is_matched_to_that_build(tmp_path):
    client, worker, _, _ = _env(tmp_path)
    eight = _download(client, worker, "mlx-8bit")
    four = _download(client, worker, "mlx-4bit")
    with new_session() as s:
        def ids(folder, file=None):
            return sorted(a.id for a in matching_copies(s, "flash", folder, file))

        assert ids(f"{FOLDER}/mlx-8bit") == [eight["id"]]
        assert ids(f"{FOLDER}/MLX-4bit/") == [four["id"]]
        assert ids(f"{FOLDER}/mlx-8bit-mtp") == [eight["id"]]   # its drafter is its own
        assert ids(f"{FOLDER}/mlx-6bit") == []                  # no artifact's files
        assert ids(f"{FOLDER}x/mlx-8bit") == []
        # The library folder alone names both; a file in it names one.
        assert ids(FOLDER) == sorted([eight["id"], four["id"]])
        assert ids(FOLDER, "mlx-4bit/model.safetensors") == [four["id"]]
        # Only on a tier that holds a copy.
        assert s.scalars(select(Copy).join(Tier).where(Tier.name == "ssd")).all() == []
        assert matching_copies(s, "ssd", f"{FOLDER}/mlx-8bit") == []


def _builds(*names: str) -> dict[str, bytes]:
    return {f"{n}/{f}": n.encode() * size
            for n in names for f, size in (("config.json", 1), ("model.safetensors", 64))}


def test_builds_sharing_a_quantization_are_each_labelled_by_their_folder():
    # Whatever other folders exist, so a build added upstream never takes another's label.
    two = {v.key: v.quantization for v in _variants(_builds("a-8bit", "b-8bit"))}
    assert two == {"a-8bit": "a-8bit", "b-8bit": "b-8bit"}
    three = {v.key: v.quantization for v in _variants(_builds("0-8bit", "a-8bit", "b-8bit"))}
    assert three == two | {"0-8bit": "0-8bit"}


def test_the_update_check_keeps_to_the_build_folder_the_artifact_came_from():
    art = Artifact(repo=REPO, format="mlx", quantization="8bit",
                   include=["a-8bit/config.json", "a-8bit/model.safetensors"])
    # As downloaded: the only 8-bit build.
    assert updates.variant_for(art, _variants(_builds("a-8bit", "x-4bit"))).key == "a-8bit"
    # Upstream adds another 8-bit build that sorts first: still the artifact's own folder.
    assert updates.variant_for(
        art, _variants(_builds("0-8bit", "a-8bit", "x-4bit"))).key == "a-8bit"
    # Its folder is gone and another build now carries its label: no variant, never that one.
    assert updates.variant_for(art, _variants(_builds("0-8bit", "x-4bit"))) is None
    # The repository no longer splits: its one whole-repository variant is the artifact's.
    whole = updates.variant_for(art, _variants(_builds("a-8bit")))
    assert whole is not None and whole.key == "default"


def test_a_build_with_a_drafter_is_still_followed_by_its_folder():
    art = Artifact(repo=REPO, format="mlx", quantization="8bit",
                   include=sorted(p for p in CONTENT if p.startswith("mlx-8bit")))
    later = dict(CONTENT) | _builds("0-8bit")
    assert updates.variant_for(art, _variants(later)).key == "mlx-8bit"


def test_mixed_repository_detail_and_downloads(tmp_path):
    client, worker, hub, root = _env(tmp_path)
    gguf = ["Q4_K_M/model-00001-of-00002.gguf", "Q4_K_M/model-00002-of-00002.gguf",
            "mmproj.gguf"]
    mlx = ["mlx-4bit/config.json", "mlx-4bit/model.safetensors", "mlx-4bit/tokenizer.json",
           "mlx-4bit-mtp/model.safetensors"]
    hub.content = {p: p.encode() for p in gguf + mlx + ["other/model.safetensors"]}
    detail = client.get(f"/api/sources/hf/models/{REPO}", params={"revision": REV}).json()
    assert not hub.fetched
    assert len(detail["variants"]) == 2
    for v in detail["variants"]:
        expected = gguf if v["format"] == "gguf" else mlx
        assert v["revision"] == REV and v["repo"] == REPO
        assert v["include"] == sorted(expected)
        assert v["total_bytes"] == sum(len(p) for p in expected)
        assert [d["path"] for d in v["dependencies"]] == expected[-1:]
    for key, paths in [("Q4_K_M", gguf), ("mlx-4bit", mlx)]:
        hub.fetched.clear()
        art = _download(client, worker, key)
        assert sorted(hub.fetched) == sorted(paths)
        with new_session() as s:
            assert sorted(s.get(Artifact, art["id"]).include) == sorted(paths)
    assert _on_disk(root, "flash") == sorted(gguf + mlx)
    scanned = recognise([(f"{FOLDER}/{p}", len(p)) for p in gguf + mlx])
    assert {f.key for f in scanned} == {"Q4_K_M", "mlx-4bit"}
    assert all(not f.extras for f in scanned)


def test_mixed_requires_mlx_evidence_and_keeps_gguf_key():
    files = [RepoFile(p) for p in ["model.BF16.gguf", "BF16/model.safetensors",
                                   "model.safetensors", "mlx/adapter_model.safetensors",
                                   "mlx-tools/model.bin", "mlx-4bit-mtp/model.safetensors"]]
    assert [v.key for v in group_variants("org/M", files)] == ["BF16"]
    variants = group_variants("org/M", files, ["mlx"])
    assert {v.key: v.include for v in variants} == {
        "BF16": ["model.BF16.gguf"], "mlx:BF16": ["BF16/model.safetensors"],
        "default": ["model.safetensors"]}
    files.append(RepoFile("MLX/model.safetensors"))
    assert [v.key for v in group_variants("org/M", files)] == ["BF16", "MLX"]


def test_same_token_downloads_and_updates_follow_the_format(tmp_path):
    client, worker, hub, _ = _env(tmp_path)
    hub.content = {"model.BF16.gguf": b"g", "BF16/model.safetensors": b"m"}
    for key, fmt in [("BF16", "gguf"), ("mlx:BF16", "mlx")]:
        response = client.post("/api/downloads", json={
            "repo": REPO, "variant": key, "revision": REV, "alias": f"model-{fmt}"})
        assert response.status_code == 201, response.text
        assert response.json()["artifact"]["format"] == fmt
        worker.tick()
    hub.revision = REV2
    hub.content["BF16/model.safetensors"] = b"new"
    with new_session() as s:
        arts = s.scalars(select(Artifact)).all()
        updates.check(s, hub, arts, dt.datetime(2026, 12, 19, tzinfo=dt.UTC))
        assert {a.format: a.update_state for a in arts} == {"gguf": "current", "mlx": "available"}
