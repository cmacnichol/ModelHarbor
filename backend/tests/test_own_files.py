"""An entry follows its own separate model files (issue 473; docs/tiering.md, "An entry's own
model files"): what the source adds beside them is no update and is never fetched, by hand, by
the rule or over MCP; only a Download takes it. The listings with real names are cut from the
repositories named."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_apply_updates import (
    CONFIG,
    NEW,
    OLD,
    REPO,
    REV,
    REV2,
    _check,
    _copies,
    _current,
    _install,
    _jobs,
    _make,
    _run,
    _set,
    _tier,
    sha,
)
from test_apply_updates import Hub as OneVariant
from test_mcp_writes import _tool

from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile, Copy, TransferJob
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo
from modelharbor.sources.variants import RepoFile, group_variants

MAIN, OTHER = "m-Q4.gguf", "m-UD-Q4.gguf"
MORE = b"u" * 2000
ON = ("ssd", "flash", "archive")


# ------------------------------------------------------------------ listings (pure)
def _detail(files: dict[str, tuple[int, str]], rev: str = REV2) -> ModelDetail:
    def info(fs):
        return [FileInfo(**f.__dict__) for f in fs]

    rows = [RepoFile(path=p, size=s, sha256=h) for p, (s, h) in files.items()]
    return ModelDetail(
        summary=ModelSummary(repo=REPO), revision=rev, license="mit",
        variants=[VariantInfo(key=v.key, format=v.format, quantization=v.quantization,
                              total_bytes=v.total_bytes, fit="fits", files=info(v.files),
                              dependencies=info(v.dependencies), include=v.include,
                              tables=[dict(f.__dict__) for f in v.tables],
                              projectors=[dict(f.__dict__) for f in v.projectors])
                  for v in group_variants(REPO, rows, [])])


def _entry(files: dict[str, tuple[int, str]], quant: str, include=None) -> Artifact:
    art = Artifact(alias="m", repo=REPO, format="gguf", quantization=quant, revision=REV,
                   include=sorted(files) if include is None else include)
    art.files = [ArtifactFile(path=p, size=s, sha256=h) for p, (s, h) in files.items()]
    return art


def _looked(lock, now, quant="Q4", **kw):
    """(the paths that changed, the paths of the other versions) against the newer listing."""
    art, detail = _entry(lock, quant, **kw), _detail(now)
    v, others = updates.own_files(art, updates.variant_for(art, detail.variants), detail)
    return updates.changed_files(art, v), [o["path"] for o in others]


def X(n: int, size: int = 100) -> tuple[int, str]:  # noqa: N802
    return size, f"{n:064x}"


def test_another_build_of_the_model_is_another_version_and_no_update():
    """unsloth/Qwen3-Coder-Next-GGUF, 8df0b784 -> ce09c67b, Q3_K_M."""
    lock = {"Qwen3-Coder-Next-Q3_K_M.gguf": X(1, 38322487328)}
    now = lock | {"Qwen3-Coder-Next-UD-Q3_K_M.gguf": X(2, 35937513472)}
    art, detail = _entry(lock, "Q3_K_M"), _detail(now)
    v, others = updates.own_files(art, updates.variant_for(art, detail.variants), detail)
    assert updates.changed_files(art, v) == []
    assert others == [{"path": "Qwen3-Coder-Next-UD-Q3_K_M.gguf", "size": 35937513472,
                       "parts": 1}]
    assert (v.total_bytes, v.include) == (38322487328, ["Qwen3-Coder-Next-Q3_K_M.gguf"])


# What knifeayumu/LLM_Collection added to its Q8_0 files between the two commits.
ADDED_B = """
Coomand-R-35B-v1-Q8_0 Fimbulvetr-11B-v2-Test-14.q8_0 Fimbulvetr-11B-v2.1-16K.Q8_0
Gemmasutra-9B-v1c-Q8_0 Gemmasutra-Pro-27B-v1i-Q8_0 L3-8B-Lunaris-v1-Q8_0 L3-8B-Stheno-v3.2-Q8_0
L3-8B-Sunfall-v0.4-Stheno-v3.2-Q8_0-imat L3-8B-sunfall-v0.4-stheno-v3.2.Q8_0
L3.1-8B-sunfall-v0.6.1-dpo.Q8_0 LemonKunoichiWizardV3.Q8_0 LemonWizardv3.Q8_0
LemonadeRP-4.5.3.Q8_0 Llama-3SOME-8B-v2-Q8_0 Moistral-11B-v3-Q8_0 NemoReRemix-12B-q8_0
NemoRemix-12B-q8_0 Star-Command-R-32B-v1-Q8_0 WizardLM-2-7B.Q8_0 c4ai-command-r-v01.Q8_0
gemma-2-9b-it-Q8_0 kunoichi-dpo-v2-7b.Q8_0 llama3-8b-cunnygpt-16bit-q8_0
"""
ADDED_C = """
Chronos-Gold-12B-1.0-Q8_0 Codestral-22B-v0.1-Q8_0 Cydonia-22B-v1a-Q8_0
Meta-Llama-3.1-8B-Instruct-Q8_0 Mistral-Nemo-Instruct-2407-Q8_0
Mistral-Small-Instruct-2409-Q8_0 NemoMix-Unleashed-12B-Q8_0 Qwen2.5-32B-Instruct-Q8_0
Rocinante-12B-v1-Q8_0 Rocinante-12B-v1-nemo-sunfall-v0.6.1-SLERP-Q8_0 Rocinante-12B-v1.1-Q8_0
Sunfall-NemoMix-Unleashed-12B-v0.6.1-Q8_0 Theia-21B-v1-Q8_0 Theia-21B-v2b-Q8_0
c4ai-command-r-08-2024-Q8_0 gemma-2-27b-it-Q8_0 magnum-12b-v2-q8_0 nemo-sunfall-v0.6.1-Q8_0
"""


def test_a_collection_that_grows_fetches_none_of_the_new_models():
    """knifeayumu/LLM_Collection, 896b1c23 -> f5e972de, Q8_0: 6 files, then 47."""
    names = ("Erosumika-7B.q8_0", "Llama-3-Lumimaid-8B-v0.1-OAS.q8_0",
             "Llama-3-Soliloquy-8B-v2.Q8_0", "Llama-3some-8B-v1-rc1-Q8_0",
             "neural-chat-7b-v3-1-16k-q8_0", "neural-chat-7b-v3-16k-q8_0")
    lock = {f"Unused/{n}.gguf": X(i) for i, n in enumerate(names)}
    paths = [f"2024b/{n}.gguf" for n in ADDED_B.split()]
    paths += [f"2024c/{n}.gguf" for n in ADDED_C.split()]
    added = {p: X(100 + i) for i, p in enumerate(paths)}
    assert len(added) == 41
    changed, others = _looked(lock, lock | added, "Q8_0")
    assert changed == [] and others == sorted(added)


def test_a_changed_file_is_an_update_of_that_file_alone():
    assert _looked({MAIN: X(1)}, {MAIN: X(2), OTHER: X(3)}) == ([MAIN], [OTHER])


@pytest.mark.parametrize("path", ["new/m-v2-Q4.gguf", "m-Q5_K_M.gguf"])
def test_a_renamed_file_is_followed_by_its_content(path):
    """In its own quantization, and when its new name says another one."""
    changed, others = _looked({MAIN: X(1)}, {path: X(1), OTHER: X(3)})
    assert changed == sorted([MAIN, path]) and OTHER not in changed
    assert others == ([OTHER] if "Q4" in path else [])


def test_a_renamed_numbered_set_is_followed_as_a_whole():
    lock = {f"m-Q4-0000{i}-of-00002.gguf": X(i) for i in (1, 2)}
    moved = {f"Q4/m-Q4-0000{i}-of-00002.gguf": X(i) for i in (1, 2)}
    assert _looked(lock, moved) == (sorted(lock | moved), [])
    with pytest.raises(updates.FilesGone):   # one part is not the set
        _looked(lock, dict(list(moved.items())[1:]))


def test_a_file_gone_with_its_content_is_said_and_not_replaced():
    with pytest.raises(updates.FilesGone, match="no longer has m-Q4.gguf") as e:
        _looked({MAIN: X(1)}, {OTHER: X(3)})
    assert [o["path"] for o in e.value.others] == [OTHER]


def test_a_numbered_set_in_another_number_of_parts_is_the_same_set():
    def parts(n, base):
        return {f"m-Q4-{i:05d}-of-{n:05d}.gguf": X(base + i) for i in range(1, n + 1)}

    for before, now in ((parts(3, 0), parts(2, 10)), (parts(2, 0), {MAIN: X(9)}),
                        ({MAIN: X(9)}, parts(2, 0))):
        assert _looked(before, now | {OTHER: X(50)}) == (sorted(before | now), [OTHER])
    # Beside the old form, the new one is another version; half uploaded, it is not followed.
    assert _looked({MAIN: X(9)}, {MAIN: X(9)} | parts(2, 0)) == (
        [], ["m-Q4-00001-of-00002.gguf"])
    with pytest.raises(updates.FilesGone):
        _looked({MAIN: X(9)}, dict(list(parts(3, 0).items())[1:]))


def test_an_entry_with_several_separate_files_follows_all_of_them():
    lock = {MAIN: X(1), OTHER: X(2)}
    assert _looked(lock, {MAIN: X(1), OTHER: X(5), "m-x-Q4.gguf": X(6)}) == (
        [OTHER], ["m-x-Q4.gguf"])
    with pytest.raises(updates.FilesGone, match=OTHER):
        _looked(lock, {MAIN: X(7)})


def test_a_wildcard_filter_still_decides():
    assert _looked({MAIN: X(1)}, {MAIN: X(1), OTHER: X(2)}, include=["*Q4*"]) == ([OTHER], [])


def test_projectors_tables_and_drafts_follow_the_rules_they_had():
    lock = {MAIN: X(1), "mmproj-F16.gguf": X(2)}
    assert _looked(lock, lock | {"mtp-m-Q4.gguf": X(3)}) == ([], [])
    main = {"m-Q8_0-main.gguf": X(1), "m-ngram-Q8_0.gguf": X(2)}
    now = main | {"m-Q8_0.gguf": X(3), "x-Q8_0-main.gguf": X(4)}   # takes the plain label
    assert _looked(main, now, "Q8_0") == ([], ["x-Q8_0-main.gguf"])


def test_a_strata_build_still_gets_every_file_of_its_pack():
    lock = {"m-Q4_K_M-trunk40.gguf": X(1), "pack-Q4_K_M/a.bin": X(2), "m-PLE-FP8.gguf": X(3)}
    assert _looked(lock, lock | {"pack-Q4_K_M/b.bin": X(4)}, "Q4_K_M") == (
        ["pack-Q4_K_M/b.bin"], [])


def test_a_gguf_folder_build_of_another_format_is_untouched():
    art = SimpleNamespace(include=[], files=[], repo=REPO, revision=REV)
    v = VariantInfo(key="default", format="mlx", quantization=None, total_bytes=0, fit=None,
                    files=[], dependencies=[], include=[])
    assert updates.own_files(art, v, _detail({})) == (v, [])


# ------------------------------------------------------------------ the whole way
class Hub(OneVariant):
    """Variants as the real source groups them; config.json goes with each."""

    def __init__(self) -> None:
        super().__init__()
        self.fetched: list[str] = []
        self.reads = 0

    def _detail(self, repo, revision):
        self.reads += 1
        rev = revision or list(self.commits)[-1]
        content = self.commits[rev]
        detail = _detail({p: (len(d), sha(d)) for p, d in content.items()
                          if p.endswith(".gguf")}, rev)
        config = content["config.json"]
        small = FileInfo(path="config.json", size=len(config),
                         blob_id=hashlib.sha1(config).hexdigest())
        for v in detail.variants:
            v.files.append(small)
            v.total_bytes += len(config)
        return detail

    def fetch(self, repo, revision, path, directory, progress):
        self.fetched.append(path)
        super().fetch(repo, revision, path, directory, progress)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("test_apply_updates.Hub", Hub)
    return _make(tmp_path)


def _adds(hub: Hub, rev: str = REV2, **files: bytes) -> None:
    """The source adds the other build, with `files` (by stem) changed, at `rev`."""
    hub.commits[rev] = hub.commits[REV] | {OTHER: MORE} | files


def _on(root, tier: str) -> set[str]:
    folder = root / tier / "hf" / "org" / "m-GGUF"
    return {p.name for p in folder.iterdir()} if folder.is_dir() else set()


def _paths(client) -> list[str]:
    return sorted(f["path"] for f in _current(client)["files"])


def _download(client, tier: str | None = None, rev: str | None = None):
    with new_session() as session:
        tier_id = _tier(session, tier).id if tier else None
    return client.post("/api/downloads", json={
        "repo": REPO, "variant": "Q4", "revision": rev, "tier_id": tier_id})


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("rev", [REV, REV2])
def test_the_rule_never_fetches_another_model_file(env, rev, held):
    """Added at a newer commit, or missing from the entry at its own (`files_to_add`)."""
    client, worker, hub, root = env
    old = _install(hub, ON, held=held)
    _adds(hub, rev)
    _set(client, update="auto")
    _run(worker)
    up = _current(client)["update"]
    assert (up["state"], up["files"]) == ("current", [])
    assert up["other_files"] == [{"path": OTHER, "size": len(MORE), "parts": 1}]
    assert (_current(client)["id"], _jobs(client), hub.fetched) == (old, [], [])
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 409
    assert _tool(client, "check_updates", model="m")["checked"][0]["update"][
        "other_files"] == up["other_files"]


@pytest.mark.parametrize("how", ["click", "rule", "approval"])
def test_only_the_changed_file_is_transferred(env, how):
    client, worker, hub, root = env
    old = _install(hub, ON)
    _adds(hub, **{MAIN: NEW})
    if how == "click":
        _check(client)
        assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 201
    else:
        _set(client, update="auto" if how == "rule" else "propose")
        worker.tick()
    if how == "approval":
        [job] = client.get("/api/jobs").json()["jobs"]
        assert "1 file changed" in job["reason"]
        assert client.post(f"/api/jobs/{job['id']}/approve").status_code == 200
    _run(worker)
    cur = _current(client)
    assert (cur["revision"], _paths(client)) == (REV2, ["config.json", MAIN])
    assert cur["total_bytes"] == len(NEW) + len(CONFIG)
    assert [o["path"] for o in cur["update"]["other_files"]] == [OTHER]
    assert hub.fetched == [MAIN]
    assert all(_on(root, t) == {MAIN, "config.json"} for t in ON)


def test_a_renamed_file_replaces_the_old_name_everywhere(env):
    client, worker, hub, root = env
    _install(hub, ON)
    hub.commits[REV2] = {"m-v1-Q4.gguf": OLD, "config.json": CONFIG, OTHER: MORE}
    _set(client, update="auto")
    _run(worker)
    assert _paths(client) == ["config.json", "m-v1-Q4.gguf"]
    assert all(_on(root, t) == {"m-v1-Q4.gguf", "config.json"} for t in ON)
    assert hub.fetched == ["m-v1-Q4.gguf"]   # the agent keeps a file by its path only


def test_a_file_renamed_to_another_quantization_takes_that_label(env):
    client, worker, hub, _ = env
    _install(hub, ("flash",))
    hub.commits[REV2] = {"m-Q5_K_M.gguf": OLD, "config.json": CONFIG, OTHER: MORE}
    _set(client, update="auto")
    _run(worker)
    assert (_current(client)["quantization"], _paths(client)) == (
        "Q5_K_M", ["config.json", "m-Q5_K_M.gguf"])


def test_a_file_gone_from_the_source_keeps_its_copies(env):
    client, worker, hub, root = env
    old = _install(hub, ON)
    hub.commits[REV2] = {OTHER: MORE, "config.json": CONFIG}
    _set(client, update="auto")
    _run(worker)
    up = _current(client)["update"]
    assert up["state"] == "error" and MAIN in up["error"] and "copies stay" in up["error"]
    assert [o["path"] for o in up["other_files"]] == [OTHER]
    assert (_jobs(client), hub.fetched, _current(client)["id"]) == ([], [], old)
    assert _copies(client) == {"m": dict.fromkeys(ON, "verified")}
    assert all(MAIN in _on(root, t) for t in ON)


@pytest.mark.parametrize("rev, gone", [(REV2, False), (REV, False), (REV2, True)])
def test_an_update_recorded_before_is_corrected(env, rev, gone):
    """Recorded by an older version because of the added file: the rule corrects it with one
    read when it is not checked again yet, and the next check does as well."""
    client, _, hub, _ = env
    art = _install(hub, ("flash",))
    _adds(hub, rev)
    if gone:
        del hub.commits[rev][MAIN]

    def record():
        with new_session() as session:
            row = session.get(Artifact, art)
            row.update_state, row.update_revision, row.update_files = "available", rev, [OTHER]
            row.update_others, row.model_type = None, "text"
            row.update_checked_at = updates.dt.datetime.now(updates.dt.UTC)
            session.commit()

    from modelharbor.tiers import apply_update
    wanted = "error" if gone else "current"
    record()
    assert client.post(f"/api/catalog/artifacts/{art}/update").status_code == 409
    _set(client, update="auto")
    hub.reads = 0
    for _ in range(3):
        with new_session() as session:
            assert apply_update.run(session, hub) == []
    assert hub.reads == 1 and _current(client)["update"]["state"] == wanted
    record()
    _check(client)
    up = _current(client)["update"]
    assert (up["state"], [o["path"] for o in up["other_files"]]) == (wanted, [OTHER])
    assert _jobs(client) == [] and hub.fetched == []


def test_a_proposal_for_an_added_file_is_withdrawn(env):
    client, worker, hub, _ = env
    art = _install(hub, ("flash",))
    _adds(hub)
    with new_session() as session:
        row = session.get(Artifact, art)
        flash = session.scalars(select(Copy)).one().tier
        session.add(TransferJob(op="download", artifact=row, tier=flash, rule="update",
                                revision=REV2, state="proposed", reason="x"))
        session.commit()
    _set(client, update="propose")
    _run(worker)
    assert [j[-1] for j in _jobs(client)] == ["cancelled"]


def test_a_commit_the_alias_had_comes_back_without_the_other_file(env):
    """An older version updated to both files and the user went back: the next update leaves
    the second one out, whatever lock that commit had."""
    client, worker, hub, root = env
    old = _install(hub, ("flash",))
    _adds(hub, **{MAIN: NEW})
    with new_session() as session:
        both = Artifact(alias="m", repo=REPO, format="gguf", quantization="Q4", revision=REV2,
                        superseded_by_id=old, include=[MAIN, OTHER],
                        total_bytes=len(NEW) + len(MORE) + len(CONFIG))
        both.files = [ArtifactFile(path=p, size=len(d), sha256=sha(d))
                      for p, d in hub.commits[REV2].items()]
        session.add(both)
        session.commit()
        had = both.id
    _set(client, update="auto")
    _run(worker)
    cur = _current(client)
    assert (cur["id"], cur["total_bytes"]) == (had, len(NEW) + len(CONFIG))
    assert _paths(client) == ["config.json", MAIN] and hub.fetched == [MAIN]


# ------------------------------------------------------------------ Download takes them all
def _lacks(client, rev: str | None = None) -> list[str]:
    url = f"/api/sources/hf/models/{REPO}" + (f"?revision={rev}" if rev else "")
    v = next(v for v in client.get(url).json()["variants"] if v["key"] == "Q4")
    return [f["path"] for f in v["library_lacks"]]


def test_download_at_the_same_commit_adds_the_file_to_every_copy(env):
    client, worker, hub, root = env
    old = _install(hub, ON, held=True)
    _adds(hub, REV)
    _check(client)
    assert _lacks(client) == [OTHER]
    r = _download(client, "flash")
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["id"], r.json()["job"]["op"]) == (old, "repair")
    assert _lacks(client) == [] and _current(client)["update"]["other_files"] == []
    assert _download(client, "flash").status_code == 409   # nothing more to add
    _run(worker)
    assert all(_on(root, t) == {MAIN, OTHER, "config.json"} for t in ON)
    assert hub.fetched == [OTHER]
    assert {j[-1] for j in _jobs(client)} == {"done"}
    assert _current(client)["total_bytes"] == len(OLD) + len(MORE) + len(CONFIG)


def test_download_to_a_tier_without_a_copy_adds_it_there_too(env):
    client, worker, hub, root = env
    _install(hub, ("flash",))
    _adds(hub, REV)
    r = _download(client, "fast")
    assert (r.status_code, r.json()["job"]["op"], r.json()["job"]["tier"]) == (
        201, "download", "fast")
    _run(worker)
    assert all(_on(root, t) == {MAIN, OTHER, "config.json"} for t in ("fast", "flash"))


def test_download_at_a_newer_commit_takes_them_all(env):
    client, worker, hub, root = env
    _install(hub, ("flash",))
    _adds(hub)
    assert _lacks(client) == [OTHER] and _lacks(client, REV) == []
    assert _download(client, "flash").status_code == 201
    _run(worker)
    assert (_current(client)["revision"], _paths(client)) == (
        REV2, ["config.json", MAIN, OTHER])
    assert hub.fetched == [OTHER]   # the one it has is kept
    hub.commits["c" * 40] = hub.commits[REV2] | {"m-3-Q4.gguf": b"3"}
    _check(client)   # from now on both are its own
    up = _current(client)["update"]
    assert (up["state"], [o["path"] for o in up["other_files"]]) == ("current", ["m-3-Q4.gguf"])


def test_files_larger_than_the_room_of_a_tier_are_refused_and_nothing_changes(env):
    client, _, hub, _ = env
    _install(hub, ("ssd", "flash"))
    _adds(hub, REV)
    with new_session() as session:
        _tier(session, "ssd").budget_gb = (len(OLD) + len(CONFIG) + 100) / 1e9
        session.commit()
    r = _download(client, "flash")
    assert r.status_code == 409 and "ssd has" in r.json()["detail"]
    assert _paths(client) == ["config.json", MAIN] and _jobs(client) == []


def test_download_keeps_a_wildcard_filter_at_the_same_commit(env):
    client, _, hub, _ = env
    art = _install(hub, ("flash",))
    with new_session() as session:
        session.get(Artifact, art).include = ["m-Q*.gguf", "config.json"]
        session.commit()
    _adds(hub, REV)
    assert _lacks(client) == [] and _download(client, "flash").status_code == 409


def test_a_request_over_mcp_leaves_them_out_and_says_so(env):
    client, _, hub, _ = env
    _install(hub, ("flash",))
    _adds(hub, REV)
    out = _tool(client, "request_download", repo=REPO, variant="Q4", tier="fast")
    assert "1 other model file of the variant is not included" in out["reason"]
    assert out["size_bytes"] == len(OLD) + len(CONFIG) and _paths(client) == [
        "config.json", MAIN]
