"""An artifact whose repository the source labels with another format now (issue 338;
docs/tiering.md, "Update check"): the update check still finds its variant when only the
label differs, and an update keeps what the artifact is recorded as. MLX and GGUF, and two
quantizations, never match. A fake source; its variants come from `group_variants`, as the
Hugging Face source makes them."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from test_downloads import REV, REV2, _make, _tiers, sha

from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile, Copy, CopyState, Tier, utcnow
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo
from modelharbor.sources.variants import RepoFile, group_variants

REPO = "org/M-4bit"           # nothing in the name says a format: tags and files decide
FOLDER = "hf/org/M-4bit"
SAFETENSORS = {"config.json": b"{}", "model.safetensors": b"w" * 2048}
BIN = {"config.json": b"{}", "pytorch_model.bin": b"w" * 2048}
BUILDS = {f"{name}/{f}": name.encode() * size for name in ("4bit", "8bit")
          for f, size in (("config.json", 1), ("model.safetensors", 64))}
GGUF = {"m-Q4_K_M.gguf": b"g" * 1024, "m-Q8_0.gguf": b"g" * 2048}


def _variants(content: dict[str, bytes], tags: tuple[str, ...] = (),
              repo: str = REPO) -> list[VariantInfo]:
    files = [RepoFile(path=p, size=len(b), sha256=sha(b)) for p, b in content.items()]
    return [VariantInfo(key=v.key, format=v.format, quantization=v.quantization,
                        total_bytes=v.total_bytes, fit="fits", include=v.include,
                        files=[FileInfo(**f.__dict__) for f in v.files],
                        dependencies=[FileInfo(**f.__dict__) for f in v.dependencies])
            for v in group_variants(repo, files, list(tags))]


def _entry(content: dict[str, bytes], format_: str, quantization: str | None = "4bit",
           include: list[str] | None = None, repo: str = REPO) -> Artifact:
    return Artifact(alias="m", repo=repo, format=format_, quantization=quantization,
                    revision=REV, include=include or sorted(content),
                    total_bytes=sum(map(len, content.values())),
                    files=[ArtifactFile(path=p, size=len(b), sha256=sha(b))
                           for p, b in content.items()])


# ------------------------------------------------------------------ which variant
@pytest.mark.parametrize("recorded", ["mlx", "pytorch"])
def test_only_the_label_differs(recorded):
    art = _entry(SAFETENSORS, recorded)
    [source] = _variants(SAFETENSORS)
    assert source.format == "safetensors"
    v = updates.variant_for(art, [source])
    # The same files, as the artifact is recorded; what the source said is untouched.
    assert v is not None and v.format == recorded and v.include == source.include
    assert source.format == "safetensors"


def test_a_variant_of_the_recorded_format_comes_first():
    art = _entry(SAFETENSORS, "mlx")
    same, other = _variants(SAFETENSORS, ("mlx",)) + _variants(SAFETENSORS)
    assert updates.variant_for(art, [other, same]) is same


def test_among_several_builds_its_own_is_found():
    mine = {p: b for p, b in BUILDS.items() if p.startswith("8bit/")}
    builds = _variants(BUILDS, repo="org/M")
    assert {v.format for v in builds} == {"safetensors"}
    art = _entry(mine, "mlx", "8bit", repo="org/M")
    v = updates.variant_for(art, builds)
    assert v is not None and (v.key, v.format) == ("8bit", "mlx")
    # A registry import's entry has an include filter in place of the exact files.
    art = _entry(mine, "mlx", "8bit", include=["8bit/*"], repo="org/M")
    assert updates.variant_for(art, builds).key == "8bit"


def test_another_quantization_never_fits():
    art = _entry(SAFETENSORS, "mlx", "8bit")
    assert updates.variant_for(art, _variants(SAFETENSORS)) is None
    # Its build is gone and another one is left: not that one.
    mine = {p: b for p, b in BUILDS.items() if p.startswith("8bit/")}
    left = {p: b for p, b in BUILDS.items() if p.startswith("4bit/")} | {
        "6bit/model.safetensors": b"6"}
    assert updates.variant_for(_entry(mine, "mlx", "8bit", repo="org/M"),
                               _variants(left, repo="org/M")) is None


def test_more_than_one_that_fits_is_no_match():
    art = _entry(SAFETENSORS, "mlx")
    [one] = _variants(SAFETENSORS)
    two = one.model_copy(update={"key": "other"})
    assert updates.variant_for(art, [one, two]) is None


def test_a_filter_that_selects_no_weights_is_no_match():
    # The entry chose the .bin weights, which the source no longer has: an update found
    # through the label would only take files away.
    art = _entry(BIN, "pytorch", include=["*.bin", "config.json"])
    assert updates.variant_for(art, _variants(SAFETENSORS)) is None


@pytest.mark.parametrize("recorded", ["mlx", "safetensors", "pytorch"])
def test_gguf_never_fits_an_artifact_of_another_format(recorded):
    # Even with the same label on both sides, and nothing else in the repository.
    for quantization in ("Q4_K_M", "Q8_0"):
        art = _entry(SAFETENSORS, recorded, quantization)
        assert updates.variant_for(art, _variants(GGUF)) is None


@pytest.mark.parametrize("recorded", ["gguf", "GGUF", "unknown"])
def test_a_gguf_artifact_never_fits_another_format(recorded):
    # Whatever a registry import calls it: its own files say that it is GGUF.
    art = _entry({"m-4bit.gguf": b"g"}, recorded)
    for tags in ((), ("mlx",)):
        assert updates.variant_for(art, _variants(SAFETENSORS, tags)) is None


# ------------------------------------------------------------------ check and update
@pytest.fixture
def env(tmp_path):
    client, worker, hub, root = _make(tmp_path, _tiers(tmp_path))
    hub.content, hub.tags = dict(SAFETENSORS), ("mlx",)
    hub.detail = lambda repo, revision, budget: ModelDetail(
        summary=ModelSummary(repo=repo), revision=revision or hub.revision, license="mit",
        variants=_variants(hub.content, hub.tags, repo))
    return client, worker, hub, root


def _library(root, content: dict[str, bytes], format_: str, **fields) -> int:
    """The entry with a verified copy on `flash`, its files in place."""
    base = root / "flash" / FOLDER
    for path, data in content.items():
        (base / path).parent.mkdir(parents=True, exist_ok=True)
        (base / path).write_bytes(data)
    with new_session() as session:
        art = _entry(content, format_)
        for name, value in fields.items():
            setattr(art, name, value)
        flash = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        art.copies.append(Copy(tier=flash, state=CopyState.verified, path=FOLDER))
        session.add(art)
        session.commit()
        return art.id


def _check(client, art_id: int) -> dict:
    r = client.post("/api/catalog/updates/check", json={"artifact_id": art_id})
    assert r.status_code == 200, r.text
    return r.json()["checked"][0]["update"]


@pytest.mark.parametrize(("recorded", "before"), [("mlx", SAFETENSORS), ("pytorch", BIN)])
def test_an_update_is_found_and_applied_and_keeps_the_recorded_format(env, recorded, before):
    client, worker, hub, root = env
    old = _library(root, before, recorded, engines=["omlx", "my-engine"])
    # The next commit: no tag names a format any more, and the weights are safetensors.
    hub.content, hub.tags, hub.revision = {**SAFETENSORS, "model.safetensors": b"n" * 2048}, (), \
        REV2
    found = _check(client, old)
    assert (found["state"], found["error"]) == ("available", None)
    assert "model.safetensors" in found["files"]

    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 201, r.text
    new = r.json()["artifact"]
    assert new["id"] != old and new["alias"] == "m" and new["revision"] == REV2
    worker.tick()
    with new_session() as session:
        rows = session.scalars(select(Artifact)).all()
        assert len(rows) == 2   # a newer revision of the same entry, not a third
        art = session.get(Artifact, new["id"])
        assert (art.format, art.quantization) == (recorded, "4bit")
        assert art.engines == ["omlx", "my-engine"]
        assert (art.folder, art.library_folder) == (None, FOLDER)
        assert session.get(Artifact, old).superseded_by_id == art.id
        copy = next(c for c in art.copies if c.tier.name == "flash")
        assert (copy.state, copy.path) == (CopyState.verified, FOLDER)
    assert (root / "flash" / FOLDER / "model.safetensors").read_bytes() == b"n" * 2048
    assert not (root / "flash" / FOLDER / "pytorch_model.bin").exists()
    # The next check finds it current, under the format it is recorded with.
    assert _check(client, new["id"])["state"] == "current"


def test_the_same_files_under_another_label_are_no_update(env):
    client, _, hub, root = env
    art = _library(root, SAFETENSORS, "mlx")
    hub.tags, hub.revision = (), REV2
    assert _check(client, art) | {"checked_at": None} == {
        "state": "current", "latest_revision": REV2, "files": [], "error": None,
        "checked_at": None, "asks_first": False}


def test_no_match_names_the_formats_the_source_has_now(env):
    client, _, hub, root = env
    art = _library(root, SAFETENSORS, "mlx", quantization="8bit")
    hub.tags, hub.revision = (), REV2
    found = _check(client, art)
    assert found["state"] == "error" and found["error"] == (
        f"{REPO} has no mlx 8bit variant at its latest commit {REV2[:8]} "
        "(the source has safetensors there now)")
    hub.content = {"README.md": b"moved"}
    assert _check(client, art)["error"].endswith("(the source has no variant there now)")
    # Update is refused with the same reason.
    with new_session() as session:
        row = session.get(Artifact, art)
        row.update_state, row.update_revision, row.update_checked_at = "available", REV2, utcnow()
        session.commit()
    hub.content = dict(SAFETENSORS)
    r = client.post(f"/api/catalog/artifacts/{art}/update")
    assert r.status_code == 409 and "safetensors" in r.json()["detail"]


def test_a_download_still_keeps_the_formats_apart(env):
    # The looser match is the update check's alone: a Download of what the source calls
    # safetensors is an entry of its own beside the one recorded as mlx.
    client, _, hub, root = env
    old = _library(root, SAFETENSORS, "mlx")
    hub.tags, hub.revision = (), REV2
    r = client.post("/api/downloads", json={"repo": REPO, "variant": "default", "alias": "two"})
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["format"] == "safetensors"
    with new_session() as session:
        art = session.get(Artifact, old)
        assert (art.format, art.revision, art.superseded) == ("mlx", REV, False)
