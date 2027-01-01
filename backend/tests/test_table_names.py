"""Models whose names carry a companion table's word (issue 469; docs/model-browser.md,
"Variant parsing"). Listings as read 2027-01-01."""

from __future__ import annotations

import struct
from types import SimpleNamespace

import pytest
from test_companion_tables import REV, _artifact, _lock, env  # noqa: F401 - a fixture

from modelharbor.agent import scan
from modelharbor.catalog.models import Artifact
from modelharbor.catalog.updates import variant_for
from modelharbor.sources import draft_detect, gguf_roles
from modelharbor.sources.base import SourceRateLimited, no_waiting
from modelharbor.sources.gguf_roles import Role
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.variants import (
    RepoFile,
    companion_tables,
    group_variants,
    is_split_main,
    is_strata_table,
    undecided_tables,
)

Q = "Qwen4-35B-A3B"
INSIDE = "aichatdiy/Qwen4-35B-A3B-uncensored-HQ-engram-GGUF"
INSIDE_FILES = [f"{Q}-uncensored-{q}-engram_Q8.gguf" for q in ("IQ4_XS", "Q4_K_M", "Q5_K_M")]
NAMED = "paulccg/Qwen4-35B-A3B-Engram-GGUF"
NAMED_FILES = [f"UD-{q}/{Q}-Engram-UD-{q}-0000{n}-of-00002.gguf"
               for q in ("IQ2_XXS", "Q3_K_XL") for n in (1, 2)]
PLE = "grapeV-ai/Qwen4-35B-A3B-PLE-GGUF"
PLE_MODELS = [f"no-ple-{Q}-{q}.gguf" for q in ("BF16", "IQ4_XS", "MXFP4_MOE", "Q4_K_M")]
PLE_TABLES = [f"ple-{Q}-{q}.gguf" for q in ("BF16", "IQ4_NL", "Q5_0", "Q5_1", "Q8_0")]
# The real split builds of the issue: commits 5b8788d1, 5177991f and 89e2322c.
RCO = "ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF"
RCO_MODELS = [f"{Q}-GSQ-RCO-{q}-00001-of-00002.gguf" for q in (
    "IQ2_S", "IQ3_S", "IQ3_XXS", "Q2_K_XL", "Q3_K", "Q3_K_XL", "Q3_K_XXS", "Q4_K_S")]
RCO_TABLES = [f"ngram/{Q}-ngram-{q}.gguf" for q in ("BF16", "Q8_0")]
SPLIT = "WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Split-GGUF"
SPLIT_MODELS = [f"{Q}-Chiseled-{q}-main.gguf" for q in (
    "IQ4_XS", "Q3_K_M", "Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0",
    *(f"RCO-Imatrix-{b}bpw" for b in ("2.75", "3.0", "3.5", "4.0", "4.5")))]
SPLIT_TABLES = [f"engram/{Q}-Chiseled-engram-{q}.gguf"
                for q in ("BF16", "IQ4_NL", "Q4_0", "Q5_0", "Q5_1", "Q8_0")]
STRATA = "WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Strata"
STRATA_TABLE = f"{Q}-Chiseled-PLE-FP8.gguf"
STRATA_FILES = [STRATA_TABLE, *(f for b in ("Q4_K_M", "RCO4.5") for f in (
    f"{Q}-Chiseled-{b}-trunk40.gguf", f"pack-{b.lower()}/pack.bin"))]


def _variants(repo, paths, tensors=None):
    return {v.key: v for v in group_variants(repo, [RepoFile(p, 10) for p in paths],
                                             tensors=tensors)}


def _paths(files):
    return [f.path for f in files]


def _header(tensors: int) -> bytes:
    return struct.pack("<4sIQQ", b"GGUF", 3, tensors, 0)


# ------------------------------------------------------------------ the repositories
def test_a_model_with_its_table_inside_is_labelled_by_its_own_quantization():
    found = _variants(INSIDE, INSIDE_FILES)
    assert {k: _paths(v.files) for k, v in found.items()} == dict(
        zip(("IQ4_XS", "Q4_K_M", "Q5_K_M"), ([p] for p in INSIDE_FILES), strict=True))
    assert all(not v.tables for v in found.values())


def test_a_word_of_the_models_own_name_makes_no_table():
    found = _variants(NAMED, NAMED_FILES)
    assert {k: _paths(v.files) for k, v in found.items()} == {
        "IQ2_XXS": NAMED_FILES[:2], "Q3_K_XL": NAMED_FILES[2:]}
    # Said twice, or in the tables' own folder, it names a table all the same.
    tables = {f"{Q}-Engram-engram-Q8_0.gguf", f"engram/{Q}-Engram-Q5_0.gguf"}
    assert companion_tables([*NAMED_FILES, *tables], NAMED) == tables


def test_no_ple_models_need_one_of_the_ple_tables():
    found = _variants(PLE, [*PLE_MODELS, *PLE_TABLES])
    assert {k: _paths(v.files) for k, v in found.items()} == dict(
        zip(("BF16", "IQ4_XS", "MXFP4", "Q4_K_M"), ([p] for p in PLE_MODELS), strict=True))
    assert all(sorted(_paths(v.tables)) == PLE_TABLES for v in found.values())
    assert not any(is_strata_table(p) for p in [*PLE_MODELS, *PLE_TABLES])
    assert is_split_main(PLE_MODELS[0]) and not is_split_main("casino-ple-Q8_0.gguf")


def test_a_ple_table_is_not_offered_to_a_main_file():
    found = _variants("org/m-GGUF", ["m-Q8_0-main.gguf", "ple-m-Q8_0.gguf",
                                     "m-engram-Q5_0.gguf", "m-Q4_K_S-00001-of-00002.gguf"])
    assert _paths(found["Q8_0"].tables) == ["m-engram-Q5_0.gguf"]
    assert _paths(found["Q4_K_S"].tables) == ["m-engram-Q5_0.gguf", "ple-m-Q8_0.gguf"]


def test_real_split_builds_stay_as_they_were():
    for repo, models, tables in ((RCO, RCO_MODELS, RCO_TABLES),
                                 (SPLIT, SPLIT_MODELS, SPLIT_TABLES)):
        found = _variants(repo, [*models, *tables])
        assert sorted(_paths(f for v in found.values() for f in v.files)) == sorted(models)
        assert len(found) == len(models)
        assert all(sorted(_paths(v.tables)) == tables for v in found.values())
        assert undecided_tables([*models, *tables], repo) == []
    strata = _variants(STRATA, STRATA_FILES)
    assert set(strata) == {"Q4_K_M", "RCO4.5"}
    assert all(_paths(v.dependencies) == [STRATA_TABLE] for v in strata.values())
    # Whatever the repository is called, and whatever the table's name starts with.
    assert set(_variants(f"org/{Q}-Chiseled-PLE", STRATA_FILES)) == {"Q4_K_M", "RCO4.5"}
    renamed = ["PLE-FP8.gguf", *STRATA_FILES[1:]]
    assert _paths(_variants(STRATA, renamed)["Q4_K_M"].dependencies) == ["PLE-FP8.gguf"]


# ------------------------------------------------------------------ headers
def test_a_header_decides_where_names_do_not():
    paths = ["m-engram-Q8_0.gguf", "m-engram-Q4_K_M.gguf", "m-Q5_K_M.gguf"]
    assert undecided_tables(paths, "org/m-GGUF") == sorted(paths[:2])
    assert set(_variants("org/m-GGUF", paths)) == {"Q5_K_M"}
    found = _variants("org/m-GGUF", paths, {paths[0]: 1, paths[1]: 911})
    assert set(found) == {"Q5_K_M", "Q4_K_M"}
    # And the other way round: a table in a repository called after it.
    assert set(_variants("org/m-engram-GGUF", paths, {paths[0]: 1})) == {"Q5_K_M", "Q4_K_M"}


def test_a_set_is_known_by_its_first_part():
    """The last part of a complete set holds the table alone."""
    parts = [f"m-engram-Q8_0-0000{n}-of-00002.gguf" for n in (1, 2)]
    assert undecided_tables(parts, "org/m-GGUF") == parts[:1]
    assert _paths(_variants("org/m-GGUF", parts, {parts[0]: 911})["Q8_0"].files) == parts
    for count in (None, {parts[0]: 0}, {parts[0]: 1}):
        assert _variants("org/m-GGUF", parts, count) == {}
    assert undecided_tables(NAMED_FILES, NAMED) == []


def _source(repo, paths, answer):
    src, reads = HuggingFaceSource(), []
    src.api = SimpleNamespace(model_info=lambda *a, **k: SimpleNamespace(
        id=repo, sha="a" * 40, tags=["gguf"], pipeline_tag="text-generation",
        siblings=[SimpleNamespace(rfilename=p, size=10, lfs=None) for p in paths]))

    def start(repo_, revision, path, limit):
        reads.append(path)
        assert (repo_, revision, limit) == (repo, "a" * 40, 24)
        if isinstance(answer, Exception):
            raise answer
        return answer
    src.file_start = start
    return src, reads


@pytest.mark.parametrize("answer, keys", [
    (_header(911), ["Q8_0"]), (_header(1), []), (_header(0), []), (b"GGUF", []), (None, []),
    (b"x" * 24, []), (SourceRateLimited("429", 60), []), (TimeoutError(), [])])
def test_the_model_page_reads_the_header_and_a_search_does_not(answer, keys):
    src, reads = _source("org/m-GGUF", ["m-engram-Q8_0.gguf"], answer)
    assert [v.key for v in src.repo_detail("org/m-GGUF").variants] == keys
    assert reads == ["m-engram-Q8_0.gguf"]
    assert src.smallest_variant("org/m-GGUF") is None and len(reads) == 1


def test_a_rate_limit_ends_the_header_reads_and_is_told_to_a_check():
    """A listing without the headers could say that a variant is gone: a check that does not
    wait gets the rate limit itself, as with any other read."""
    paths = [f"m{i}-engram-Q8_0.gguf" for i in range(32)]
    src, reads = _source("org/m-GGUF", paths, SourceRateLimited("429", 60))
    with no_waiting(), pytest.raises(SourceRateLimited) as e:
        src.repo_detail("org/m-GGUF")
    assert e.value.retry_after == 60 and len(reads) <= 6    # those already begun
    reads.clear()
    assert src.repo_detail("org/m-GGUF").variants == [] and len(reads) <= 6


def test_nothing_is_read_where_names_settle_it():
    for repo, paths in ((SPLIT, [*SPLIT_MODELS, *SPLIT_TABLES]), (NAMED, NAMED_FILES),
                        (PLE, [*PLE_MODELS, *PLE_TABLES]), ("org/m-GGUF", ["m-Q8_0.gguf"])):
        src, reads = _source(repo, paths, TimeoutError())
        assert src.repo_detail(repo).variants and reads == []


# ------------------------------------------------------------------ scan, entries
@pytest.mark.parametrize("repo, paths", [
    (INSIDE, INSIDE_FILES), (NAMED, NAMED_FILES), (PLE, [*PLE_MODELS, *PLE_TABLES]),
    (RCO, [*RCO_MODELS, *RCO_TABLES]), (SPLIT, [*SPLIT_MODELS, *SPLIT_TABLES]),
    (STRATA, STRATA_FILES)])
def test_a_scan_finds_what_discover_shows(repo, paths):
    variants = _variants(repo, paths)
    found = {f.key: f for f in scan.recognise([(f"hf/{repo}/{p}", 10) for p in paths])}
    assert set(found) == set(variants)
    for key, v in variants.items():
        assert {f.path for f in found[key].files} == {*v.include, *_paths(v.tables)}
        assert scan.first_gguf(found[key]).path == min(
            p for p in _paths(v.files) if p.endswith(".gguf"))


def test_a_scan_reads_the_header_too(tmp_path):
    folder = tmp_path / "hf/org/m-GGUF"
    folder.mkdir(parents=True)
    (folder / "m-engram-Q8_0.gguf").write_bytes(_header(1))
    (folder / "m-engram-Q4_K_M.gguf").write_bytes(_header(911))
    [found] = scan.scan_tier(tmp_path, set())
    assert [f.path for f in found.files] == ["m-engram-Q4_K_M.gguf"]
    assert scan.first_gguf(found).path == "m-engram-Q4_K_M.gguf"


def test_a_no_ple_build_is_scanned_and_imported_with_its_table(env):  # noqa: F811
    client, worker, hub, root = env
    data = {"no-ple-m-Q4_K_M.gguf": b"m" * 3000, "ple-m-Q8_0.gguf": b"t" * 1000}
    hub.repos["org/m-PLE-GGUF"] = {REV: {**data, "ple-m-BF16.gguf": b"T" * 1800}}
    for name, content in data.items():
        target = root / "flash/hf/org/m-PLE-GGUF" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    tier = next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == "flash")
    assert client.post("/api/scans", json={"tier_id": tier}).status_code == 201
    worker.tick()
    [f] = client.get("/api/found").json()
    assert f["key"] == "Q4_K_M"
    r = client.post(f"/api/found/{f['id']}/import", json={"alias": "found"})
    assert r.status_code == 201, r.text
    assert _lock(client, "found") == sorted(data)
    worker.tick()
    assert _artifact(client, "found")["copies"][0]["state"] == "verified"


def _roles(repo, paths):
    return gguf_roles.assign(paths, repo=repo)


def test_an_entry_knows_its_model():
    assert _roles(INSIDE, INSIDE_FILES[:1]).main == INSIDE_FILES[0]
    assert _roles(NAMED, NAMED_FILES[:2]).main == NAMED_FILES[0]
    for repo, pair in ((PLE, [PLE_MODELS[0], PLE_TABLES[0]]),
                       (RCO, [RCO_MODELS[0], RCO_TABLES[0]]),
                       (SPLIT, [SPLIT_MODELS[0], SPLIT_TABLES[0]])):
        roles = _roles(repo, pair)
        assert roles.main == pair[0] and roles.files[Role.table] == (pair[1],)
    # By name alone a lone table is never passed off as a model.
    assert _roles("org/m-GGUF", ["m-engram-Q8_0.gguf"]).main is None


def test_a_draft_of_a_model_so_named_is_a_draft():
    draft = [f"dflash-{Q}-Engram-Q8_0.gguf"]
    assert draft_detect.detect(None, NAMED, None, "gguf", draft) is not None


@pytest.mark.parametrize("repo, paths, files", [
    (NAMED, NAMED_FILES, NAMED_FILES[:2]),
    (PLE, [*PLE_MODELS, *PLE_TABLES], [PLE_MODELS[0], PLE_TABLES[4]]),
    # Made before tables were told apart: one BF16 variant held both.
    (PLE, [*PLE_MODELS, *PLE_TABLES], [PLE_MODELS[0], PLE_TABLES[0]]),
    (RCO, [*RCO_MODELS, *RCO_TABLES], [RCO_MODELS[0], RCO_TABLES[1]]),
    (SPLIT, [*SPLIT_MODELS, *SPLIT_TABLES], [SPLIT_MODELS[0], SPLIT_TABLES[1]])])
def test_the_update_check_keeps_an_entrys_files(repo, paths, files):
    src, _ = _source(repo, paths, TimeoutError())
    detail = src.repo_detail(repo)
    label = next(k for k, v in _variants(repo, paths).items() if files[0] in _paths(v.files))
    art = Artifact(alias="m", repo=repo, format="gguf", quantization=label, include=files)
    assert sorted(variant_for(art, detail.variants).include) == sorted(files)
