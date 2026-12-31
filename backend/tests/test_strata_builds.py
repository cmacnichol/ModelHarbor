"""A Strata build (issue 257): a trunk file, its pack folder, the shared table and the expert
profile are one variant. Parsing first, then the download, the library folder, the update
check, the scan and what an engine reports, with a fake source whose variants come from
`group_variants`, as the Hugging Face source makes them."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from test_downloads import REV, REV2, _make, _tiers, sha

from modelharbor.agent.scan import first_gguf, recognise
from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile, CopyState
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo
from modelharbor.sources.variants import (
    RepoFile,
    group_variants,
    is_strata_table,
    is_trunk,
)
from modelharbor.tiers.engines import matching_copies

REPO = "WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Strata"
FOLDER = "hf/WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Strata"
Q4 = "Qwen4-35B-A3B-Chiseled-Q4_K_M-trunk40.gguf"
RCO = "Qwen4-35B-A3B-Chiseled-RCO4.5-trunk40.gguf"
TABLE = "Qwen4-35B-A3B-Chiseled-PLE-FP8.gguf"
PROFILE = "expert-profile.bin"
GB = 10**9
# The repository as the live source listed it (2026-12-19), sizes in bytes.
LIVE = [
    RepoFile("README.md", 5_000),
    RepoFile(".gitattributes", 1_000),
    RepoFile(Q4, int(21.44 * GB)),
    RepoFile(RCO, int(20.44 * GB)),
    RepoFile(TABLE, int(20.48 * GB)),
    RepoFile("pack-Q4_K_M/dense.bin", int(0.81 * GB)),
    RepoFile("pack-RCO4.5/dense.bin", int(1.87 * GB)),
    RepoFile(PROFILE, 4_096),
]


def _keys(files: list[RepoFile]) -> list[str]:
    return [v.key for v in group_variants(REPO, files)]


def _without(*paths: str) -> list[RepoFile]:
    return [f for f in LIVE if f.path not in paths]


# ------------------------------------------------------------------ parsing
def test_markers_are_delimited_and_leave_other_companions_alone():
    assert is_trunk(Q4) and is_trunk("sub/m-Q4_K_M-trunk40-00001-of-00002.gguf")
    assert not is_trunk("m-trunk.gguf") and not is_trunk("m-trunk40.bin")
    assert not is_trunk("m-struck40-Q4_K_M.gguf") and not is_trunk("m-trunk40x-Q4.gguf")
    assert is_strata_table(TABLE) and is_strata_table("m.PLE.gguf")
    assert not is_strata_table("m-simple-Q4_K_M.gguf") and not is_strata_table("m-PLE.bin")
    assert not is_strata_table("m-apple-Q4_K_M.gguf")
    # Tables and split builds of the other kind are not this parser's (issue 257, part A).
    for name in ("m-ngram-PLE.gguf", "m-engram-trunk40.gguf", "m-Q4_K_M-trunk40-main.gguf"):
        assert not is_trunk(name) and not is_strata_table(name)


def test_the_live_repository_is_two_builds():
    vs = {v.key: v for v in group_variants(REPO, LIVE)}
    assert sorted(vs) == ["Q4_K_M", "RCO4.5"]   # the table and the profile are no variant
    q4, rco = vs["Q4_K_M"], vs["RCO4.5"]
    assert (q4.format, q4.quantization, rco.quantization) == ("gguf", "Q4_K_M", "RCO4.5")
    assert [f.path for f in q4.files] == [Q4, "pack-Q4_K_M/dense.bin"]
    assert [f.path for f in rco.files] == [RCO, "pack-RCO4.5/dense.bin"]
    for v in (q4, rco):   # both builds use the same table and profile
        assert sorted(f.path for f in v.dependencies) == sorted([TABLE, PROFILE])
    assert q4.include == sorted([Q4, "pack-Q4_K_M/dense.bin", TABLE, PROFILE])
    assert q4.total_bytes == int(21.44 * GB) + int(0.81 * GB) + int(20.48 * GB) + 4_096
    assert rco.total_bytes == int(20.44 * GB) + int(1.87 * GB) + int(20.48 * GB) + 4_096


def test_a_trunk_without_its_pack_is_not_offered():
    assert _keys(_without("pack-RCO4.5/dense.bin")) == ["Q4_K_M"]
    # A pack of another build is not this trunk's: matched by name only.
    assert _keys(_without("pack-RCO4.5/dense.bin", "pack-Q4_K_M/dense.bin")) == []


def test_a_trunk_without_a_table_is_not_offered():
    assert _keys(_without(TABLE)) == []


def test_several_tables_are_not_guessed_between():
    two = [*LIVE, RepoFile("Qwen4-35B-A3B-Chiseled-PLE-FP16.gguf", 40 * GB)]
    assert _keys(two) == []
    # One table in shards is one table.
    shards = [*_without(TABLE), RepoFile("m-PLE-FP8-00001-of-00002.gguf", 10 * GB),
              RepoFile("m-PLE-FP8-00002-of-00002.gguf", 10 * GB)]
    q4 = next(v for v in group_variants(REPO, shards) if v.key == "Q4_K_M")
    assert len([f for f in q4.dependencies if f.path.endswith(".gguf")]) == 2


def test_the_profile_comes_along_when_there_is_one():
    q4 = next(v for v in group_variants(REPO, _without(PROFILE)) if v.key == "Q4_K_M")
    assert [f.path for f in q4.dependencies] == [TABLE]


def test_a_table_is_never_a_variant_and_ordinary_files_are_unchanged():
    files = [RepoFile("m-Q4_K_M.gguf", 40), RepoFile("m-Q8_0.gguf", 80),
             RepoFile("m-PLE-FP8.gguf", 30), RepoFile("mmproj-m-F16.gguf", 2)]
    vs = group_variants("org/m-GGUF", files)
    assert [v.key for v in vs] == ["Q4_K_M", "Q8_0"]
    assert all([f.path for f in v.dependencies] == ["mmproj-m-F16.gguf"] for v in vs)


def test_keys_stay_unique_in_the_repository():
    # An ordinary file of the same quantization keeps its key; the build says its trunk.
    beside = [*LIVE, RepoFile("Qwen4-35B-A3B-Chiseled-Q4_K_M.gguf", 22 * GB)]
    vs = {v.key: v for v in group_variants(REPO, beside)}
    assert sorted(vs) == ["Q4_K_M", "Q4_K_M-trunk40", "RCO4.5"]
    assert [f.path for f in vs["Q4_K_M"].files] == ["Qwen4-35B-A3B-Chiseled-Q4_K_M.gguf"]
    assert vs["Q4_K_M"].dependencies == []
    assert vs["Q4_K_M-trunk40"].quantization == "Q4_K_M-trunk40"
    # Two trunks of one label share the pack and are told apart by their trunk.
    deeper = [*LIVE, RepoFile("Qwen4-35B-A3B-Chiseled-Q4_K_M-trunk60.gguf", 25 * GB)]
    assert sorted(_keys(deeper)) == ["Q4_K_M-trunk40", "Q4_K_M-trunk60", "RCO4.5"]


def test_mlx_builds_beside_strata_and_split_builds_take_no_gguf_companion():
    files = [*LIVE, RepoFile("mmproj-F16.gguf", 1), RepoFile("m-Q8_0-main.gguf", 5),
             RepoFile("engram/m-engram-Q8_0.gguf", 3),
             RepoFile("mlx-4bit/model.safetensors", 7), RepoFile("mlx-4bit/config.json", 1)]
    found = {v.key: v for v in group_variants(REPO, files)}
    assert set(found) == {"Q4_K_M", "RCO4.5", "Q8_0", "mlx-4bit"}
    mlx = found.pop("mlx-4bit")
    assert mlx.format == "mlx" and mlx.dependencies == [] and mlx.tables == []
    assert mlx.include == ["mlx-4bit/config.json", "mlx-4bit/model.safetensors"]
    for v in found.values():
        assert v.format == "gguf" and "mmproj-F16.gguf" in v.include
    assert [t.path for t in found["Q8_0"].tables] == ["engram/m-engram-Q8_0.gguf"]
    assert found["Q4_K_M"].tables == []


def test_a_sharded_trunk_is_one_build_and_a_projector_still_comes_along():
    files = [RepoFile("m-Q4_K_M-trunk40-00001-of-00002.gguf", 50),
             RepoFile("m-Q4_K_M-trunk40-00002-of-00002.gguf", 30),
             RepoFile("pack-q4_k_m/dense.bin", 5), RepoFile("pack-q4_k_m/index.json", 1),
             RepoFile("m-PLE-FP8.gguf", 20), RepoFile("mmproj-m-F16.gguf", 2)]
    (v,) = group_variants("org/m", files)
    assert (v.key, len(v.files), v.total_bytes) == ("Q4_K_M", 4, 108)
    assert sorted(f.path for f in v.dependencies) == ["m-PLE-FP8.gguf", "mmproj-m-F16.gguf"]


# ------------------------------------------------------------------ downstream
CONTENT = {
    "README.md": b"# card",
    Q4: b"q" * 4096,
    RCO: b"r" * 3072,
    TABLE: b"t" * 2048,
    "pack-Q4_K_M/dense.bin": b"d" * 512,
    "pack-RCO4.5/dense.bin": b"e" * 1024,
    PROFILE: b"p" * 64,
}
Q4_FILES = sorted([Q4, "pack-Q4_K_M/dense.bin", TABLE, PROFILE])
RCO_FILES = sorted([RCO, "pack-RCO4.5/dense.bin", TABLE, PROFILE])


def _variants(content: dict[str, bytes]) -> list[VariantInfo]:
    files = [RepoFile(path=p, size=len(b), sha256=sha(b)) for p, b in content.items()]
    return [VariantInfo(key=v.key, format=v.format, quantization=v.quantization,
                        total_bytes=v.total_bytes, fit="fits", include=v.include,
                        files=[FileInfo(**f.__dict__) for f in v.files],
                        dependencies=[FileInfo(**f.__dict__) for f in v.dependencies])
            for v in group_variants(REPO, files, ["gguf"])]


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
    base = root / tier / FOLDER
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())


def test_downloading_a_build_fetches_its_trunk_pack_table_and_profile(tmp_path):
    client, worker, hub, root = _env(tmp_path)
    art = _download(client, worker, "RCO4.5")
    assert sorted(hub.fetched) == RCO_FILES
    assert _on_disk(root, "flash") == RCO_FILES   # the pack keeps its folder
    assert (art["quantization"], art["format"]) == ("RCO4.5", "gguf")
    with new_session() as s:
        row = s.get(Artifact, art["id"])
        assert sorted(row.include) == RCO_FILES
        assert sorted(f.path for f in row.files) == RCO_FILES
        assert all(f.sha256 for f in row.files)   # the pack and profile are in the lock
        assert row.total_bytes == sum(len(CONTENT[p]) for p in RCO_FILES)
        assert row.library_folder == FOLDER
        assert row.copies and all(c.state == CopyState.verified for c in row.copies)


def test_two_builds_are_two_artifacts_sharing_the_table(tmp_path):
    client, worker, hub, root = _env(tmp_path)
    q4 = _download(client, worker, "Q4_K_M")
    rco = _download(client, worker, "RCO4.5")
    assert q4["id"] != rco["id"]
    assert _on_disk(root, "flash") == sorted(p for p in CONTENT if p != "README.md")
    assert client.post("/api/downloads",
                       json={"repo": REPO, "variant": "Q4_K_M"}).status_code == 409
    with new_session() as s:
        for art in s.scalars(select(Artifact)):
            assert all(c.state == CopyState.verified for c in art.copies)

    # A scan of the folder reads the same two builds and finds nothing new.
    listing = [(f"{FOLDER}/{p}", len(b)) for p, b in CONTENT.items() if p != "README.md"]
    assert recognise(listing, {path for path, _ in listing}) == []
    found = {f.key: f for f in recognise(listing)}
    assert sorted(found) == ["Q4_K_M", "RCO4.5"]
    assert sorted(f.path for f in found["RCO4.5"].files) == RCO_FILES


def test_a_scan_does_not_report_a_trunk_without_its_pack():
    listing = [(f"{FOLDER}/{p}", len(CONTENT[p])) for p in (Q4, TABLE, PROFILE)]
    assert recognise(listing) == []


def test_a_scan_reads_the_hint_from_the_trunk_and_keeps_pack_files_out_of_the_extras():
    listing = [(f"hf/{REPO}/{f.path}", f.size or 0) for f in LIVE]
    listing += [(f"hf/{REPO}/pack-Q4_K_M/index.json", 10), (f"hf/{REPO}/config.json", 5)]
    found = {f.key: f for f in recognise(listing)}
    assert set(found) == {"Q4_K_M", "RCO4.5"}
    assert first_gguf(found["Q4_K_M"]).path == Q4   # not the table, which sorts first
    assert first_gguf(found["RCO4.5"]).path == RCO
    assert "pack-Q4_K_M/index.json" in [f.path for f in found["Q4_K_M"].files]
    assert all([x.path for x in f.extras] == ["config.json"] for f in found.values())


def test_the_update_check_follows_two_builds_sharing_one_table(tmp_path):
    client, worker, hub, _ = _env(tmp_path)
    q4 = _download(client, worker, "Q4_K_M")
    rco = _download(client, worker, "RCO4.5")
    now = dt.datetime(2026, 12, 19, tzinfo=dt.UTC)

    def check() -> dict[int, tuple[str, list[str]]]:
        with new_session() as s:
            arts = s.scalars(select(Artifact)).all()
            updates.check(s, hub, arts, now)
            s.commit()
            return {a.id: (a.update_state, list(a.update_files or [])) for a in arts}

    hub.revision = REV2   # a newer commit with the same files is not an update
    assert check() == {q4["id"]: ("current", []), rco["id"]: ("current", [])}
    hub.content["pack-RCO4.5/dense.bin"] = b"f" * 1024   # one build's pack: that build only
    assert check() == {q4["id"]: ("current", []),
                       rco["id"]: ("available", ["pack-RCO4.5/dense.bin"])}
    hub.content = dict(CONTENT) | {TABLE: b"u" * 2048}   # the shared table: both builds
    assert check() == {q4["id"]: ("available", [TABLE]), rco["id"]: ("available", [TABLE])}
    hub.content = dict(CONTENT) | {"pack-Q4_K_M/extra.bin": b"x"}   # a file added to a pack
    assert check() == {q4["id"]: ("available", ["pack-Q4_K_M/extra.bin"]),
                       rco["id"]: ("current", [])}
    # A build that lost its pack upstream has no variant: an error, never another build.
    hub.content = {p: b for p, b in CONTENT.items() if p != "pack-Q4_K_M/dense.bin"}
    state = check()
    assert state[q4["id"]][0] == "error" and state[rco["id"]] == ("current", [])


def test_variant_for_follows_a_build_whose_include_spans_the_root_and_a_pack():
    art = Artifact(repo=REPO, format="gguf", quantization="RCO4.5", include=RCO_FILES)
    assert updates.variant_for(art, _variants(CONTENT)).key == "RCO4.5"
    q4 = Artifact(repo=REPO, format="gguf", quantization="Q4_K_M", include=Q4_FILES)
    assert updates.variant_for(q4, _variants(CONTENT)).key == "Q4_K_M"
    # An ordinary Q4_K_M file added upstream takes the key; the build is still followed.
    later = dict(CONTENT) | {"Qwen4-35B-A3B-Chiseled-Q4_K_M.gguf": b"o" * 100}
    assert updates.variant_for(q4, _variants(later)).key == "Q4_K_M-trunk40"
    plain = Artifact(repo=REPO, format="gguf", quantization="Q4_K_M",
                     include=["Qwen4-35B-A3B-Chiseled-Q4_K_M.gguf"])
    assert updates.variant_for(plain, _variants(later)).key == "Q4_K_M"


def test_an_artifact_downloaded_as_the_trunk_alone_before_this(tmp_path):
    """`Q4_K_M` used to be the trunk file alone. It is the build's variant now: at the same
    commit the pack, table and profile show as missing files (issue 455), and at a newer one
    as added, an update."""
    _, _, hub, _ = _env(tmp_path)
    now = dt.datetime(2026, 12, 19, tzinfo=dt.UTC)
    with new_session() as s:
        art = Artifact(alias="old", repo=REPO, format="gguf", quantization="Q4_K_M",
                       revision=REV, include=[Q4])
        art.files.append(ArtifactFile(path=Q4, size=len(CONTENT[Q4]), sha256=sha(CONTENT[Q4])))
        s.add(art)
        s.commit()
        updates.check(s, hub, [art], now)
        assert (art.update_state, art.update_revision) == ("available", REV)
        assert updates.missing_at_commit(art)
        assert sorted(art.update_files) == sorted(p for p in Q4_FILES if p != Q4)
        hub.revision = REV2
        updates.check(s, hub, [art], now)
        assert art.update_state == "available" and not updates.missing_at_commit(art)
        assert sorted(art.update_files) == sorted(p for p in Q4_FILES if p != Q4)


def test_an_engine_report_is_matched_to_the_build_it_names(tmp_path):
    client, worker, _, _ = _env(tmp_path)
    q4 = _download(client, worker, "Q4_K_M")
    rco = _download(client, worker, "RCO4.5")
    both = sorted([q4["id"], rco["id"]])
    with new_session() as s:
        def ids(folder, file=None):
            return sorted(a.id for a in matching_copies(s, "flash", folder, file))

        assert ids(FOLDER) == both
        assert ids(FOLDER, RCO) == [rco["id"]]             # the trunk names the build
        assert ids(FOLDER, "pack-q4_k_m/dense.bin") == [q4["id"]]
        assert ids(f"{FOLDER}/pack-RCO4.5") == [rco["id"]]  # and so does its pack folder
        assert ids(FOLDER, TABLE) == both                   # the table is both builds'


def test_updating_two_builds_after_the_shared_table_changed(tmp_path):
    """Each build's update is its own download into the shared library folder; neither
    removes the other's files, and both end verified on the new table. Between the two the
    folder holds the new table under the build not yet updated (as a shared projector
    behaves): its update is already recorded as available."""
    client, worker, hub, root = _env(tmp_path)
    q4 = _download(client, worker, "Q4_K_M")
    rco = _download(client, worker, "RCO4.5")
    hub.content[TABLE] = b"u" * 2048
    hub.revision = REV2
    assert client.post("/api/catalog/updates/check").status_code == 200
    everything = sorted(p for p in CONTENT if p != "README.md")
    for old in (q4, rco):
        r = client.post(f"/api/catalog/artifacts/{old['id']}/update")
        assert r.status_code == 201, r.text
        for _ in range(8):
            worker.tick()
        assert _on_disk(root, "flash") == everything   # nothing of the other build went
    assert (root / "flash" / FOLDER / TABLE).read_bytes() == hub.content[TABLE]
    with new_session() as s:
        current = [a for a in s.scalars(select(Artifact)) if not a.superseded]
        assert sorted(a.quantization for a in current) == ["Q4_K_M", "RCO4.5"]
        for a in current:
            assert a.revision == REV2 and a.copies
            assert all(c.state == CopyState.verified for c in a.copies)
            assert next(f for f in a.files if f.path == TABLE).sha256 == sha(hub.content[TABLE])


def test_an_update_applies_after_another_variant_took_the_build_label(tmp_path):
    """An ordinary `Q4_K_M` file added upstream takes the label; the build is relabelled
    `Q4_K_M-trunk40`. Its update still applies to its own entry, which takes the new label."""
    client, worker, hub, _ = _env(tmp_path)
    q4 = _download(client, worker, "Q4_K_M")
    hub.content = dict(CONTENT) | {"Qwen4-35B-A3B-Chiseled-Q4_K_M.gguf": b"o" * 100,
                                   "pack-Q4_K_M/dense.bin": b"g" * 1024}
    hub.revision = REV2
    assert client.post("/api/catalog/updates/check").status_code == 200
    r = client.post(f"/api/catalog/artifacts/{q4['id']}/update")
    assert r.status_code == 201, r.text
    with new_session() as s:
        [current] = [a for a in s.scalars(select(Artifact)) if not a.superseded]
        assert (current.alias, current.revision) == (q4["alias"], REV2)
        assert current.quantization == "Q4_K_M-trunk40"
        assert "Qwen4-35B-A3B-Chiseled-Q4_K_M.gguf" not in [f.path for f in current.files]
