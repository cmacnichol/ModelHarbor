"""Import existing models: scan a tier -> found models -> match -> import -> verified copy
in the library layout. Driven through the HTTP API and worker passes, with a fake source and
temporary tier folders."""

from __future__ import annotations

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_downloads import (
    CONFIG,
    FOLDER,
    PROJECTOR,
    REV,
    REV2,
    WEIGHTS,
    Hub,
    _artifact,
    _copies,
    _job,
    _start,
    _tier_id,
    _tiers,
    sha,
)
from test_gguf import STR, U32, header, model

from modelharbor.agent import scan as scanner
from modelharbor.agent.local import Worker
from modelharbor.agent.transfer import long_path
from modelharbor.app import create_app
from modelharbor.catalog.models import Artifact, ArtifactFile
from modelharbor.config import Settings
from modelharbor.db import new_session
from modelharbor.sources.base import (
    FileInfo,
    ModelDetail,
    ModelSummary,
    SourceGated,
    SourceNotFound,
    SourceUnavailable,
    VariantInfo,
)

REPO = "org/m-GGUF"
MLX = "org/chat-MLX-8bit"


class Source(Hub):
    """The download tests' hub, plus what matching needs: unknown repositories, a commit
    history and search."""

    def __init__(self) -> None:
        super().__init__()
        self.known = {REPO}
        self.history = [REV]                      # newest first
        self.at: dict[str, dict[str, bytes]] = {}  # content at older commits
        self.results: list[str] = []              # what search returns
        self.queries: list[str] = []              # what was searched for
        self.down = False
        self.read: list[str | None] = []          # the commits detail was asked for
        self.limits: list[int | None] = []        # the limits revisions was asked for
        self.unhashed: set[str] = set()   # commits whose weights the source lists no sha256 for

    def detail(self, repo, revision, memory_budget_gb):
        if self.down:
            raise SourceUnavailable("the source is unreachable")
        self.read.append(revision)
        if repo == MLX:
            data = self.at[revision or self.revision]
            files = [FileInfo(path=k, size=len(v),
                              sha256=None if revision in self.unhashed else sha(v))
                     for k, v in data.items()]
            variant = VariantInfo(key="default", format="mlx", quantization="8bit",
                                  total_bytes=sum(map(len, data.values())), fit="fits",
                                  files=files, dependencies=[], include=list(data))
            return ModelDetail(summary=ModelSummary(repo=repo), revision=revision or self.revision,
                               variants=[variant], license="mit")
        if repo not in self.known:
            raise SourceNotFound(f"{repo} not found", repo)
        now = self.content
        self.content = self.at.get(revision, now)
        if repo != REPO:   # another repository holds other files
            self.content = {k: v + b"!" for k, v in now.items()}
        try:
            d = super().detail(repo, revision, memory_budget_gb)
        finally:
            self.content = now
        if revision in self.unhashed:   # stored without LFS: no sha256 at the source
            for v in d.variants:
                for f in (*v.files, *v.dependencies):
                    f.sha256 = None
        return d

    def revisions(self, repo, limit=None):
        if self.down:
            raise SourceUnavailable("the source is unreachable")
        self.limits.append(limit)
        return list(self.history)[:limit]

    def search(self, query, fmt, sort, limit, max_gb=None):
        self.queries.append(query)
        return [ModelSummary(repo=r) for r in self.results]


def _make(tmp_path, tiers=None, enabled: bool = True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    s = Settings(database_url=database_url(tmp_path),
                 tiers=tiers or _tiers(tmp_path))
    s.llm.enabled = False
    for t in s.tiers:   # the local agent works on this machine's tiers, not another host's
        t.local_agent = enabled and t.host == "local"
    hub = Source()
    app = create_app(s)
    app.state.hf = hub
    # These tests move aliases between commits on purpose: the update rule (automatic by
    # default) would update them to the source's newest commit on a worker pass.
    from modelharbor.tiers import automation as auto_settings

    with new_session() as session:
        auto_settings.save(session, auto_settings.Automation(update="off"))
    return TestClient(app), Worker(s, fetch=hub.fetch, source=hub), hub, tmp_path


@pytest.fixture
def env(tmp_path):
    return _make(tmp_path)


Q4 = {"m-Q4.gguf": WEIGHTS, "config.json": CONFIG, "mmproj.gguf": PROJECTOR}


def _put(root, tier: str, folder: str, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        target = root / tier / folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _scan(client, worker, tier: str = "flash") -> dict:
    r = client.post("/api/scans", json={"tier_id": _tier_id(client, tier)})
    assert r.status_code == 201, r.text
    worker.tick()
    return next(s for s in client.get("/api/scans").json() if s["id"] == r.json()[0]["id"])


def _found(client, **params) -> list[dict]:
    return client.get("/api/found", params=params).json()


def _tree(root) -> dict[str, bytes]:
    """Every file under root but the database and the tier marker (an agent writes the
    marker before its first job on a tier; it is not a model file)."""
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file() and p.suffix != ".db" and p.name != ".modelharbor-tier"}


# ------------------------------------------------------------------ scan
def test_a_scan_lists_a_model_found_on_the_tier_and_changes_no_file(env):
    client, worker, _, root = env
    _put(root, "flash", "lmstudio/m-GGUF", Q4)
    before = _tree(root)
    scan = _scan(client, worker)
    assert (scan["state"], scan["tier"], scan["found"]) == ("done", "flash", 1)
    [f] = _found(client)
    assert (f["tier"], f["path"], f["key"], f["format"], f["quantization"], f["state"]) == (
        "flash", "lmstudio/m-GGUF", "Q4", "gguf", "Q4", "new")
    assert f["total_bytes"] == len(WEIGHTS) + len(PROJECTOR)
    assert sorted(x["path"] for x in f["files"]) == ["m-Q4.gguf", "mmproj.gguf"]
    assert _tree(root) == before


def test_scan_preserves_and_flags_an_existing_nonportable_folder(env):
    client, worker, _, root = env
    # Older agents could create this directory through an extended Windows path.
    folder = long_path(root) / "flash" / "trail."
    folder.mkdir(parents=True)
    file = folder / "m-Q4.gguf"
    file.write_bytes(WEIGHTS)
    try:
        assert _scan(client, worker)["found"] == 1
        [found] = _found(client)
        assert found["path"] == "trail." and "trailing" in found["filename_problem"]
        assert file.read_bytes() == WEIGHTS
    finally:
        file.unlink()
        folder.rmdir()


def test_a_scan_skips_copies_the_catalog_knows_and_download_staging(env):
    client, worker, hub, root = env
    _start(client)
    hub.fail = "mmproj.gguf"      # leaves the staging folder behind
    worker.tick()
    assert _found(client) == [] and _scan(client, worker)["found"] == 0
    client.post(f"/api/jobs/{_start_job_id(client)}/retry")
    worker.tick()   # the download verifies, then its archive copy follows (issue 34)
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    assert _scan(client, worker)["found"] == 0


def _start_job_id(client) -> int:
    return client.get("/api/jobs").json()["jobs"][0]["id"]


def test_a_rescan_updates_the_list_and_drops_what_is_gone(env):
    client, worker, _, root = env
    _put(root, "flash", "a/one", {"one-Q4.gguf": b"1" * 10})
    _scan(client, worker)
    first = _found(client)[0]["id"]
    _put(root, "flash", "a/two", {"two-Q8.gguf": b"2" * 20})
    assert _scan(client, worker)["found"] == 2
    assert sorted((f["path"], f["id"] == first) for f in _found(client)) == [
        ("a/one", True), ("a/two", False)]
    (root / "flash" / "a" / "one" / "one-Q4.gguf").unlink()
    _scan(client, worker)
    assert [f["path"] for f in _found(client)] == ["a/two"]


def test_with_the_local_agent_off_a_scan_waits_even_when_the_folder_is_readable(tmp_path):
    client, worker, _, root = _make(tmp_path, enabled=False)
    _put(root, "flash", "a/one", {"one-Q4.gguf": b"1" * 10})
    scan = _scan(client, worker)
    assert scan["state"] == "waiting" and "no agent works on flash" in scan["detail"]
    assert _found(client) == []
    assert all(t["has_agent"] is False for t in client.get("/api/tiers").json())


def test_the_local_agent_is_enabled_per_tier_on_the_tiers_page(tmp_path):
    client, worker, _, root = _make(tmp_path, enabled=False)
    _put(root, "flash", "a/one", {"one-Q4.gguf": b"1" * 10})
    assert client.get("/api/jobs").json()["local_agent"] is None
    waiting = _scan(client, worker)
    assert waiting["state"] == "waiting" and "tick Local agent for flash" in waiting["detail"]

    # Enabled for the tier, the same worker takes the waiting scan up: no restart.
    flash = _tier_id(client, "flash")
    r = client.patch(f"/api/tiers/{flash}", json={"local_agent": True})
    assert r.status_code == 200 and r.json()["local_agent"] and r.json()["has_agent"]
    assert {t["name"]: t["has_agent"] for t in client.get("/api/tiers").json()} == {
        "ssd": False, "flash": True, "archive": False}
    assert client.get("/api/jobs").json()["local_agent"] == "flash"
    worker.tick()
    [scan] = client.get("/api/scans").json()
    assert (scan["id"], scan["state"], scan["found"]) == (waiting["id"], "done", 1)

    # Cleared again, scans of the tier wait; a change that leaves the field out keeps it.
    client.patch(f"/api/tiers/{flash}", json={"local_agent": False})
    assert client.patch(f"/api/tiers/{flash}", json={"budget_gb": 5}).json()["local_agent"] is False
    assert _scan(client, worker)["state"] == "waiting"


def test_a_scan_of_another_hosts_tier_waits_until_the_agent_works_for_that_host(tmp_path):
    tiers = _tiers(tmp_path, host="nas")
    client, worker, _, root = _make(tmp_path, tiers)   # no tier has the local agent
    _put(root, "flash", "a/one", {"one-Q4.gguf": b"1" * 10})
    scan = _scan(client, worker)
    assert scan["state"] == "waiting" and "no agent works on flash" in scan["detail"]
    assert _found(client) == []
    # Asking again keeps the same scan waiting.
    assert _scan(client, worker)["id"] == scan["id"]
    # The share is mounted here: with the local agent enabled for the tier, the waiting
    # scan is taken up.
    client.patch(f"/api/tiers/{_tier_id(client, 'flash')}", json={"local_agent": True})
    worker.tick()
    [after] = client.get("/api/scans").json()
    assert (after["id"], after["state"], after["found"]) == (scan["id"], "done", 1)


def test_a_scan_fails_when_the_agents_own_tier_folder_is_missing(env):
    client, worker, _, _ = env
    scan = _scan(client, worker, "ssd")   # nothing ever created the folder
    assert scan["state"] == "failed" and "not there" in scan["detail"]
    assert all(t["has_agent"] is True for t in client.get("/api/tiers").json())


def test_a_scan_can_be_cancelled_before_it_runs(env):
    client, worker, _, root = env
    _put(root, "flash", "a/one", {"one-Q4.gguf": b"1" * 10})
    [scan] = client.post("/api/scans", json={"tier_id": _tier_id(client, "flash")}).json()
    r = client.post(f"/api/scans/{scan['id']}/cancel")
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    worker.tick()
    assert _found(client) == []
    assert client.post(f"/api/scans/{scan['id']}/cancel").status_code == 409
    assert client.post("/api/scans/999/cancel").status_code == 404


def test_a_running_scan_stops_when_cancelled_and_records_nothing(env, monkeypatch):
    client, worker, _, root = env
    _put(root, "flash", "a/one", {"one-Q4.gguf": b"1" * 10})
    [scan] = client.post("/api/scans", json={"tier_id": _tier_id(client, "flash")}).json()

    def cancel_midway(folder, check=None):   # the user cancels while the tier is listed
        assert client.post(f"/api/scans/{scan['id']}/cancel").status_code == 200
        return real(folder, check)

    real = scanner.list_tier   # the scanner both agents share
    monkeypatch.setattr(scanner, "list_tier", cancel_midway)
    worker.tick()
    [after] = client.get("/api/scans").json()
    assert after["state"] == "cancelled" and _found(client) == []


def test_a_scan_of_a_missing_folder_fails_with_the_reason(env):
    client, worker, _, root = env
    scan = _scan(client, worker, "ssd")   # nothing ever created the folder
    assert scan["state"] == "failed" and "ssd" in scan["detail"]
    assert client.post("/api/scans", json={"tier_id": 999}).status_code == 404


def test_every_tier_can_be_scanned_at_once(env):
    client, worker, _, root = env
    for tier in ("ssd", "flash", "archive"):
        _put(root, tier, "a/one", {"one-Q4.gguf": b"1" * 10})
    r = client.post("/api/scans", json={"all": True})
    assert r.status_code == 201 and len(r.json()) == 3
    worker.tick()
    assert sorted(f["tier"] for f in _found(client)) == ["archive", "flash", "ssd"]
    assert [f["tier"] for f in _found(client, tier_id=_tier_id(client, "ssd"))] == ["ssd"]


# ------------------------------------------------------------------ match
def _one(client, worker, tier: str = "flash") -> dict:
    _scan(client, worker, tier)
    [f] = _found(client)
    return f


def test_a_found_model_is_matched_to_the_repository_its_folder_names(env):
    client, worker, _, root = env
    _put(root, "flash", REPO, Q4)
    m = _one(client, worker)["match"]
    assert (m["confidence"], m["repo"], m["variant"], m["revision"], m["alias"]) == (
        "likely", REPO, "Q4", REV, None)
    assert m["reason"]


def test_a_loose_file_is_matched_by_searching_the_source(env):
    client, worker, hub, root = env
    hub.results = ["org/unrelated", REPO]
    hub.known.add("org/unrelated")
    _put(root, "flash", "", {"m-Q8.gguf": WEIGHTS * 2})
    f = _one(client, worker)
    assert (f["match"]["confidence"], f["match"]["repo"], f["match"]["variant"]) == (
        "likely", REPO, "Q8")
    assert [c["repo"] for c in f["candidates"]] == [REPO]   # a similar name is not a match


def test_a_match_names_the_registry_entry_it_would_attach_to(env):
    client, worker, _, root = env
    _start(client, alias="chat-small")
    client.post(f"/api/jobs/{_start_job_id(client)}/cancel")
    _put(root, "ssd", f"hf/{REPO}", Q4)
    assert _one(client, worker, "ssd")["match"]["alias"] == "chat-small"


def test_a_match_shows_the_licence_at_the_source(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    assert _one(client, worker)["match"]["license"] == "mit"


def _mlx_history(env, *, ambiguous=False):
    client, worker, hub, root = env
    old = {"model.safetensors": b"old weights", "config.json": CONFIG}
    hub.at = {REV: old, REV2: old | {"model.safetensors": b"new weights", "preset.json": b"{}"}}
    if ambiguous:
        hub.at["c" * 40] = old | {"model.safetensors": b"alt weights"}
    for revision in ([REV, "c" * 40, REV2] if ambiguous else [REV, REV2]):
        hub.revision = revision
        hub.content = hub.at[revision]
        hub.history = [revision, *(r for r in hub.history if r != revision)]
        r = _start(client, repo=MLX, variant="default", alias="chat")
        assert r.status_code == 201, r.text
        worker.tick()
    current = _artifact(client, "chat")
    r = client.patch(f"/api/catalog/artifacts/{current['id']}",
                     json={"assigned_tier_id": _tier_id(client, "flash")})
    assert r.status_code == 200
    _put(root, "ssd", MLX, old)
    return _one(client, worker, "ssd")


@pytest.mark.parametrize("bulk", [False, True])
def test_mlx_import_matches_the_only_complete_older_lock(env, bulk):
    client, worker, _, _ = env
    f = _mlx_history(env)
    assert (f["match"]["confidence"], f["match"]["revision"]) == ("likely", REV)
    current = _artifact(client, "chat")
    label = f"chat@{REV[:8]}"
    assert "ssd" not in _copies(client, label)
    if bulk:
        [item] = client.post("/api/found/import", json={"ids": [f["id"]]}).json()
        assert item["ok"] and item["artifact"] == label
    else:
        assert _import(client, f["id"]).status_code == 201
    assert _copies(client, label)["ssd"] == "transferring"
    worker.tick()
    assert _copies(client, label)["ssd"] == "verified"
    assert _artifact(client, label)["superseded"]
    for field in ("revision", "assigned_tier", "copies"):
        assert _artifact(client, "chat")[field] == current[field]


def test_ambiguous_mlx_locks_need_a_choice_and_do_not_block_a_valid_import(env):
    client, worker, hub, root = env
    f = _mlx_history(env, ambiguous=True)
    assert f["match"]["confidence"] == "repository"
    assert "Set match" in f["match"]["reason"]
    before = client.get("/api/jobs").json()["jobs"]
    assert _import(client, f["id"]).status_code == 422
    assert client.get("/api/jobs").json()["jobs"] == before
    hub.content, hub.revision = Hub().content, "d" * 40
    _put(root, "flash", REPO, Q4)
    _scan(client, worker)
    good = next(x for x in _found(client) if x["repo"] == REPO)
    bad, ok = client.post("/api/found/import", json={"ids": [f["id"], good["id"]]}).json()
    assert not bad["ok"] and "Set match" in bad["error"] and ok["ok"]
    assert _artifact(client, "chat")["revision"] == REV2
    chosen = client.post(f"/api/found/{f['id']}/match",
                         json={"repo": MLX, "variant": "default", "revision": REV})
    assert chosen.json()["match"]["revision"] == REV
    assert _import(client, f["id"]).status_code == 201
    worker.tick()
    assert _copies(client, f"chat@{REV[:8]}")["ssd"] == "verified"


def test_mlx_explicit_incomplete_match_refuses_import_and_hold_protects_alias(env):
    client, worker, _, root = env
    f = _mlx_history(env)
    before = _tree(root / "ssd")
    url = f"/api/found/{f['id']}/match"
    choice = {"repo": MLX, "variant": "default"}
    wrong = client.post(url, json=choice | {"revision": REV2}).json()["match"]
    assert wrong["confidence"] == "repository" and "preset.json" in wrong["reason"]
    assert _import(client, f["id"]).status_code == 422
    current = _artifact(client, "chat")
    client.patch(f"/api/catalog/artifacts/{current['id']}", json={"held": True})
    client.post(url, json=choice | {"revision": REV})
    refusal = _import(client, f["id"])
    assert refusal.status_code == 409 and refusal.json()["detail"]["held"]["requested"] == REV
    assert _tree(root / "ssd") == before
    assert _artifact(client, "chat")["revision"] == REV2


def test_mlx_unrelated_same_size_json_does_not_make_a_current_lock_fit(env):
    client, worker, _, root = env
    _put(root, "ssd", MLX, {"unrelated.json": b"[]"})
    assert _mlx_history(env)["match"]["revision"] == REV


@pytest.mark.parametrize("unchecked", [False, True])
def test_mlx_older_match_still_requires_agent_verification(env, unchecked):
    client, worker, hub, root = env
    f = _mlx_history(env)
    _put(root, "ssd", MLX, {"model.safetensors": b"new weights"})
    before = _tree(root / "ssd")
    assert _import(client, f["id"]).status_code == 201
    worker.tick()
    assert "sha256 mismatch" in _error(client, f["id"])
    assert _tree(root / "ssd") == before
    assert "ssd" not in _copies(client, f"chat@{REV[:8]}")
    if unchecked:
        rev3 = "3" * 40
        hub.history.append(rev3)
        hub.at[rev3] = hub.at[REV]
        hub.unhashed = {rev3}
    worker.tick()
    after = _one_found(client, f["id"])
    assert "preset.json" in after["hash_check"]["reason"]
    assert REV2[:8] in after["hash_check"]["reason"]
    assert after["match"]["confidence"] == "repository"
    h = after["hash_check"]
    assert "preset.json" in after["match"]["reason"]
    assert h["unchecked"] == int(unchecked)
    if unchecked:
        assert h["reason"].endswith("1 other commit could not be checked because the source "
                                    "lists no sha256 for one or more of these files.")
    else:
        assert "could not be checked" not in h["reason"]


def test_an_older_download_is_matched_to_the_commit_it_came_from(env):
    client, worker, hub, root = env
    old = Q4 | {"m-Q4.gguf": b"o" * 1000}
    hub.history, hub.at = [REV, REV2], {REV2: hub.content | old}
    _put(root, "flash", REPO, old)
    m = _one(client, worker)["match"]
    assert (m["confidence"], m["revision"]) == ("likely", REV2)


def test_files_that_fit_no_commit_match_the_repository_only(env):
    client, worker, _, root = env
    _put(root, "flash", REPO, Q4 | {"m-Q4.gguf": b"mine" * 3})
    m = _one(client, worker)["match"]
    assert (m["confidence"], m["repo"], m["revision"]) == ("repository", REPO, None)


def test_nothing_at_the_source_is_no_match_and_does_not_stop_the_others(env):
    client, worker, _, root = env
    _put(root, "flash", "me/tuned", {"tuned-Q4.gguf": b"t" * 64})
    _put(root, "flash", REPO, Q4)
    _scan(client, worker)
    by_path = {f["path"]: f["match"] for f in _found(client)}
    assert by_path["me/tuned"]["confidence"] == "none" and by_path["me/tuned"]["repo"] is None
    assert by_path[REPO]["confidence"] == "likely"


def test_matching_can_be_run_again_after_the_source_comes_back(env):
    client, worker, hub, root = env
    hub.down = True
    _put(root, "flash", REPO, Q4)
    f = _one(client, worker)
    assert f["match"]["confidence"] == "none" and "unreachable" in f["match"]["reason"]
    hub.down = False
    again = client.post(f"/api/found/{f['id']}/match", json={})
    assert again.status_code == 200 and again.json()["match"]["confidence"] == "likely"


def test_a_match_can_be_set_by_hand(env):
    client, worker, _, root = env
    _put(root, "flash", "", {"renamed.gguf": WEIGHTS * 2})
    f = _one(client, worker)
    assert f["match"]["confidence"] == "none"
    r = client.post(f"/api/found/{f['id']}/match", json={"repo": REPO, "variant": "Q8"})
    assert r.status_code == 200, r.text
    assert (r.json()["match"]["repo"], r.json()["match"]["variant"]) == (REPO, "Q8")
    assert client.post(f"/api/found/{f['id']}/match",
                       json={"repo": "org/nope"}).status_code == 404
    assert client.post("/api/found/999/match", json={}).status_code == 404


# ------------------------------------------------------------------ GGUF header hints
def _padded(data: bytes, size: int) -> bytes:
    assert len(data) <= size
    return data + b"\0" * (size - len(data))


def _headed(hub, **fields: str) -> bytes:
    """The hub's Q8 file, now with a GGUF header saying `fields` (dots for underscores in
    the key: general_name is general.name) and file type Q8_0. The hub serves these bytes,
    so sizes and hashes agree with its commit."""
    kvs = [(k.replace("_", ".", 1), STR, v) for k, v in fields.items()]
    data = _padded(header([*kvs, ("general.file_type", U32, 7)]), len(WEIGHTS) * 2)
    hub.content["m-Q8.gguf"] = data
    return data


HF_URL = f"https://huggingface.co/{REPO}"


def test_a_renamed_gguf_whose_header_names_its_repository_is_matched_by_size(env):
    """Acceptance: names-by-size and sizes agree with a commit of the repository the header
    names: a likely match, no search, and the import hashes and renames the file."""
    client, worker, hub, root = env
    data = _headed(hub, general_name="M chat", general_repo_url=HF_URL)
    _put(root, "flash", "", {"my-model.gguf": data})
    f = _one(client, worker)
    assert f["hint"] == {"name": "M chat", "basename": None, "file_type": "Q8_0",
                         "quantized_by": None, "repos": [REPO]}
    m = f["match"]
    assert (m["confidence"], m["repo"], m["variant"], m["revision"]) == ("likely", REPO, "Q8", REV)
    assert m["reason"].startswith(f"the GGUF header names {REPO}; file sizes agree")
    assert hub.queries == []

    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    worker.tick()
    assert _copies(client, r.json()["artifact"]["alias"]) == {"flash": "verified"}
    assert _tree(root / "flash") == {f"hf/{REPO}/m-Q8.gguf": data}


def test_a_header_repository_with_no_commit_that_fits_is_a_repository_only_match(env):
    """Acceptance: the repository the header names, but no commit's sizes agree."""
    client, worker, hub, root = env
    data = _padded(header([("general.source.repo_url", STR, HF_URL)]), 777)
    _put(root, "flash", "", {"my-model.gguf": data})
    m = _one(client, worker)["match"]
    assert (m["confidence"], m["repo"], m["revision"]) == ("repository", REPO, None)
    assert "header names" in m["reason"]


def test_a_header_with_a_name_and_no_repository_is_searched_by_that_name(env):
    """Acceptance: the header's name and quantized-by seed the search, not the file name."""
    client, worker, hub, root = env
    hub.results = [REPO]
    data = _headed(hub, general_name="M Chat 8B", general_quantized_by="org")
    _put(root, "flash", "", {"m-Q8.gguf": data})
    f = _one(client, worker)
    assert hub.queries == ["org/M-Chat-8B"]   # a likely hit: the name alone is not needed
    assert (f["match"]["confidence"], f["match"]["repo"]) == ("likely", REPO)

    hub.queries, hub.results = [], []
    assert client.post(f"/api/found/{f['id']}/match", json={}).status_code == 200
    assert hub.queries == ["org/M-Chat-8B", "M-Chat-8B"]


def test_a_training_run_name_falls_back_to_the_gguf_basename(env):
    client, worker, hub, root = env
    data = _headed(hub, general_name="M Chat 8B run 24", general_basename="M Chat",
                   general_quantized_by="org")
    _put(root, "flash", "", {"m-Q8.gguf": data})

    def search(query, fmts, sort, limit, max_gb=None):
        hub.queries.append(query)
        return [ModelSummary(repo=REPO)] if query == "M-Chat" and fmts == ["gguf"] else []

    hub.search = search
    found = _one(client, worker)
    assert hub.queries == ["org/M-Chat-8B-run-24", "M-Chat-8B-run-24", "M-Chat"]
    assert found["match"]["confidence"] == "likely"
    assert found["match"]["repo"] == REPO


def test_the_folder_comes_before_the_header_and_the_header_before_the_search(env):
    client, worker, hub, root = env
    hub.known.add("org/other")
    hub.results = ["org/searched"]
    data = _headed(hub, general_repo_url="https://huggingface.co/org/other")
    _put(root, "flash", REPO, {"m-Q8.gguf": data})
    f = _one(client, worker)
    assert [c["repo"] for c in f["candidates"]] == [REPO]   # the folder's commit fits
    assert hub.queries == []


@pytest.mark.parametrize("folder", [REPO, f"hf/{REPO}"])
def test_a_renamed_file_in_the_folder_of_the_repository_its_header_names_is_likely(env, folder):
    """The folder's check by name finds only the repository; the header's check by size of
    the same repository upgrades it, keeping one candidate for it."""
    client, worker, hub, root = env
    data = _headed(hub, general_repo_url=HF_URL)
    _put(root, "flash", folder, {"my-model.gguf": data})
    f = _one(client, worker)
    m = f["match"]
    assert (m["confidence"], m["repo"], m["variant"], m["revision"]) == ("likely", REPO, "Q8", REV)
    assert m["reason"].startswith(f"the GGUF header names {REPO}; file sizes agree")
    assert [c["repo"] for c in f["candidates"]] == [REPO]


def test_a_folder_naming_one_repository_and_a_header_naming_another(env):
    client, worker, hub, root = env
    hub.known.add("org/other")
    data = _headed(hub, general_repo_url=HF_URL)
    _put(root, "flash", "org/other", {"my-model.gguf": data})
    f = _one(client, worker)
    assert [(c["repo"], c["confidence"]) for c in f["candidates"]] == [
        (REPO, "likely"), ("org/other", "repository")]


def test_a_registry_entry_whose_lock_agrees_still_comes_first(env):
    """The header's repository leads to the registry entry, whose own lock decides, as a
    folder's repository does."""
    client, worker, hub, root = env
    weights = _padded(header([("general.repo_url", STR, HF_URL)]), len(WEIGHTS))
    hub.content["m-Q4.gguf"] = weights
    _start(client, alias="chat-small")
    client.post(f"/api/jobs/{_start_job_id(client)}/cancel")
    _as_provisioned("chat-small", revision=REV2)   # not the source's newest commit
    _put(root, "flash", "stuff", Q4 | {"m-Q4.gguf": weights})
    m = _one(client, worker)["match"]
    assert (m["confidence"], m["alias"], m["revision"]) == ("likely", "chat-small", REV2)
    assert "registry entry chat-small" in m["reason"]


def test_a_truncated_or_non_gguf_file_does_not_fail_the_scan(env):
    """Acceptance: a broken `.gguf` is reported with no hint."""
    client, worker, _, root = env
    _put(root, "flash", "a/broken", {"broken-Q4.gguf": model()[:40]})
    _put(root, "flash", "a/other", {"other-Q8.gguf": b"not a gguf file at all"})
    _put(root, "flash", "a/empty", {"empty-Q2.gguf": b""})
    scan = _scan(client, worker)
    assert (scan["state"], scan["found"]) == ("done", 3)
    assert [f["hint"] for f in _found(client)] == [None, None, None]
    assert {f["local_name"] for f in _found(client)} == {"broken", "other", "empty"}


def test_metadata_over_the_byte_limit_finishes_with_no_hint(env, monkeypatch):
    """Acceptance: the read stops at the limit; the scan finishes."""
    from modelharbor.agent import gguf

    client, worker, _, root = env
    monkeypatch.setattr(gguf, "HEADER_LIMIT", 4096)
    _put(root, "flash", "a/big", {"big-Q4.gguf": model(vocab=5000)})
    _put(root, "flash", "a/small", {"small-Q4.gguf": model(name="Small", vocab=10)})
    scan = _scan(client, worker)
    assert (scan["state"], scan["found"]) == ("done", 2)
    hints = {f["path"]: f["hint"] for f in _found(client)}
    assert hints["a/big"] is None and hints["a/small"]["name"] == "Small"


def test_only_the_first_shard_is_read(env, monkeypatch):
    from modelharbor.agent import gguf

    client, worker, _, root = env
    read: list[str] = []
    real = gguf.read_hint

    def spy(path, tier_root, limit=gguf.HEADER_LIMIT):
        read.append(path.name)
        return real(path, tier_root, limit)
    monkeypatch.setattr(gguf, "read_hint", spy)
    _put(root, "flash", "a/m", {"m-Q4-00002-of-00002.gguf": b"2" * 10,
                                "m-Q4-00001-of-00002.gguf": model(name="Sharded"),
                                "mmproj-F16.gguf": model(name="Projector")})
    _scan(client, worker)
    assert read == ["m-Q4-00001-of-00002.gguf"]
    assert _found(client)[0]["hint"]["name"] == "Sharded"


def test_the_import_as_local_form_starts_from_the_header(env):
    client, worker, hub, root = env
    data = _padded(header([("general.name", STR, "My Tune 8B"),
                           ("general.file_type", U32, 15)]), 900)
    _put(root, "flash", "me", {"tuned-Q4.gguf": data})
    f = _one(client, worker)
    assert (f["quantization"], f["hint"]["file_type"]) == ("Q4", "Q4_K_M")
    assert (f["local_name"], f["local_quantization"]) == ("My-Tune-8B", "Q4_K_M")
    r = _import(client, f["id"], local=True)
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["repo"], art["quantization"]) == ("local/My-Tune-8B", "Q4_K_M")


def test_header_text_never_becomes_a_path(env):
    client, worker, hub, root = env
    data = header([("general.name", STR, "../../etc/passwd"),
                   ("general.repo_url", STR, "../../outside")])
    _put(root, "flash", "me", {"x-Q4.gguf": data})
    f = _one(client, worker)
    assert f["hint"] == {"name": "../../etc/passwd", "basename": None, "file_type": None,
                         "quantized_by": None, "repos": []}
    assert f["local_name"] == "etc-passwd"


def test_a_rescan_fills_in_the_hint_of_a_model_found_before_and_matches_it_again(env):
    """Found models recorded before headers were read have no hint; a rescan adds it."""
    client, worker, hub, root = env
    data = _headed(hub, general_repo_url=HF_URL)
    _put(root, "flash", "", {"my-model.gguf": data})
    f = _one(client, worker)
    with new_session() as session:   # as an older version recorded it
        from modelharbor.catalog.models import FoundModel
        row = session.get(FoundModel, f["id"])
        row.hint, row.candidates = None, [{"confidence": "none", "reason": "old",
                                           "repo": None, "variant": None, "revision": None}]
        session.commit()
    old = _found(client)[0]
    assert old["hint"] is None and old["match"]["confidence"] == "none"
    again = _one(client, worker)
    assert again["id"] == f["id"] and again["hint"]["repos"] == [REPO]
    assert again["match"]["confidence"] == "likely"


# ------------------------------------------------------------------ import
def _import(client, found_id: int, **body):
    return client.post(f"/api/found/{found_id}/import", json=body)


def _state(client, found_id: int) -> str | None:
    return next((f["state"] for f in _found(client) if f["id"] == found_id), None)


def test_import_adds_the_artifact_and_moves_the_files_into_the_library_layout(env):
    client, worker, hub, root = env
    _put(root, "flash", "lmstudio/m-GGUF", Q4)
    _put(root, "flash", "lmstudio/m-GGUF", {"notes.txt": b"keep me"})
    hub.results = [REPO]
    f = _one(client, worker)
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    art, job = r.json()["artifact"], r.json()["job"]
    assert (art["alias"], art["repo"], art["revision"], art["quantization"]) == (
        "m-gguf-q4", REPO, REV, "Q4")
    assert art["assigned_tier"] is None
    assert (job["op"], job["tier"], job["state"]) == ("import", "flash", "queued")
    assert _state(client, f["id"]) == "importing"
    assert (root / "flash" / "lmstudio" / "m-GGUF" / "m-Q4.gguf").is_file()  # not by a request

    worker.tick()
    done = _job(client, job["id"])
    assert done["state"] == "done" and done["bytes_done"] == done["bytes_total"] > 0
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    assert _tree(root / "flash") == {
        f"hf/{REPO}/m-Q4.gguf": WEIGHTS, f"hf/{REPO}/config.json": CONFIG,
        f"hf/{REPO}/mmproj.gguf": PROJECTOR, "lmstudio/m-GGUF/notes.txt": b"keep me"}
    copy = _artifact(client, "m-gguf-q4")["copies"][0]
    assert copy["path"] == "/".join(("flash", *FOLDER))   # under the tier's folder
    assert hub.fetched == []          # nothing was downloaded
    assert _state(client, f["id"]) == "imported"
    assert _scan(client, worker)["found"] == 0 and _found(client, state="new") == []


def test_a_model_already_in_the_library_layout_is_imported_where_it_is(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    before = _tree(root)
    f = _one(client, worker)
    assert _import(client, f["id"]).status_code == 201
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    assert _tree(root) == before
    files = {x["path"]: x["sha256"] for x in _artifact(client, "m-gguf-q4")["files"]}
    assert files["config.json"] == sha(CONFIG)   # the source gave no hash for it


def test_import_attaches_to_the_registry_entry_and_leaves_its_assignment(env):
    client, worker, hub, root = env
    ssd = _tier_id(client, "ssd")
    entry = _start(client, alias="chat-small", assignment=ssd).json()
    client.post(f"/api/jobs/{entry['job']['id']}/cancel")
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    r = _import(client, f["id"])
    assert r.status_code == 201 and r.json()["artifact"]["id"] == entry["artifact"]["id"]
    assert r.json()["artifact"]["assigned_tier"] == "ssd"
    worker.tick()
    # The assignment then promotes the imported copy; nothing is downloaded.
    assert _copies(client, "chat-small") == {"flash": "verified", "ssd": "verified"}
    assert hub.fetched == [] and len(client.get("/api/catalog/artifacts").json()) == 1


README = b"# model card"


def _as_provisioned(alias: str, **fields) -> None:
    """Make a registry entry look like one read from a provisioning repo: its own format
    label, a lock that lists the model card, and whatever else `fields` sets."""
    with new_session() as session:
        art = session.scalars(select(Artifact).where(
            Artifact.alias == alias, Artifact.superseded_by_id.is_(None))).one()
        for k, v in fields.items():
            setattr(art, k, v)
        art.files.append(ArtifactFile(path="README.md", size=len(README), sha256=sha(README)))
        session.commit()


def test_files_a_provisioning_repo_downloaded_are_imported_into_its_registry_entry(env):
    client, worker, hub, root = env
    entry = _start(client, alias="chat-small").json()
    client.post(f"/api/jobs/{entry['job']['id']}/cancel")
    # The provisioning repo labels the format its own way and downloaded at the lock's
    # commit, which is older than the source's newest one.
    _as_provisioned("chat-small", format="pytorch", revision=REV2)
    hub.history = [REV, REV2]
    _put(root, "flash", f"hf/{REPO}", Q4 | {"README.md": README})
    f = _one(client, worker)
    m = f["match"]
    assert (m["confidence"], m["alias"], m["revision"]) == ("likely", "chat-small", REV2)
    assert "registry entry chat-small" in m["reason"]
    # The flash copy waits for its files; the waiting reason says a scan found them.
    flash = _tier_id(client, "flash")
    client.patch(f"/api/catalog/artifacts/{entry['artifact']['id']}",
                 json={"assigned_tier_id": flash})
    waiting = client.get("/api/jobs").json()["waiting"]
    assert any(w["artifact"] == "chat-small" and "found its files on flash" in w["reason"]
               for w in waiting), waiting

    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["id"] == entry["artifact"]["id"]
    worker.tick()
    assert _copies(client, "chat-small") == {"flash": "verified"}
    arts = client.get("/api/catalog/artifacts").json()
    assert [(a["label"], a["revision"]) for a in arts] == [("chat-small", REV2)]
    assert hub.fetched == []


def test_a_found_model_is_matched_to_the_registry_entry_in_a_bulk_import(env):
    client, worker, _, root = env
    entry = _start(client, alias="chat-small").json()
    client.post(f"/api/jobs/{entry['job']['id']}/cancel")
    _as_provisioned("chat-small", format="pytorch")
    _put(root, "flash", f"hf/{REPO}", Q4 | {"README.md": README})
    f = _one(client, worker)
    [item] = client.post("/api/found/import", json={"ids": [f["id"]]}).json()
    assert item["ok"] and item["artifact"] == "chat-small", item
    worker.tick()
    assert _copies(client, "chat-small") == {"flash": "verified"}


def test_a_second_tier_becomes_a_second_copy_of_the_same_artifact(env):
    client, worker, _, root = env
    for tier in ("flash", "archive"):
        _put(root, tier, "mine/m-GGUF", Q4)
        _scan(client, worker, tier)
        client.post(f"/api/found/{_found(client, state='new')[0]['id']}/match",
                    json={"repo": REPO})
        assert _import(client, _found(client, state="new")[0]["id"]).status_code == 201
        worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    assert _artifact(client, "m-gguf-q4")["assigned_tier"] is None  # flash came first


def test_a_new_artifact_found_on_the_archive_tier_is_assigned_there(env):
    client, worker, _, root = env
    _put(root, "archive", f"hf/{REPO}", Q4)
    f = _one(client, worker, "archive")
    assert _import(client, f["id"]).json()["artifact"]["assigned_tier"] == "archive"


def test_a_file_that_differs_from_the_source_fails_and_moves_nothing(env):
    client, worker, _, root = env
    bad = Q4 | {"m-Q4.gguf": b"x" * len(WEIGHTS)}    # the right size, the wrong bytes
    _put(root, "flash", "mine/m-GGUF", bad)
    f = _one(client, worker)
    client.post(f"/api/found/{f['id']}/match", json={"repo": REPO})
    before = _tree(root)
    job = _import(client, f["id"]).json()["job"]
    worker.tick()
    # The entry the import wrote goes with its job (issue 113); the reason stays on the row.
    assert "m-Q4.gguf" in _error(client, f["id"])
    assert _labels(client) == [] and _tree(root) == before
    assert _state(client, f["id"]) == "new"
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 404
    # It can still come in as a local artifact.
    assert _import(client, f["id"], local=True, name="my-m").status_code == 201


def test_a_model_with_no_source_is_imported_as_a_local_artifact(env):
    client, worker, _, root = env
    mine = {"tuned-Q4.gguf": b"t" * 64, "config.json": b"{}"}
    _put(root, "flash", "me/tuned", mine)
    f = _one(client, worker)
    assert _import(client, f["id"]).status_code == 422      # no match, and not said local
    r = _import(client, f["id"], local=True, protected=True)
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["alias"], art["repo"], art["revision"], art["protected"]) == (
        "tuned-q4", "local/tuned", None, True)
    worker.tick()
    assert _copies(client, "tuned-q4") == {"flash": "verified"}
    assert _tree(root / "flash") == {f"hf/local/tuned/{k}": v for k, v in mine.items()}
    files = {x["path"]: x["sha256"] for x in _artifact(client, "tuned-q4")["files"]}
    assert files == {"tuned-Q4.gguf": sha(b"t" * 64), "config.json": sha(b"{}")}

    # Its hashes are the lock for copies on other tiers.
    client.patch(f"/api/catalog/artifacts/{art['id']}",
                 json={"assigned_tier_id": _tier_id(client, "ssd")})
    worker.tick()
    assert _copies(client, "tuned-q4")["ssd"] == "verified"
    assert (root / "ssd" / "hf" / "local" / "tuned" / "tuned-Q4.gguf").read_bytes() == b"t" * 64


def test_an_older_commit_is_imported_as_a_superseded_artifact(env):
    client, worker, hub, root = env
    _start(client)
    client.post(f"/api/jobs/{_start_job_id(client)}/cancel")
    old = Q4 | {"m-Q4.gguf": b"o" * 1000}
    hub.history, hub.at = [REV, REV2], {REV2: hub.content | old}
    _put(root, "flash", f"hf/{REPO}", old)
    f = _one(client, worker)
    art = _import(client, f["id"]).json()["artifact"]
    assert (art["label"], art["superseded"]) == (f"m-gguf-q4@{REV2[:8]}", True)
    worker.tick()
    assert _copies(client, f"m-gguf-q4@{REV2[:8]}") == {"flash": "verified"}
    assert _artifact(client, "m-gguf-q4")["revision"] == REV


def test_a_newer_commit_moves_the_alias(env):
    client, worker, hub, root = env
    _start(client)
    client.post(f"/api/jobs/{_start_job_id(client)}/cancel")
    new = Q4 | {"m-Q4.gguf": b"n" * 1000}
    hub.history, hub.at, hub.revision = [REV2, REV], {REV: dict(hub.content)}, REV2
    hub.content = hub.content | new
    _put(root, "flash", f"hf/{REPO}", new)
    f = _one(client, worker)
    art = _import(client, f["id"]).json()["artifact"]
    assert (art["label"], art["revision"]) == ("m-gguf-q4", REV2)
    labels = sorted(a["label"] for a in client.get("/api/catalog/artifacts").json())
    assert labels == ["m-gguf-q4", f"m-gguf-q4@{REV[:8]}"]


def test_an_import_that_renames_a_file_only_in_case_keeps_it(env):
    """Issue 324: the import replaces an older revision whose lock spells a file otherwise."""
    client, worker, hub, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    _import(client, _one(client, worker)["id"])
    worker.tick()
    folder = root / "flash" / "hf" / REPO
    with new_session() as session:
        art = session.scalars(select(Artifact)).one()
        next(f for f in art.files if f.path == "m-Q4.gguf").path = "M-q4.gguf"
        session.commit()
    (folder / "m-Q4.gguf").rename(folder / "M-q4.gguf")
    new = Q4 | {"m-Q4.gguf": b"n" * 1000}
    hub.history, hub.at, hub.revision = [REV2, REV], {REV: dict(hub.content)}, REV2
    hub.content = hub.content | new
    _put(root, "flash", "mine/m-GGUF", new)
    found = _one(client, worker)
    client.post(f"/api/found/{found['id']}/match", json={"repo": REPO})
    r = _import(client, found["id"])
    assert r.status_code == 201, r.text
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    assert {name: (folder / name).read_bytes() for name in new} == new
    assert sorted(p.name.lower() for p in folder.iterdir()) == sorted(n.lower() for n in new)


def test_cancelling_an_import_returns_the_found_model_to_the_list(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    job = _import(client, f["id"]).json()["job"]
    assert _import(client, f["id"]).status_code == 409        # already importing
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    worker.tick()
    assert _labels(client) == [] and _state(client, f["id"]) == "new"
    assert _import(client, f["id"]).status_code == 201


def test_cancelling_while_hashing_stops_before_any_file_moves(env, monkeypatch):
    client, worker, _, root = env
    _put(root, "flash", "mine/m-GGUF", Q4)
    f = _one(client, worker)
    client.post(f"/api/found/{f['id']}/match", json={"repo": REPO})
    before = _tree(root)
    job = _import(client, f["id"]).json()["job"]
    from modelharbor.agent import transfer
    real = transfer.sha256_of

    def hashing(path):
        client.post(f"/api/jobs/{job['id']}/cancel")
        return real(path)

    monkeypatch.setattr(transfer, "sha256_of", hashing)
    worker.tick()
    assert job["id"] not in {j["id"] for j in client.get("/api/jobs").json()["jobs"]}
    assert _tree(root) == before and _state(client, f["id"]) == "new"
    assert _labels(client) == []


def test_alias_rules_and_unknown_ids(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    _put(root, "flash", f"hf/{REPO}", {"m-Q8.gguf": WEIGHTS * 2})
    _scan(client, worker)
    q4, q8 = sorted(_found(client), key=lambda f: f["key"])
    assert _import(client, q4["id"], alias="Not OK!").status_code == 422
    assert _import(client, q4["id"], alias="chat").json()["artifact"]["alias"] == "chat"
    taken = _import(client, q8["id"], alias="chat")
    assert taken.status_code == 409 and "chat" in taken.json()["detail"]
    assert _state(client, q8["id"]) == "new"
    assert _import(client, 999).status_code == 404


def test_a_variant_missing_a_file_on_disk_is_refused(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", {k: v for k, v in Q4.items() if k != "config.json"})
    f = _one(client, worker)
    assert f["match"]["confidence"] == "repository"
    assert "config.json" in f["match"]["reason"]
    r = _import(client, f["id"])
    assert r.status_code == 422 and "config.json" in r.json()["detail"]
    assert client.get("/api/catalog/artifacts").json() == []
    _put(root, "flash", f"hf/{REPO}", {"config.json": CONFIG})
    assert _one(client, worker)["match"]["confidence"] == "likely"
    (root / "flash" / "hf" / REPO / "config.json").unlink()
    assert _one(client, worker)["match"]["confidence"] == "repository"


def test_variants_sharing_a_projector_can_both_be_imported(env):
    client, worker, hub, root = env
    hub.results = [REPO]
    _put(root, "flash", "mine/m-GGUF", Q4 | {"m-Q8.gguf": WEIGHTS * 2})
    _scan(client, worker)
    r = client.post("/api/found/import", json={"ids": [f["id"] for f in _found(client)]})
    assert r.status_code == 200 and all(i["ok"] for i in r.json()), r.text
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    assert _copies(client, "m-gguf-q8") == {"flash": "verified"}
    assert sorted(_tree(root / "flash")) == [
        f"hf/{REPO}/{n}" for n in ("config.json", "m-Q4.gguf", "m-Q8.gguf", "mmproj.gguf")]


def test_bulk_import_reports_each_item_and_goes_on_after_a_failure(env):
    client, worker, _, root = env
    _put(root, "flash", "me/tuned", {"tuned-Q4.gguf": b"t" * 64})
    _put(root, "flash", f"hf/{REPO}", Q4)
    _scan(client, worker)
    ids = {f["path"]: f["id"] for f in _found(client)}
    out = client.post("/api/found/import",
                      json={"ids": [ids["me/tuned"], 999, ids[f"hf/{REPO}"]]}).json()
    assert [(i["ok"], i["artifact"]) for i in out] == [
        (False, None), (False, None), (True, "m-gguf-q4")]
    assert "local artifact" in out[0]["error"]
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}


def test_bulk_import_applies_the_choices_to_new_artifacts_only(env):
    client, worker, _, root = env
    ssd, flash = _tier_id(client, "ssd"), _tier_id(client, "flash")
    entry = _start(client, alias="chat-small", assignment=ssd).json()   # the Q4 variant
    client.post(f"/api/jobs/{entry['job']['id']}/cancel")
    _put(root, "flash", f"hf/{REPO}", Q4 | {"m-Q8.gguf": WEIGHTS * 2})
    _scan(client, worker)
    out = client.post("/api/found/import", json={
        "ids": [f["id"] for f in _found(client)], "assignment": flash,
        "personal_use": True, "protected": True}).json()
    assert sorted(i["artifact"] for i in out if i["ok"]) == ["chat-small", "m-gguf-q8"]
    new, had = _artifact(client, "m-gguf-q8"), _artifact(client, "chat-small")
    assert (new["assigned_tier"], new["personal_use"], new["protected"]) == ("flash", True, True)
    assert (had["assigned_tier"], had["personal_use"], had["protected"]) == ("ssd", False, False)


def test_a_matched_import_takes_the_assignment_personal_use_and_protected(env):
    client, worker, _, root = env
    _put(root, "ssd", f"hf/{REPO}", Q4)
    f = _one(client, worker, "ssd")
    art = _import(client, f["id"], assignment=_tier_id(client, "ssd"), personal_use=True,
                  protected=True).json()["artifact"]
    assert (art["assigned_tier"], art["personal_use"], art["protected"]) == ("ssd", True, True)
    worker.tick()
    # Assigned to the serving tier it was found on: it stays, and nothing waits to remove it.
    assert _copies(client, "m-gguf-q4")["ssd"] == "verified"
    assert not [j for j in client.get("/api/jobs").json()["jobs"]
                if j["op"] == "remove" and j["state"] in ("proposed", "queued", "running")]


def test_an_import_over_the_tier_budget_goes_ahead_with_a_warning(tmp_path):
    client, worker, _, root = _make(tmp_path, _tiers(tmp_path, budget_gb=0.000004))  # 4 kB
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    r = _import(client, f["id"])
    assert r.status_code == 201 and "flash" in r.json()["warning"]
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}


def test_ignored_found_models_stay_ignored_until_restored(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    assert client.post(f"/api/found/{f['id']}/ignore").json()["state"] == "ignored"
    assert _import(client, f["id"]).status_code == 409
    _scan(client, worker)
    assert _state(client, f["id"]) == "ignored" and _found(client, state="new") == []
    assert client.post(f"/api/found/{f['id']}/restore").json()["state"] == "new"
    assert client.post(f"/api/found/{f['id']}/restore").status_code == 409


def test_a_cache_snapshot_is_imported_at_the_commit_its_folder_names(env):
    client, worker, hub, root = env
    old = Q4 | {"m-Q4.gguf": b"o" * 1000}
    hub.history, hub.at = [REV, REV2], {REV2: hub.content | old}
    _put(root, "flash", f"models--org--m-GGUF/snapshots/{REV2}", old)
    f = _one(client, worker)
    assert (f["layout"], f["match"]["revision"]) == ("hf-cache", REV2)
    assert _import(client, f["id"]).json()["artifact"]["revision"] == REV2
    worker.tick()
    assert sorted(_tree(root / "flash")) == [
        f"hf/{REPO}/{n}" for n in ("config.json", "m-Q4.gguf", "mmproj.gguf")]


# ------------------------------------------------------------------ after a mismatch (issue 25)
SAME_SIZE = b"o" * len(WEIGHTS)   # the Q4 weights of another commit: same size, other bytes


def _from_older_commit(hub, root, folder: str = REPO) -> dict[str, bytes]:
    """Files downloaded from the older commit REV2, whose Q4 weights have the size of the
    newest commit's: matching by size stops at the newest, REV."""
    old = Q4 | {"m-Q4.gguf": SAME_SIZE}
    hub.history, hub.at = [REV, REV2], {REV2: hub.content | old}
    _put(root, "flash", folder, old)
    return old


def _fail_once(client, worker, f: dict) -> dict:
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    worker.tick()   # the import fails on the mismatch, and the entry it wrote goes
    assert "sha256 mismatch for m-Q4.gguf" in _error(client, f["id"])
    return r.json()["job"]


def _one_found(client, found_id: int) -> dict:
    return next(x for x in _found(client) if x["id"] == found_id)


def _error(client, found_id: int) -> str:
    return _one_found(client, found_id)["import_error"] or ""


def _labels(client) -> list[str]:
    return sorted(a["label"] for a in client.get("/api/catalog/artifacts").json())


def test_after_a_hash_mismatch_the_commit_the_files_came_from_is_found(env):
    """Acceptance: files that match commit A by size but came from commit B. The first
    import fails and moves nothing, the found model then shows a likely match to B, and
    importing it ends with a verified copy and an artifact locked to B."""
    client, worker, hub, root = env
    old = _from_older_commit(hub, root)
    f = _one(client, worker)
    assert (f["match"]["revision"], f["hash_check"]) == (REV, None)
    before = _tree(root)
    _fail_once(client, worker, f)
    assert _tree(root) == before                       # a failed import moves no file
    assert _labels(client) == []
    searching = _one_found(client, f["id"])
    assert searching["state"] == "new" and searching["hash_check"]["state"] == "searching"
    assert searching["hash_check"]["failed"] == REV

    worker.tick()   # the worker searches the history; nothing is imported by itself
    after = _one_found(client, f["id"])
    m = after["match"]
    assert (m["confidence"], m["revision"], m["variant"], m["by_hash"]) == (
        "likely", REV2, "Q4", True)
    assert m["reason"] == f"hashes agree with {REPO} at {REV2[:8]}"
    assert (after["hash_check"]["state"], after["hash_check"]["revision"]) == ("found", REV2)
    assert after["state"] == "new" and _tree(root) == before
    assert hub.fetched == []

    r = _import(client, f["id"])          # the user's click
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["revision"], r.json()["artifact"]["label"]) == (
        REV2, "m-gguf-q4")   # a new entry: the failed import's entry at REV is gone
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    art = _artifact(client, "m-gguf-q4")
    assert art["revision"] == REV2
    files = {x["path"]: x["sha256"] for x in art["files"]}
    assert files["m-Q4.gguf"] == sha(old["m-Q4.gguf"])
    assert _tree(root / "flash")[f"hf/{REPO}/m-Q4.gguf"] == SAME_SIZE
    assert _state(client, f["id"]) == "imported" and hub.fetched == []


def test_the_import_after_the_search_hashes_the_files_again(env):
    """The commit the hashes found is not proof for the next import: it reads every file
    again, so a file changed in between fails it."""
    client, worker, hub, root = env
    _from_older_commit(hub, root)
    f = _one(client, worker)
    _fail_once(client, worker, f)
    worker.tick()
    assert _one_found(client, f["id"])["match"]["revision"] == REV2
    (root / "flash" / REPO / "m-Q4.gguf").write_bytes(b"z" * len(WEIGHTS))  # same size
    before = _tree(root)
    assert _import(client, f["id"]).status_code == 201
    worker.tick()
    assert "sha256 mismatch for m-Q4.gguf" in _error(client, f["id"])
    assert _tree(root) == before and _state(client, f["id"]) == "new"
    assert not any(c["state"] == "verified"
                   for a in client.get("/api/catalog/artifacts").json() for c in a["copies"])


def test_hashes_that_agree_with_no_commit_say_so_and_import_as_local(env):
    """Acceptance: no commit checked has these hashes. The found model says so, Import of
    the source match is not offered, and import as a local artifact works, its lock the
    kept hashes, checked by hashing again."""
    client, worker, hub, root = env
    mine = Q4 | {"m-Q4.gguf": b"x" * len(WEIGHTS)}
    _put(root, "flash", REPO, mine)
    f = _one(client, worker)
    before = _tree(root)
    _fail_once(client, worker, f)
    worker.tick()
    after = _one_found(client, f["id"])
    assert after["hash_check"]["state"] == "none"
    assert after["hash_check"]["reason"] == "No other commits were available to check."
    assert after["match"]["reason"] == after["hash_check"]["reason"]
    assert (after["hash_check"]["checked"], after["hash_check"]["unchecked"]) == (0, 0)
    assert (after["match"]["confidence"], after["match"]["repo"]) == ("repository", REPO)
    assert after["match"]["alias"] is None   # the entry the failed import wrote is gone
    assert _import(client, f["id"]).status_code == 422
    assert _tree(root) == before

    r = _import(client, f["id"], local=True, name="mine")
    assert r.status_code == 201, r.text
    label = r.json()["artifact"]["label"]
    lock = {x["path"]: x["sha256"] for x in r.json()["artifact"]["files"]}
    assert lock["m-Q4.gguf"] == sha(mine["m-Q4.gguf"])   # the kept hashes, checked again
    worker.tick()
    assert _copies(client, label) == {"flash": "verified"}


def test_a_commit_the_source_lists_no_sha256_for_could_not_be_checked(env):
    """Issue 63: at the files' own commit the source lists no sha256 for them. The row says
    that commit could not be checked, not that no commit agrees."""
    client, worker, hub, root = env
    _from_older_commit(hub, root)
    hub.unhashed = {REV2}
    f = _one(client, worker)
    _fail_once(client, worker, f)
    worker.tick()
    after = _one_found(client, f["id"])
    h = after["hash_check"]
    assert (h["state"], h["checked"], h["unchecked"]) == ("none", 1, 1)
    why = (f"no commit of {REPO} could be checked: the source lists no sha256 for one or "
           "more of these files at the 1 commit read")
    assert h["reason"] == why
    assert (after["match"]["confidence"], after["match"]["reason"]) == ("repository", why)
    assert _import(client, f["id"]).status_code == 422


def test_commits_that_disagree_and_commits_that_could_not_be_checked_say_both(env):
    client, worker, hub, root = env
    old = _from_older_commit(hub, root)
    rev3 = "3" * 40
    hub.history = [REV, REV2, rev3]
    hub.at[rev3] = hub.content | old | {"m-Q4.gguf": b"q" * len(WEIGHTS)}
    hub.unhashed = {REV2}
    f = _one(client, worker)
    _fail_once(client, worker, f)
    worker.tick()
    h = _one_found(client, f["id"])["hash_check"]
    assert (h["state"], h["checked"], h["unchecked"]) == ("none", 2, 1)
    assert h["reason"] == (f"1 of the 2 commits of {REPO} read could not be checked (the "
                           "source lists no sha256 for one or more of these files), and the "
                           "hashes read agree with none of the other 1")


def test_import_as_local_still_hashes_and_fails_on_a_changed_file(env):
    client, worker, hub, root = env
    _put(root, "flash", REPO, Q4 | {"m-Q4.gguf": b"x" * len(WEIGHTS)})
    f = _one(client, worker)
    _fail_once(client, worker, f)
    worker.tick()
    (root / "flash" / REPO / "m-Q4.gguf").write_bytes(b"y" * len(WEIGHTS))
    assert _import(client, f["id"], local=True, name="mine").status_code == 201
    worker.tick()
    assert "sha256 mismatch" in _error(client, f["id"])
    assert _state(client, f["id"]) == "new" and _labels(client) == []


def test_an_unreachable_source_during_the_search_leaves_the_match_and_says_why(env):
    """Acceptance: the source cannot be read during the check. The found model stays as it
    was, with the reason; searching again once it is back finds the commit."""
    client, worker, hub, root = env
    _from_older_commit(hub, root)
    f = _one(client, worker)
    _fail_once(client, worker, f)
    was = _one_found(client, f["id"])
    hub.down = True
    worker.tick()
    after = _one_found(client, f["id"])
    assert after["hash_check"]["state"] == "error"
    assert "unreachable" in after["hash_check"]["reason"]
    assert (after["match"], after["candidates"], after["state"]) == (
        was["match"], was["candidates"], "new")

    hub.down = False
    r = client.post(f"/api/found/{f['id']}/hash-check")
    assert r.status_code == 200 and r.json()["hash_check"]["state"] == "searching"
    worker.tick()
    assert _one_found(client, f["id"])["match"]["revision"] == REV2


def test_searching_again_needs_a_failed_import(env):
    client, worker, _, root = env
    _put(root, "flash", REPO, Q4)
    f = _one(client, worker)
    assert client.post(f"/api/found/{f['id']}/hash-check").status_code == 409
    assert client.post("/api/found/999/hash-check").status_code == 404


def test_the_search_reads_a_bounded_number_of_commits(env):
    """The newest commit and 20 older ones, as matching walks: a commit further back is
    not found, and no more commits are listed or read than that."""
    from modelharbor.catalog.match import HASH_COMMITS

    client, worker, hub, root = env
    old = Q4 | {"m-Q4.gguf": SAME_SIZE}
    history = [f"{i:040x}" for i in range(1, 31)]   # 30 commits, newest first
    hub.history, hub.revision = history, history[0]
    hub.at = {history[25]: hub.content | old}        # the files' commit is the 26th
    _put(root, "flash", REPO, old)
    f = _one(client, worker)
    assert f["match"]["revision"] == history[0]
    _fail_once(client, worker, f)
    hub.read.clear()
    worker.tick()
    after = _one_found(client, f["id"])
    assert after["hash_check"]["state"] == "none"
    assert f"among the {HASH_COMMITS - 1} checked" in after["hash_check"]["reason"]
    assert hub.limits[-1] == HASH_COMMITS
    assert len(hub.read) == HASH_COMMITS - 1 and history[0] not in hub.read
    assert set(hub.read) <= set(history[:HASH_COMMITS])


def test_a_match_set_by_hand_is_not_replaced_but_the_commit_is_offered(env):
    client, worker, hub, root = env
    _from_older_commit(hub, root, folder="mine/m-GGUF")
    f = _one(client, worker)
    r = client.post(f"/api/found/{f['id']}/match", json={"repo": REPO, "variant": "Q4"})
    assert r.json()["match"]["revision"] == REV
    _fail_once(client, worker, f)
    worker.tick()
    after = _one_found(client, f["id"])
    assert after["match"]["reason"].startswith("chosen by hand")
    assert after["match"]["revision"] == REV                       # the user's choice stays
    assert (after["hash_check"]["state"], after["hash_check"]["revision"],
            after["hash_check"]["variant"]) == ("found", REV2, "Q4")

    # Taking the offered commit is the user's choice too; Import is still a click.
    r = client.post(f"/api/found/{f['id']}/match",
                    json={"repo": REPO, "variant": "Q4", "revision": REV2})
    assert r.status_code == 200 and r.json()["match"]["revision"] == REV2
    assert _import(client, f["id"]).status_code == 201
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["revision"] == REV2
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}


def test_a_rescan_that_finds_other_files_forgets_the_kept_hashes(env):
    client, worker, hub, root = env
    _from_older_commit(hub, root)
    f = _one(client, worker)
    _fail_once(client, worker, f)
    _put(root, "flash", REPO, {"m-Q4.gguf": b"n" * 10})   # other files in the same place
    _scan(client, worker)
    assert _one_found(client, f["id"])["hash_check"] is None


# ------------------------------------------------------------------ source errors
SOURCE_ERRORS = [(SourceNotFound(f"{REPO} not found", REPO), 404),
                 (SourceGated(f"{REPO} is gated; set HF_TOKEN with access", REPO), 403),
                 (SourceUnavailable(f"the source did not answer for {REPO}", REPO), 502)]


def _raising(error):
    def fn(*args, **kwargs):
        raise error
    return fn


@pytest.mark.parametrize(("error", "status"), SOURCE_ERRORS)
def test_a_match_by_hand_answers_as_the_source_failed(env, monkeypatch, error, status):
    client, worker, hub, root = env
    _put(root, "flash", REPO, Q4)
    f = _one(client, worker)
    monkeypatch.setattr(hub, "detail", _raising(error))
    r = client.post(f"/api/found/{f['id']}/match", json={"repo": REPO, "variant": "Q4"})
    assert (r.status_code, r.json()["detail"]) == (status, str(error))
    assert _one_found(client, f["id"])["match"] == f["match"]


def _older_found(env) -> dict:
    """m-gguf-q4 in the registry at REV (its download cancelled); files of the older commit
    REV2 found on flash."""
    client, worker, hub, root = env
    _start(client)
    client.post(f"/api/jobs/{_start_job_id(client)}/cancel")
    old = Q4 | {"m-Q4.gguf": b"o" * 1000}
    hub.history, hub.at = [REV, REV2], {REV2: hub.content | old}
    _put(root, "flash", f"hf/{REPO}", old)
    f = _one(client, worker)
    assert f["match"]["revision"] == REV2
    return f


@pytest.mark.parametrize("method", ["detail", "revisions"])
@pytest.mark.parametrize(("error", "status"), SOURCE_ERRORS)
def test_an_import_answers_as_the_source_failed(env, monkeypatch, method, error, status):
    """Reading the matched commit (detail), or the commits to tell older from newer
    (revisions), fails: the import answers as the model browser does, and records nothing."""
    client, _, hub, _ = env
    f = _older_found(env)
    before = sorted(a["label"] for a in client.get("/api/catalog/artifacts").json())
    monkeypatch.setattr(hub, method, _raising(error))
    r = _import(client, f["id"])
    assert (r.status_code, r.json()["detail"]) == (status, str(error))
    bulk = client.post("/api/found/import", json={"ids": [f["id"]]}).json()
    assert bulk == [{"id": f["id"], "ok": False, "error": str(error), "artifact": None,
                     "job_id": None}]
    assert sorted(a["label"] for a in client.get("/api/catalog/artifacts").json()) == before
    assert _state(client, f["id"]) == "new"
