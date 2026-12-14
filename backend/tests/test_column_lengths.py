"""Text longer than its column (issue 71). PostgreSQL refuses such a value, where SQLite
keeps it, so every case here checks the behaviour itself (the 4xx, the cut value, the
skipped found model) and passes on both databases (tests/databases.py; CI runs the suite on
PostgreSQL 18 too). Identifiers are refused, display text is cut (catalog/limits.py)."""

from __future__ import annotations

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_host_agent import (
    _add_agent,
    _artifact,
    _auth,
    _claimed,
    _claimed_scan,
    _found,
    _scan_now,
)

from modelharbor.agent.scan import Found, FoundFile
from modelharbor.app import create_app
from modelharbor.catalog import found as store
from modelharbor.catalog import limits
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    ArtifactFile,
    EngineProfile,
    EngineState,
    FoundModel,
    MoveRequest,
    Scan,
    Tier,
    TransferJob,
    UsageEvent,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo


@pytest.fixture
def world(tmp_path):
    """As in test_host_agent: a service with two tiers, and the agent's folders."""
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name="ssd", level=1, role="serving", host="ai-01",
                          root="/Users/x/AI/models", budget_gb=1),
               TierConfig(name="flash", level=2, role="ready", host="nas",
                          root="/volume1/models", budget_gb=1)],
    )
    s.llm.enabled = False
    roots = {"ssd": tmp_path / "host" / "ssd" / "models",
             "flash": tmp_path / "host" / "flash" / "models"}
    for r in roots.values():
        r.mkdir(parents=True)
    return TestClient(create_app(s)), s, roots


def over(column, char: str = "x") -> str:
    """One character more than the column holds."""
    return char * (limits.size(column) + 1)


def test_the_limits_are_read_from_the_columns():
    assert limits.size(Artifact.repo) == 200 and limits.size(FoundModel.key) == 40
    assert limits.size(EngineState.engine, EngineProfile.engine) == 40
    assert limits.cut("abc", Agent.ping_state) == "abc" and limits.cut(None, Agent.os) is None
    err = limits.problem("the key", "k" * 41, FoundModel.key)
    assert err is not None and str(err).startswith("the key is longer than 40 characters (41)")
    assert limits.problem("the key", "k" * 40, FoundModel.key) is None


# ------------------------------------------------------------------ from an agent: cut
@pytest.mark.parametrize("field,column", [
    ("version", Agent.version), ("os", Agent.os)])
def test_hello_display_text_is_cut(world, field, column):
    client, _, _ = world
    _, token = _add_agent(client, tiers=())
    r = client.post("/api/agent/hello", headers=_auth(token),
                    json={"protocol": 5, field: over(column)})
    assert r.status_code == 200, r.text
    with new_session() as session:
        assert getattr(session.scalars(select(Agent)).one(), field) == "x" * limits.size(column)


def test_a_ping_state_is_cut(world):
    client, _, _ = world
    _, token = _add_agent(client, tiers=())
    client.post("/api/agent/hello", headers=_auth(token), json={"protocol": 5})
    r = client.post("/api/agent/ping", headers=_auth(token),
                    json={"state": over(Agent.ping_state)})
    assert r.status_code == 200, r.text
    with new_session() as session:
        state = session.scalars(select(Agent)).one().ping_state
        assert state == "x" * limits.size(Agent.ping_state)


def _job(job_id: int) -> TransferJob:
    with new_session() as session:
        return session.get(TransferJob, job_id)


@pytest.mark.parametrize("call", ["progress step", "failed reason", "released reason"])
def test_job_text_from_an_agent_is_cut(world, call):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    text = over(TransferJob.detail)
    if call == "progress step":
        r = client.post(f"/api/agent/jobs/{spec['job']}/progress", headers=_auth(token),
                        json={"claim": spec["claim"], "step": text})
        assert r.status_code == 200, r.text
    else:
        status = call.split()[0]
        r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                        json={"claim": spec["claim"],
                              "result": {"status": status, "reason": text}})
        assert r.status_code == 200, r.text
    job = _job(spec["job"])
    if call == "released reason":   # the detail says "waiting: " and the reason
        assert job.wait_reason == "x" * limits.size(TransferJob.wait_reason)
        assert job.detail == f"waiting: {job.wait_reason}"
    else:
        assert job.detail == "x" * limits.size(TransferJob.detail)


@pytest.mark.parametrize("call", ["progress step", "report error"])
def test_scan_text_from_an_agent_is_cut(world, call):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    text = over(Scan.detail)
    if call == "progress step":
        r = client.post(f"/api/agent/scans/{desc['scan']}/progress", headers=_auth(token),
                        json={"claim": desc["claim"], "step": text})
    else:
        r = client.post(f"/api/agent/scans/{desc['scan']}/report", headers=_auth(token),
                        json={"claim": desc["claim"], "page": 0, "error": text})
    assert r.status_code == 200, r.text
    assert _scan_now(client, desc["scan"])["detail"] == "x" * limits.size(Scan.detail)


def test_a_model_name_an_engine_reports_is_cut(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _artifact(roots, on="ssd")
    report = {"engines": [{"name": "llama", "type": "llama-server", "models": [
        {"model": over(EngineState.model), "tier": "ssd", "dir": "hf/org/m"}]}]}
    r = client.post("/api/agent/engines", json=report, headers=_auth(token))
    assert r.status_code == 204, r.text
    with new_session() as session:
        row = session.scalars(select(EngineState)).one()
        assert row.model == "x" * limits.size(EngineState.model) and row.artifact_id


# ------------------------------------------------------------------ from an agent: refused
@pytest.mark.parametrize("field,limit", [
    ("name", limits.size(EngineState.engine, EngineProfile.engine)),
    ("profile", limits.size(EngineProfile.name))])
def test_an_engine_or_profile_name_too_long_is_refused(world, field, limit):
    client, _, roots = world
    _, token = _add_agent(client)
    _artifact(roots, on="ssd")
    engine = {"name": "llama", "type": "llama-server", "profile": "p", "models": [
        {"model": "m", "tier": "ssd", "dir": "hf/org/m"}]}
    engine[field] = "e" * (limit + 1)
    r = client.post("/api/agent/engines", json={"engines": [engine]}, headers=_auth(token))
    assert r.status_code == 422
    assert f"engines[0].{field} is longer than {limit} characters" in r.json()["detail"]
    with new_session() as session:
        assert session.scalars(select(EngineState)).all() == []


def test_the_local_agent_skips_an_engine_name_too_long(world):
    from modelharbor.tiers import engines

    client, _, _ = world
    report = engines.EngineReport(name=over(EngineState.engine), type="llama-server",
                                  models=[engines.ModelReport(model="m")])
    with new_session() as session:
        engines.record(session, None, "local", [report], 15)
        assert session.scalars(select(EngineState)).all() == []


def test_a_hash_too_long_in_a_job_result_is_refused(world):
    client, _, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                    json={"claim": spec["claim"], "result": {
                        "status": "done", "hashes": {"model.safetensors": "a" * 65}}})
    assert r.status_code == 422
    assert "is longer than 64 characters" in r.json()["detail"]
    assert _job(spec["job"]).state.value == "running"   # nothing applied


# ------------------------------------------------------------------ found models in a scan
GOOD = {"path": "org/good", "key": "Q4", "layout": "owner-repo", "format": "gguf",
        "quantization": "Q4", "files": [["good-Q4.gguf", 3000]]}


def _bad(field: str) -> dict:
    bad = {**GOOD, "path": "org/bad", "files": [["bad-Q4.gguf", 3000]]}
    if field == "path":
        bad["path"] = "org/" + over(FoundModel.path)[4:]
    elif field == "file":
        bad["files"] = [[over(ArtifactFile.path), 3000]]
    elif field == "extra":
        bad["extras"] = [[over(ArtifactFile.path), 10]]
    else:
        bad[field] = over(getattr(FoundModel, field))
    return bad


@pytest.mark.parametrize("field", ["path", "key", "layout", "format", "quantization",
                                   "file", "extra"])
def test_a_found_model_too_long_is_skipped_and_the_rest_recorded(world, field):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    r = client.post(f"/api/agent/scans/{desc['scan']}/report", headers=_auth(token),
                    json={"claim": desc["claim"], "page": 0, "final": True,
                          "found": [GOOD, _bad(field)]})
    assert r.status_code == 200, r.text
    assert [f["path"] for f in _found(client)] == ["org/good"]
    scan = _scan_now(client, desc["scan"])
    assert scan["state"] == "done" and scan["found"] == 1
    assert scan["detail"].startswith("1 found model(s) not recorded: ")
    assert "is longer than" in scan["detail"]


@pytest.mark.parametrize("field", ["repo", "revision"])
def test_a_location_hint_too_long_is_dropped_and_the_found_model_kept(world, field):
    client, _, roots = world
    token, desc = _claimed_scan(client, roots)
    item = {**GOOD, field: over(getattr(FoundModel, field))}
    r = client.post(f"/api/agent/scans/{desc['scan']}/report", headers=_auth(token),
                    json={"claim": desc["claim"], "page": 0, "final": True, "found": [item]})
    assert r.status_code == 200, r.text
    (row,) = _found(client)
    assert row["path"] == "org/good" and row[field] is None
    assert _scan_now(client, desc["scan"])["detail"] is None


def test_the_local_agent_records_the_same_way(world):
    """The local agent's scan goes through the same record()."""
    client, _, _ = world
    long = Found(path="a/" + "x" * limits.size(FoundModel.path), key="Q4", layout="folder",
                 format="gguf", quantization="Q4", files=[FoundFile("m-Q4.gguf", 1)])
    ok = Found(path="b", key="Q4", layout="folder", format="gguf", quantization="Q4",
               files=[FoundFile("m-Q4.gguf", 1)])
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        count, note = store.record(session, tier, [long, ok])
        session.commit()
        assert count == 1 and note is not None
        assert note.startswith("1 found model(s) not recorded: the folder is longer than 500")
        assert [r.path for r in session.scalars(select(FoundModel))] == ["b"]


# ------------------------------------------------------------------ from the source
REV = "a" * 40


class LongSource:
    """One variant whose names the test sets."""

    name = "fake"

    def __init__(self, **over_: object) -> None:
        self.v = {"key": "Q4", "format": "gguf", "quantization": "Q4", "path": "m-Q4.gguf",
                  "sha256": "c" * 64, "license": "mit", "revision": REV, **over_}

    def detail(self, repo, revision, memory_budget_gb):
        v = self.v
        f = FileInfo(path=v["path"], size=10, sha256=v["sha256"])
        variant = VariantInfo(key=v["key"], format=v["format"], quantization=v["quantization"],
                              total_bytes=10, fit="fits", files=[f], dependencies=[],
                              include=[v["path"]])
        return ModelDetail(summary=ModelSummary(repo=repo), revision=v["revision"],
                           license=v["license"], variants=[variant])

    def revisions(self, repo, limit=None):
        return [self.v["revision"]]


@pytest.mark.parametrize("field,value,what", [
    ("path", over(ArtifactFile.path), "a file name"),
    ("sha256", over(ArtifactFile.sha256, "c"), "the sha256 of"),
    ("quantization", over(Artifact.quantization), "the quantization"),
    ("format", over(Artifact.format), "the format"),
    ("revision", over(Artifact.revision, "a"), "the commit"),
])
def test_a_download_whose_source_names_do_not_fit_is_refused(client, field, value, what):
    client.app.state.hf = LongSource(**{field: value})
    r = client.post("/api/downloads", json={"repo": "org/m", "variant": "Q4"})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail.startswith(f"cannot add this variant: {what}") and "longer than" in detail
    with new_session() as session:
        assert session.scalars(select(Artifact).where(Artifact.repo == "org/m")).all() == []


def test_a_licence_from_the_source_is_cut(client):
    client.app.state.hf = LongSource(license=over(Artifact.license))
    r = client.post("/api/downloads", json={"repo": "org/m", "variant": "Q4"})
    assert r.status_code == 201, r.text
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.repo == "org/m")).one()
        assert art.license == "x" * limits.size(Artifact.license)


@pytest.mark.parametrize("default", ["name", "quantization"])
def test_a_local_import_whose_defaults_do_not_fit_is_refused(client, default):
    """A local artifact's name and quantization default to the folder's name and the GGUF
    header's: refused with a message when they do not fit, never cut."""
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "nas-flash")).one()
        row = FoundModel(tier=tier, path="m" * 300 if default == "name" else "m", key="Q4",
                         layout="folder", format="gguf", quantization="Q4",
                         files=[{"path": "m.gguf", "size": 1}], extras=[],
                         hint={"file_type": over(Artifact.quantization)}
                         if default == "quantization" else None, candidates=[])
        session.add(row)
        session.commit()
        found_id = row.id
    r = client.post(f"/api/found/{found_id}/import", json={"local": True})
    assert r.status_code == 422, r.text
    assert r.json()["detail"].startswith("cannot import this as a local artifact: the "
                                         f"{default} is longer than")


# ------------------------------------------------------------------ requests: refused at the edge
@pytest.mark.parametrize("method,url,body,field,column", [
    ("post", "/api/downloads", {"repo": over(Artifact.repo)}, "repo", Artifact.repo),
    ("post", "/api/downloads", {"repo": "org/m", "revision": over(Artifact.revision)},
     "revision", Artifact.revision),
    ("post", "/api/downloads", {"repo": "org/m", "alias": over(Artifact.alias)},
     "alias", Artifact.alias),
    ("post", "/api/found/1/import", {"alias": over(Artifact.alias)}, "alias", Artifact.alias),
    ("post", "/api/found/1/import", {"local": True, "name": "x" * 200}, "name",
     Artifact.repo),
    ("post", "/api/found/1/import", {"local": True, "format": over(Artifact.format)},
     "format", Artifact.format),
    ("post", "/api/found/1/import",
     {"local": True, "quantization": over(Artifact.quantization)}, "quantization",
     Artifact.quantization),
    ("post", "/api/found/1/match", {"repo": over(Artifact.repo)}, "repo", Artifact.repo),
    ("post", "/api/found/1/match", {"repo": "org/m", "revision": over(Artifact.revision)},
     "revision", Artifact.revision),
    ("post", "/api/tiers", {"name": over(Tier.name), "level": 5}, "name", Tier.name),
    ("post", "/api/tiers", {"name": "t", "level": 5, "host": over(Tier.host)}, "host",
     Tier.host),
    ("post", "/api/tiers", {"name": "t", "level": 5, "folder": over(Tier.folder)}, "folder",
     Tier.folder),
    ("patch", "/api/tiers/1", {"folder": over(Tier.folder)}, "folder", Tier.folder),
    ("post", "/api/agents", {"name": over(Agent.name)}, "name", Agent.name),
    ("post", "/api/moves", {"artifact": "m", "tier": "t", "note": over(MoveRequest.note)},
     "note", MoveRequest.note),
    ("post", "/api/usage", {"artifact": "m", "engine": over(UsageEvent.engine)}, "engine",
     UsageEvent.engine),
])
def test_a_request_field_too_long_is_refused_naming_it(client, method, url, body, field,
                                                       column):
    r = getattr(client, method)(url, json=body)
    assert r.status_code == 422, r.text
    (err,) = r.json()["detail"]
    limit = limits.size(column) - (len("local/") if url.endswith("import") and
                                   field == "name" else 0)
    assert err["loc"] == ["body", field]
    assert err["msg"] == f"String should have at most {limit} characters"


def _registry(repo_root, models: str, lock: dict | None = None) -> None:
    import json

    (repo_root / "storage" / "models.yml").write_text(f"models:\n{models}", encoding="utf-8")
    lock_path = repo_root / "storage" / "models.lock.json"
    lock_path.write_text(json.dumps({"schema": 1, "models": lock or {}}), encoding="utf-8")


def _registry_import(client):
    r = client.post("/api/catalog/import/registry")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_registry_import_skips_an_alias_too_long_and_imports_the_rest(
        client, provisioning_repo):
    """Issue 112: an alias longer than its column is skipped and reported, naming the
    alias and the limit, never cut; a draft that names it is warned about, not linked."""
    long_alias = over(Artifact.alias, "a")
    _registry(provisioning_repo,
              f"  {long_alias}:\n    repo: org/long\n    format: mlx\n"
              "  fine:\n    repo: org/fine\n    format: mlx\n"
              f"    draft: {long_alias}\n")
    report = _registry_import(client)
    assert report["created"] == ["fine"]
    assert len(report["skipped"]) == 1
    skipped = report["skipped"][0]
    assert skipped.startswith(limits.shown(long_alias) + ": the alias is longer than "
                              f"{limits.size(Artifact.alias)} characters"), skipped
    assert any("was skipped" in w for w in report["warnings"]), report["warnings"]
    with new_session() as session:
        assert session.scalars(select(Artifact.alias)).all() == ["fine"]


@pytest.mark.parametrize("field,what", [
    ("repo", "the repository name"),
    ("format", "the format"),
    ("role", "the role"),
    ("revision", "the commit"),
    ("path", "a file name"),
    ("sha256", "the sha256 of"),
])
def test_a_registry_import_skips_an_alias_whose_names_do_not_fit(
        client, provisioning_repo, field, what):
    entry = {"repo": "org/m", "format": "mlx", "role": "target"}
    lock = {"repo": "org/m", "revision": "a" * 40, "total_bytes": 1,
            "files": [{"path": "model.safetensors", "size": 1, "sha256": "c" * 64}]}
    column = {"repo": Artifact.repo, "format": Artifact.format, "role": Artifact.role,
              "revision": Artifact.revision, "path": ArtifactFile.path,
              "sha256": ArtifactFile.sha256}[field]
    if field in entry:
        entry[field] = over(column)
    elif field == "revision":
        lock["revision"] = over(column, "a")
    else:
        lock["files"][0][field] = over(column, "c")
    yml = "".join(f"    {k}: {v}\n" for k, v in entry.items())
    _registry(provisioning_repo, f"  m:\n{yml}  ok:\n    repo: org/ok\n    format: mlx\n",
              {"m": lock})
    report = _registry_import(client)
    assert report["created"] == ["ok"]
    assert len(report["skipped"]) == 1
    assert report["skipped"][0].startswith(f"m: {what}"), report["skipped"]
    assert f"longer than {limits.size(column)} characters" in report["skipped"][0]
    with new_session() as session:
        assert session.scalars(select(Artifact.alias)).all() == ["ok"]


def test_a_registry_import_cuts_its_licence_and_notes(client, provisioning_repo):
    _registry(provisioning_repo,
              f"  m:\n    repo: org/m\n    format: mlx\n"
              f"    license: {over(Artifact.license)}\n    notes: {over(Artifact.notes)}\n")
    assert _registry_import(client)["created"] == ["m"]
    with new_session() as session:
        art = session.scalars(select(Artifact)).one()
        assert art.license == "x" * limits.size(Artifact.license)
        assert art.notes == "x" * limits.size(Artifact.notes)


def test_a_skipped_registry_entry_changes_nothing_not_even_its_draft(client, provisioning_repo):
    """Review of issue 112: an alias already in the library whose entry now has a name that
    does not fit is skipped whole; its draft dependency is not replaced either."""
    _registry(provisioning_repo,
              "  m:\n    repo: org/m\n    format: mlx\n    draft: d1\n"
              "  d1:\n    repo: org/d1\n    format: mlx\n"
              "  d2:\n    repo: org/d2\n    format: mlx\n")
    _registry_import(client)
    _registry(provisioning_repo,
              f"  m:\n    repo: {over(Artifact.repo)}\n    format: mlx\n    draft: d2\n"
              "  d1:\n    repo: org/d1\n    format: mlx\n"
              "  d2:\n    repo: org/d2\n    format: mlx\n")
    report = _registry_import(client)
    assert [s.split(":")[0] for s in report["skipped"]] == ["m"]
    with new_session() as session:
        m = session.scalars(select(Artifact).where(Artifact.alias == "m")).one()
        assert m.repo == "org/m"
        assert [d.requires.alias for d in m.dependencies] == ["d1"]
