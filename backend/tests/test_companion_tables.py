"""Split builds and their companion tables (issue 257; docs/model-browser.md, "Variant
parsing" and "Download"): the table a download names is locked, downloaded and followed by
the update check as one of the artifact's files; nothing but the request chooses it. Driven
through the HTTP API with a fake source that parses each commit's files as the Hugging Face
source does, and the local agent working on temp folders."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from databases import database_url
from fastapi.testclient import TestClient

from modelharbor.agent import scan
from modelharbor.agent.local import Worker
from modelharbor.app import create_app
from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, utcnow
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.sources.base import ModelDetail, ModelSummary, SourceNotFound
from modelharbor.sources.huggingface import _variant_info
from modelharbor.sources.variants import RepoFile, group_variants
from modelharbor.tiers import automation as auto_settings

REPO = "org/m-Split-GGUF"
PLAIN = "org/m-GGUF"
NUMBERED = "org/m-RCO-GGUF"   # part 2 of 2 is the table, kept once for every build (issue 376)
PART1, PART2 = "m-IQ2_S-00001-of-00002.gguf", "m-IQ2_S-00002-of-00002.gguf"
N_Q8, N_BF16 = "ngram/m-ngram-Q8_0.gguf", "ngram/m-ngram-BF16.gguf"
REV, REV2 = "a" * 40, "b" * 40
MAIN, T_Q8, T_BF16 = "m-Q8_0-main.gguf", "engram/m-engram-Q8_0.gguf", "engram/m-engram-BF16.gguf"
TOKEN = "not-a-real-admin-token"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _split() -> dict[str, bytes]:
    return {MAIN: b"m" * 3000, "m-Q4_K_M-main.gguf": b"k" * 2000, T_Q8: b"t" * 1000,
            T_BF16: b"T" * 1800, "mmproj-m-F16.gguf": b"p" * 100, "README.md": b"# card"}


class Hub:
    """Each repository's files at each commit (the last is the latest), parsed into variants
    as the Hugging Face source parses them. Also serves the bytes."""

    name = "fake"

    def __init__(self) -> None:
        self.repos: dict[str, dict[str, dict[str, bytes]]] = {
            REPO: {REV: _split()},
            PLAIN: {REV: {"m-Q8_0.gguf": b"c" * 4000, "m-ngram-Q8_0.gguf": b"n" * 900}},
            NUMBERED: {REV: {PART1: b"1" * 1500, "m-Q3_K-00001-of-00002.gguf": b"3" * 1700,
                             N_Q8: b"n" * 900, N_BF16: b"N" * 1600}},
        }
        self.fetched: list[str] = []

    def commit(self, repo: str, rev: str, **changes: bytes | None) -> None:
        files = dict(list(self.repos[repo].values())[-1])
        for path, data in changes.items():
            if data is None:
                files.pop(path, None)
            else:
                files[path] = data
        self.repos[repo][rev] = files

    def detail(self, repo, revision, memory_budget_gb):
        if repo not in self.repos:
            raise SourceNotFound(f"{repo} not found", repo)
        commits = self.repos[repo]
        rev = revision or list(commits)[-1]
        if rev not in commits:
            raise SourceNotFound(f"{repo} has no revision {rev}", repo, rev)
        files = [RepoFile(path=p, size=len(d), sha256=sha(d)) for p, d in commits[rev].items()]
        return ModelDetail(summary=ModelSummary(repo=repo), revision=rev, license="mit",
                           variants=[_variant_info(v, 96) for v in group_variants(repo, files)])

    repo_detail = detail

    def revisions(self, repo, limit=None):
        return list(reversed(self.repos[repo]))[:limit]

    def card(self, repo, revision):
        return ""

    def search(self, query, fmts, sort, limit, max_gb=None):
        return []

    def fetch(self, repo: str, revision: str, path: str, directory: Path, progress) -> None:
        self.fetched.append(path)
        data = self.repos[repo][revision][path]
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        progress(len(data))


@pytest.fixture
def env(tmp_path):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=1)
               for i, (n, r) in enumerate((("ssd", "serving"), ("flash", "ready")), start=1)],
    )
    s.llm.enabled = False
    for t in s.tiers:
        t.local_agent = True
    hub = Hub()
    app = create_app(s)
    app.state.hf = hub
    with new_session() as session:   # these tests apply updates by hand
        auto_settings.save(session, auto_settings.Automation(update="off"))
    return TestClient(app), Worker(s, fetch=hub.fetch, source=hub), hub, tmp_path


def _start(client, **body):
    return client.post("/api/downloads", json={"repo": REPO, "variant": "Q8_0"} | body)


def _artifact(client, alias: str) -> dict:
    return next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)


def _lock(client, alias: str) -> list[str]:
    return sorted(f["path"] for f in _artifact(client, alias)["files"])


# ------------------------------------------------------------------ the model page
def test_the_model_page_offers_the_tables_on_a_split_build(env):
    client, _, _, _ = env
    d = client.get(f"/api/sources/hf/models/{REPO}").json()
    assert [v["key"] for v in d["variants"]] == ["Q4_K_M", "Q8_0"]   # no table is a variant
    q8 = d["variants"][1]
    assert [t["path"] for t in q8["tables"]] == [T_Q8, T_BF16]
    assert q8["suggested_table"] == T_Q8
    assert T_Q8 not in q8["include"] and len(q8["files"]) == 1
    # Size and fit count the suggested table; each table says what it would make them.
    assert q8["total_bytes"] == 3000 + 100 + 1000
    assert [t["total_bytes"] for t in q8["tables"]] == [4100, 4900]
    q4 = d["variants"][0]
    assert q4["suggested_table"] == T_Q8 and q4["total_bytes"] == 2000 + 100 + 1000


def test_a_repository_without_a_split_build_lists_no_table(env):
    client, _, _, _ = env
    d = client.get(f"/api/sources/hf/models/{PLAIN}").json()
    assert [(v["key"], v["tables"], v["total_bytes"]) for v in d["variants"]] == [
        ("Q8_0", [], 4000)]


# ------------------------------------------------------------------ download
def test_a_split_build_downloads_with_the_table_the_request_names(env):
    client, worker, hub, root = env
    r = _start(client, table=T_BF16, alias="split")
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert _lock(client, "split") == sorted([MAIN, T_BF16, "mmproj-m-F16.gguf"])
    assert art["total_bytes"] == 3000 + 1800 + 100
    worker.tick()
    assert sorted(hub.fetched) == sorted([MAIN, T_BF16, "mmproj-m-F16.gguf"])
    folder = root / "flash" / "hf" / "org" / "m-Split-GGUF"
    assert (folder / "engram" / "m-engram-BF16.gguf").read_bytes() == b"T" * 1800
    assert not (folder / "engram" / "m-engram-Q8_0.gguf").exists()
    assert {c["tier"]: c["state"] for c in _artifact(client, "split")["copies"]} == {
        "flash": "verified"}


def test_a_split_build_without_a_table_is_refused(env):
    client, _, _, _ = env
    r = _start(client)
    assert r.status_code == 422
    assert "split build" in r.json()["detail"] and T_BF16 in r.json()["detail"]
    assert client.get("/api/catalog/artifacts").json() == []


def test_a_table_the_variant_does_not_offer_is_refused(env):
    client, _, _, _ = env
    for table in ("mmproj-m-F16.gguf", "engram/nope.gguf", "m-Q4_K_M-main.gguf"):
        r = _start(client, table=table)
        assert r.status_code == 422 and "not a companion table" in r.json()["detail"]
    assert client.get("/api/catalog/artifacts").json() == []


def test_a_complete_build_takes_no_table(env):
    client, _, _, _ = env
    r = client.post("/api/downloads", json={"repo": PLAIN, "variant": "Q8_0",
                                            "table": "m-ngram-Q8_0.gguf"})
    assert r.status_code == 422 and "takes no companion table" in r.json()["detail"]
    r = client.post("/api/downloads", json={"repo": PLAIN, "variant": "Q8_0", "alias": "one"})
    assert r.status_code == 201 and _lock(client, "one") == ["m-Q8_0.gguf"]


def test_another_table_at_the_same_commit_is_refused(env):
    client, worker, _, _ = env
    assert _start(client, table=T_Q8, alias="split").status_code == 201
    worker.tick()
    r = _start(client, table=T_BF16, alias="split")
    assert r.status_code == 409 and T_Q8 in r.json()["detail"]
    assert _lock(client, "split") == sorted([MAIN, T_Q8, "mmproj-m-F16.gguf"])


def test_going_back_to_a_commit_with_another_table_is_refused(env):
    """The alias's earlier revision keeps its own lock, so it is not restored for a request
    that names another table; with the table it has, it is."""
    client, worker, hub, _ = env
    rev = _start(client, table=T_Q8, alias="split").json()["artifact"]["revision"]
    worker.tick()
    hub.commit(REPO, REV2, **{MAIN: b"M" * 3100})
    assert _start(client, table=T_BF16, alias="split").status_code == 201
    worker.tick()
    before = client.get("/api/catalog/artifacts").json()

    r = _start(client, table=T_BF16, alias="split", revision=rev)
    assert r.status_code == 409 and T_Q8 in r.json()["detail"]
    assert client.get("/api/catalog/artifacts").json() == before   # the alias did not move

    assert _start(client, table=T_Q8, alias="split", revision=rev).status_code == 201
    assert _artifact(client, "split")["revision"] == rev
    assert T_Q8 in _lock(client, "split")


def test_a_download_request_names_the_table_and_still_waits_for_the_user(env):
    client, worker, hub, _ = env
    body = {"repo": REPO, "variant": "Q8_0", "source": "mcp"}
    r = client.post("/api/downloads/requests", json=body)
    assert r.status_code == 422 and "split build" in r.json()["detail"]
    r = client.post("/api/downloads/requests", json=body | {"table": T_Q8, "alias": "asked"})
    assert r.status_code == 201, r.text
    assert r.json()["job"]["state"] == "proposed"
    assert T_Q8 in _lock(client, "asked")
    worker.tick()
    assert hub.fetched == []   # nothing until the user approves


def _call(server, name: str, **args):
    result = asyncio.run(server.call_tool(name, args))
    assert not result.is_error, result
    if result.structured_content is not None:
        value = result.structured_content
        return value.get("result", value) if isinstance(value, dict) else value
    return json.loads(result.content[0].text)


def test_mcp_lists_the_tables_and_passes_the_one_asked_for(env):
    client, _, _, _ = env
    server = build(client)
    model = _call(server, "get_source_model", repo=REPO)
    q8 = next(v for v in model["variants"] if v["key"] == "Q8_0")
    assert [t["path"] for t in q8["tables"]] == [T_Q8, T_BF16]
    out = _call(server, "request_download", repo=REPO, variant="Q8_0", table=T_BF16,
                alias="by-mcp")
    assert out["state"] == "proposed" and T_BF16 in _lock(client, "by-mcp")


# ------------------------------------------------------------------ updates
def _check(hub: Hub, alias: str) -> Artifact:
    with new_session() as session:
        art = session.query(Artifact).filter(
            Artifact.alias == alias, Artifact.superseded_by_id.is_(None)).one()
        updates.check(session, hub, [art], utcnow())
        session.commit()
        session.refresh(art)
        session.expunge(art)
        return art


def test_the_update_check_follows_the_table_the_artifact_was_downloaded_with(env):
    client, worker, hub, _ = env
    assert _start(client, table=T_BF16, alias="split").status_code == 201
    worker.tick()
    # The other table and another build change: not this artifact's files.
    hub.commit(REPO, REV2, **{T_Q8: b"x" * 1000, "m-Q4_K_M-main.gguf": b"y" * 2000})
    art = _check(hub, "split")
    assert (art.update_state, art.update_files) == ("current", [])
    # Its own table changes: an update, of that file alone.
    hub.commit(REPO, "c" * 40, **{T_BF16: b"U" * 1800})
    art = _check(hub, "split")
    assert (art.update_state, art.update_files) == ("available", [T_BF16])


def test_applying_an_update_keeps_the_table(env):
    client, worker, hub, root = env
    assert _start(client, table=T_BF16, alias="split").status_code == 201
    worker.tick()
    hub.commit(REPO, REV2, **{MAIN: b"M" * 3100})
    art = _check(hub, "split")
    assert art.update_state == "available"
    r = client.post(f"/api/catalog/artifacts/{art.id}/update")
    assert r.status_code in (200, 201), r.text
    assert _artifact(client, "split")["revision"] == REV2
    assert _lock(client, "split") == sorted([MAIN, T_BF16, "mmproj-m-F16.gguf"])
    hub.fetched.clear()
    worker.tick()
    assert T_Q8 not in hub.fetched
    folder = root / "flash" / "hf" / "org" / "m-Split-GGUF"
    assert (folder / MAIN).read_bytes() == b"M" * 3100
    assert (folder / "engram" / "m-engram-BF16.gguf").is_file()


def test_a_table_gone_from_the_source_is_an_error_not_another_table(env):
    client, worker, hub, _ = env
    assert _start(client, table=T_BF16, alias="split").status_code == 201
    worker.tick()
    hub.commit(REPO, REV2, **{T_BF16: None, MAIN: b"M" * 3100})
    art = _check(hub, "split")
    assert art.update_state == "error" and "no gguf Q8_0 variant" in art.update_error


def test_every_table_gone_from_the_source_is_an_error_not_the_main_file_alone(env):
    client, worker, hub, _ = env
    assert _start(client, table=T_BF16, alias="split").status_code == 201
    worker.tick()
    hub.commit(REPO, REV2, **{T_BF16: None, T_Q8: None, MAIN: b"M" * 3100})
    art = _check(hub, "split")
    assert art.update_state == "error" and "no gguf Q8_0 variant" in art.update_error


def test_a_complete_build_added_upstream_never_takes_the_split_build_over(env):
    """The split build is relabelled `Q8_0-main` once a complete `Q8_0` exists: the artifact
    is followed by its main file, and its update applies under its own alias."""
    client, worker, hub, _ = env
    assert _start(client, table=T_BF16, alias="split").status_code == 201
    worker.tick()
    hub.commit(REPO, REV2, **{"m-Q8_0.gguf": b"c" * 4000, MAIN: b"M" * 3100})
    art = _check(hub, "split")
    assert (art.update_state, art.update_files) == ("available", [MAIN])
    r = client.post(f"/api/catalog/artifacts/{art.id}/update")
    assert r.status_code in (200, 201), r.text
    now = _artifact(client, "split")
    assert (now["revision"], now["quantization"]) == (REV2, "Q8_0-main")
    assert _lock(client, "split") == sorted([MAIN, T_BF16, "mmproj-m-F16.gguf"])
    # Unchanged upstream, the main file gone: no variant, never the complete build.
    hub.commit(REPO, "c" * 40, **{MAIN: None})
    art = _check(hub, "split")
    assert art.update_state == "error"


def test_a_lock_made_before_tables_were_told_apart_is_still_followed(env):
    """Main and the table of the same quantization were once one variant (issue 257): that
    lock names both files, so it is the split build with that table."""
    client, _, hub, _ = env
    files = {p: d for p, d in _split().items() if p in (MAIN, T_Q8, "mmproj-m-F16.gguf")}
    with new_session() as session:
        art = Artifact(alias="old", repo=REPO, format="gguf", quantization="Q8_0",
                       revision=REV, total_bytes=sum(map(len, files.values())),
                       include=sorted(files))
        from modelharbor.catalog.models import ArtifactFile
        for p, d in files.items():
            art.files.append(ArtifactFile(path=p, size=len(d), sha256=sha(d)))
        session.add(art)
        session.commit()
    hub.commit(REPO, REV2, **{T_Q8: b"x" * 1000})
    art = _check(hub, "old")
    assert (art.update_state, art.update_files) == ("available", [T_Q8])


# ------------------------------------------------------------------ found models
def test_a_scan_reports_the_tables_beside_a_split_build_as_its_files():
    listing = [(f"hf/{REPO}/{p}", len(d)) for p, d in _split().items()]
    found = scan.recognise(listing)
    assert [f.key for f in found] == ["Q4_K_M", "Q8_0"]   # a table is no found model
    q8 = found[1]
    assert sorted(f.path for f in q8.files) == sorted([MAIN, T_Q8, T_BF16, "mmproj-m-F16.gguf"])
    assert scan.recognise([(f"hf/{REPO}/{T_Q8}", 1000)]) == []


def _put(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        target = root / "flash" / "hf" / "org" / "m-Split-GGUF" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _scan_one(client, worker, key: str = "Q8_0") -> dict:
    tier = next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == "flash")
    assert client.post("/api/scans", json={"tier_id": tier}).status_code == 201
    worker.tick()
    return next(f for f in client.get("/api/found").json() if f["key"] == key)


def _keep(*paths: str) -> dict[str, bytes]:
    return {p: d for p, d in _split().items() if p in paths}


def test_import_locks_the_one_table_found_beside_the_main_file(env):
    client, worker, hub, root = env
    _put(root, _keep(MAIN, T_BF16, "mmproj-m-F16.gguf"))
    f = _scan_one(client, worker)
    r = client.post(f"/api/found/{f['id']}/import", json={"alias": "found"})
    assert r.status_code == 201, r.text
    assert _lock(client, "found") == sorted([MAIN, T_BF16, "mmproj-m-F16.gguf"])
    worker.tick()
    assert {c["tier"]: c["state"] for c in _artifact(client, "found")["copies"]} == {
        "flash": "verified"}
    assert hub.fetched == []


def test_import_never_chooses_between_tables_or_without_one(env):
    client, worker, _, root = env
    _put(root, _keep(MAIN, "mmproj-m-F16.gguf"))
    f = _scan_one(client, worker)
    r = client.post(f"/api/found/{f['id']}/import", json={})
    assert r.status_code == 422 and "holds none of its companion tables" in str(r.json())
    _put(root, _keep(T_Q8, T_BF16))
    f = _scan_one(client, worker)
    r = client.post(f"/api/found/{f['id']}/import", json={})
    assert r.status_code == 422 and "holds several" in str(r.json())
    r = client.post(f"/api/found/{f['id']}/import", json={"alias": "found", "table": T_Q8})
    assert r.status_code == 201, r.text
    assert _lock(client, "found") == sorted([MAIN, T_Q8, "mmproj-m-F16.gguf"])


# ------------------------------------------------------------------ numbered sets (issue 376)
def _numbered(env, table: str = N_BF16):
    client, worker, hub, root = env
    r = client.post("/api/downloads", json={"repo": NUMBERED, "variant": "IQ2_S",
                                            "table": table, "alias": "rco"})
    assert r.status_code == 201, r.text
    worker.tick()
    return client, worker, hub, root


def test_a_set_that_lacks_its_last_part_downloads_with_the_table_chosen(env):
    client = env[0]
    r = client.post("/api/downloads", json={"repo": NUMBERED, "variant": "IQ2_S"})
    assert r.status_code == 422 and N_Q8 in r.json()["detail"]
    _, _, hub, root = _numbered(env)
    assert _lock(client, "rco") == sorted([PART1, N_BF16])
    assert sorted(hub.fetched) == sorted([PART1, N_BF16])
    folder = root / "flash" / "hf" / "org" / "m-RCO-GGUF"
    assert (folder / PART1).is_file() and (folder / N_BF16).is_file()


def test_the_update_check_follows_a_numbered_set_and_its_table(env):
    _, _, hub, _ = _numbered(env)
    assert _check(hub, "rco").update_state == "current"
    hub.commit(NUMBERED, REV2, **{N_Q8: b"x" * 900, "m-Q3_K-00001-of-00002.gguf": b"y" * 1700})
    assert _check(hub, "rco").update_state == "current"
    hub.commit(NUMBERED, "c" * 40, **{PART1: b"2" * 1500})
    art = _check(hub, "rco")
    assert (art.update_state, art.update_files) == ("available", [PART1])
    hub.commit(NUMBERED, "d" * 40, **{N_BF16: None})
    assert _check(hub, "rco").update_state == "error"   # never another table


def test_a_numbered_set_completed_upstream_is_an_update_to_the_complete_build(env):
    _, _, hub, _ = _numbered(env)
    hub.commit(NUMBERED, REV2, **{PART2: b"2" * 900})
    art = _check(hub, "rco")
    assert art.update_state == "available" and PART2 in art.update_files


def test_a_scan_finds_a_numbered_set_with_the_tables_beside_it():
    base = "hf/org/m-RCO-GGUF"
    found = scan.recognise([(f"{base}/{PART1}", 1500), (f"{base}/{N_BF16}", 1600)])
    assert [(f.key, sorted(x.path for x in f.files)) for f in found] == [
        ("IQ2_S", sorted([PART1, N_BF16]))]
