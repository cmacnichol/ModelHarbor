"""The update check (issue 111; docs/tiering.md, "Updates", "Update check"): what counts as
an update, the states it records, when it runs, and how the API, the worker, Settings and
MCP show it. A fake source keeps each repository's files per commit."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from types import SimpleNamespace

import pytest
from databases import database_url, forget_version
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from modelharbor.agent.local import Worker
from modelharbor.app import create_app
from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile, Setting, Tier, utcnow
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.sources.base import (
    FileInfo,
    ModelDetail,
    ModelSummary,
    SourceNotFound,
    SourceUnavailable,
    VariantInfo,
)
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.variants import RepoFile, fit, group_variants
from modelharbor.tiers.automation import Automation

MLX = "org/m-mlx-4bit"   # one whole-repo variant (mlx, 4bit)
GGUF = "org/m-GGUF"      # two variants, Q4_K_M and Q8_0
REV, REV2, REV3 = "1" * 40, "2" * 40, "3" * 40
TOKEN = "not-a-real-admin-token"


def _blob(n: int) -> str:
    return f"{n:040x}"


def _mlx_files() -> dict[str, tuple[int, str | None, str | None]]:
    """path -> (size, sha256 (LFS files only), blob id)."""
    return {
        "model.safetensors": (1000, "a" * 64, _blob(1)),
        "config.json": (50, None, _blob(2)),
        "tokenizer.json": (70, None, _blob(3)),
        "README.md": (10, None, _blob(4)),
    }


def _gguf_files() -> dict[str, tuple[int, str | None, str | None]]:
    return {
        "m-Q4_K_M.gguf": (400, "4" * 64, _blob(11)),
        "m-Q8_0.gguf": (800, "8" * 64, _blob(12)),
        "README.md": (10, None, _blob(13)),
    }


class Hub:
    """Each repository's files at each commit; the last commit listed is the latest. Records
    every request as (method, repo, revision)."""

    name = "fake"

    def __init__(self):
        self.repos: dict[str, dict[str, dict]] = {MLX: {REV: _mlx_files()},
                                                  GGUF: {REV: _gguf_files()}}
        self.calls: list[tuple[str, str, str | None]] = []
        self.fail: Exception | None = None

    def commit(self, repo: str, rev: str, **changes) -> None:
        """A new latest commit: the files of the latest one with `changes` (None drops)."""
        files = dict(list(self.repos[repo].values())[-1])
        for path, value in changes.items():
            path = path.replace("__", ".")
            if value is None:
                files.pop(path, None)
            else:
                files[path] = value
        self.repos[repo][rev] = files

    def _detail(self, repo: str, revision: str | None) -> ModelDetail:
        if self.fail is not None:
            raise self.fail
        commits = self.repos[repo]
        rev = revision or list(commits)[-1]
        if rev not in commits:
            raise SourceNotFound(f"{repo} has no revision {rev}", repo, rev)
        files = [RepoFile(path=p, size=s, sha256=h, blob_id=b)
                 for p, (s, h, b) in commits[rev].items()]
        variants = [VariantInfo(key=v.key, format=v.format, quantization=v.quantization,
                                total_bytes=v.total_bytes, fit=fit(v.total_bytes, 96),
                                files=[FileInfo(**f.__dict__) for f in v.files],
                                dependencies=[FileInfo(**f.__dict__) for f in v.dependencies],
                                include=v.include)
                    for v in group_variants(repo, files, [])]
        return ModelDetail(summary=ModelSummary(repo=repo), revision=rev, license="mit",
                           variants=variants)

    def repo_detail(self, repo, revision, memory_budget_gb):
        self.calls.append(("repo_detail", repo, revision))
        return self._detail(repo, revision)

    def detail(self, repo, revision, memory_budget_gb):
        self.calls.append(("detail", repo, revision))
        return self._detail(repo, revision)

    def revisions(self, repo, limit=None):
        return list(reversed(self.repos[repo]))[:limit]

    def card(self, repo, revision):
        return ""

    def search(self, query, fmts, sort, limit, max_gb=None):
        return []


@pytest.fixture
def env(tmp_path):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n))
               for i, (n, r) in enumerate(
                   (("ssd", "serving"), ("flash", "ready"), ("archive", "archive")), start=1)],
    )
    s.llm.enabled = False
    app = create_app(s)
    hub = Hub()
    app.state.hf = hub
    return TestClient(app), hub, s


def _add(hub: Hub, alias: str, repo: str = MLX, quant: str | None = "4bit",
         blob_ids: bool = True, **fields) -> int:
    """An artifact locked at REV, as a download writes it."""
    detail = hub._detail(repo, REV)
    v = next(x for x in detail.variants if (x.quantization or None) == quant)
    with new_session() as session:
        art = Artifact(alias=alias, repo=repo, format=v.format, quantization=v.quantization,
                       revision=REV, total_bytes=v.total_bytes, include=v.include, **fields)
        for f in [*v.files, *v.dependencies]:
            art.files.append(ArtifactFile(path=f.path, size=f.size, sha256=f.sha256,
                                          blob_id=f.blob_id if blob_ids else None))
        session.add(art)
        session.commit()
        return art.id


def _check(hub: Hub, *ids: int, now: dt.datetime | None = None) -> None:
    with new_session() as session:
        rows = [session.get(Artifact, i) for i in ids]
        updates.check(session, hub, rows, now or utcnow())
        session.commit()


def _art(art_id: int) -> Artifact:
    with new_session() as session:
        art = session.get(Artifact, art_id)
        session.expunge(art)
        return art


def _update(client, alias: str) -> dict | None:
    return next(a for a in client.get("/api/catalog/artifacts").json()
                if a["label"] == alias)["update"]


# ------------------------------------------------------------------ compare (pure)
def F(path, size=1, sha256=None, blob_id=None):  # noqa: N802
    return SimpleNamespace(path=path, size=size, sha256=sha256, blob_id=blob_id)


def test_compare_finds_added_gone_resized_and_changed_files():
    lock = [F("a"), F("b", 2), F("c", sha256="x" * 64), F("d", blob_id="1"), F("gone")]
    now = [F("a"), F("b", 3), F("c", sha256="y" * 64), F("d", blob_id="2"), F("new")]
    assert updates.compare(lock, now) == ["b", "c", "d", "gone", "new"]


def test_compare_prefers_sha256_and_skips_what_neither_side_records():
    same_sha_other_blob = ([F("w", sha256="x" * 64, blob_id="1")],
                           [F("w", sha256="X" * 64, blob_id="2")])
    assert updates.compare(*same_sha_other_blob) == []
    assert updates.compare([F("c", blob_id=None)], [F("c", blob_id="2")]) == []
    assert updates.compare([F("c", size=None)], [F("c", size=5)]) == []
    assert updates.compare([], []) == []


# ------------------------------------------------------------------ what counts
def test_a_readme_edit_is_not_an_update(env):
    client, hub, _ = env
    a = _add(hub, "m")
    hub.commit(MLX, REV2, README__md=(12, None, _blob(40)))
    _check(hub, a)
    art = _art(a)
    assert (art.update_state, art.update_revision, art.update_files) == ("current", REV2, [])
    assert art.revision == REV   # the lock keeps its commit
    assert _update(client, "m") | {"checked_at": None} == {
        "state": "current", "latest_revision": REV2, "files": [], "checked_at": None,
        "error": None, "asks_first": False, "other_files": []}


def test_a_changed_tokenizer_is_an_update(env):
    client, hub, _ = env
    a = _add(hub, "m")
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(30)))
    _check(hub, a)
    up = _update(client, "m")
    assert (up["state"], up["latest_revision"], up["files"]) == (
        "available", REV2, ["tokenizer.json"])
    assert dt.datetime.fromisoformat(up["checked_at"]).tzinfo is not None


def test_changed_weights_of_the_same_size_are_an_update(env):
    _, hub, _ = env
    a = _add(hub, "m")
    hub.commit(MLX, REV2, model__safetensors=(1000, "b" * 64, _blob(31)))
    _check(hub, a)
    assert (_art(a).update_state, _art(a).update_files) == ("available", ["model.safetensors"])


def test_a_file_added_or_gone_is_an_update(env):
    _, hub, _ = env
    a = _add(hub, "m")
    hub.commit(MLX, REV2, chat_template__jinja=(5, None, _blob(32)), config__json=None)
    _check(hub, a)
    assert _art(a).update_files == ["chat_template.jinja", "config.json"]


def test_the_same_commit_is_current(env):
    _, hub, _ = env
    a = _add(hub, "m")
    _check(hub, a)
    assert (_art(a).update_state, _art(a).update_revision) == ("current", REV)


def test_held_and_retired_artifacts_are_checked_and_shown(env):
    client, hub, _ = env
    with new_session() as session:
        archive = session.scalars(select(Tier).where(Tier.name == "archive")).one().id
    held = _add(hub, "held", held=True)
    ret = _add(hub, "ret", assigned_tier_id=archive)
    _check(hub, held, ret)
    assert _art(held).update_state == "current" and _art(ret).update_state == "current"
    hub.commit(MLX, REV2, config__json=(51, None, _blob(33)))
    _check(hub, held, ret)
    assert _art(held).update_state == "held" and _art(held).update_files == ["config.json"]
    assert _art(ret).update_state == "retired" and _art(ret).update_files == ["config.json"]


def test_only_the_artifacts_own_variant_counts(env):
    _, hub, _ = env
    q4 = _add(hub, "q4", repo=GGUF, quant="Q4_K_M")
    q8 = _add(hub, "q8", repo=GGUF, quant="Q8_0")
    hub.commit(GGUF, REV2, **{"m-Q8_0.gguf": (801, "9" * 64, _blob(34))})
    hub.calls.clear()
    _check(hub, q4, q8)
    assert _art(q4).update_state == "current"
    assert (_art(q8).update_state, _art(q8).update_files) == ("available", ["m-Q8_0.gguf"])
    assert hub.calls == [("repo_detail", GGUF, None)]   # one request for the repository


def test_superseded_removed_and_local_artifacts_are_not_checked(env):
    client, hub, _ = env
    newer = _add(hub, "m")
    old = _add(hub, "m-old")
    gone = _add(hub, "gone", removed_at=utcnow())
    with new_session() as session:
        session.get(Artifact, old).superseded_by_id = newer
        local = Artifact(alias="mine", repo="local/mine", source="local", format="gguf")
        session.add(local)
        session.commit()
        local_id = local.id
    hub.calls.clear()
    _check(hub, old, gone, local_id)
    assert hub.calls == []
    assert all(_art(i).update_checked_at is None for i in (old, gone, local_id))
    r = client.post("/api/catalog/updates/check", json={"artifact_id": local_id})
    assert r.status_code == 409 and "local artifact" in r.json()["detail"]


# ------------------------------------------------------------------ blob ids
def test_a_lock_without_blob_ids_gets_them_from_its_own_commit(env):
    _, hub, _ = env
    a = _add(hub, "m", blob_ids=False)
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(35)))
    hub.calls.clear()
    _check(hub, a)
    assert hub.calls == [("repo_detail", MLX, None), ("repo_detail", MLX, REV)]
    art = _art(a)
    assert (art.update_state, art.update_files) == ("available", ["tokenizer.json"])
    with new_session() as session:
        stored = {f.path: f.blob_id for f in session.get(Artifact, a).files}
    assert stored["config.json"] == _blob(2) and stored["tokenizer.json"] == _blob(3)
    assert stored["model.safetensors"] is None   # compared by its sha256; nothing filled
    hub.calls.clear()
    _check(hub, a)   # filled once: no second request at the lock's commit
    assert hub.calls == [("repo_detail", MLX, None)]


def test_a_lock_whose_commit_is_gone_compares_by_size(env):
    _, hub, _ = env
    a = _add(hub, "m", blob_ids=False)
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(36)))
    del hub.repos[MLX][REV]
    _check(hub, a)
    assert _art(a).update_state == "current"


def test_the_download_records_blob_ids_in_the_lock(client):
    from modelharbor.catalog.registry import resolve_entry

    v = VariantInfo(key="default", format="mlx", quantization="4bit", total_bytes=3, fit="fits",
                    files=[FileInfo(path="config.json", size=3, blob_id=_blob(7))],
                    dependencies=[], include=["config.json"])
    with new_session() as session:
        art = resolve_entry(session, MLX, v, REV, "mit")
        session.commit()
        assert [f.blob_id for f in art.files] == [_blob(7)]


def test_the_hugging_face_source_reads_blob_ids():
    src = HuggingFaceSource(endpoint="https://hub.example.lan")
    src.api = SimpleNamespace(model_info=lambda repo, revision=None, files_metadata=False:
                              SimpleNamespace(
                                  id=repo, sha=REV, tags=["mlx"],
                                  siblings=[SimpleNamespace(rfilename="config.json", size=3,
                                                            lfs=None, blob_id=_blob(8)),
                                            SimpleNamespace(rfilename="model.safetensors",
                                                            size=9, blob_id=_blob(9),
                                                            lfs=SimpleNamespace(sha256="a" * 64))
                                            ]))
    d = src.repo_detail(MLX)
    files = {f.path: (f.sha256, f.blob_id) for f in d.variants[0].files}
    assert files == {"config.json": (None, _blob(8)),
                     "model.safetensors": ("a" * 64, _blob(9))}


# ------------------------------------------------------------------ errors
def test_a_source_error_keeps_the_previous_result(env):
    client, hub, _ = env
    a = _add(hub, "m")
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(37)))
    _check(hub, a, now=utcnow() - dt.timedelta(hours=1))
    first = _art(a).update_checked_at
    hub.fail = SourceUnavailable(f"the source did not answer for {MLX}", MLX)
    _check(hub, a)
    up = _update(client, "m")
    assert up["state"] == "error" and "did not answer" in up["error"]
    assert (up["latest_revision"], up["files"]) == (REV2, ["tokenizer.json"])
    assert dt.datetime.fromisoformat(up["checked_at"]) > first
    hub.fail = None
    _check(hub, a)
    assert _update(client, "m")["error"] is None and _update(client, "m")["state"] == "available"


def test_a_missing_variant_is_an_error(env):
    _, hub, _ = env
    a = _add(hub, "q4", repo=GGUF, quant="Q4_K_M")
    hub.commit(GGUF, REV2, **{"m-Q4_K_M.gguf": None})
    _check(hub, a)
    assert _art(a).update_state == "error" and "Q4_K_M" in _art(a).update_error


# ------------------------------------------------------------------ when
def test_due_follows_the_interval(env):
    _, hub, s = env
    a = _add(hub, "m")
    now = utcnow()
    auto = Automation()
    with new_session() as session:
        assert [x.id for x in updates.due(session, s, auto, now)] == [a]   # never checked
    _check(hub, a, now=now - dt.timedelta(hours=23))
    with new_session() as session:
        assert updates.due(session, s, auto, now) == []                    # 24 h default
        assert [x.id for x in updates.due(session, s, auto, now + dt.timedelta(hours=2))] == [a]
        assert updates.due(session, s, Automation(update_check_hours=0),
                           now + dt.timedelta(days=400)) == []             # only when asked
        assert [x.id for x in updates.due(session, s, Automation(update_check_hours=6),
                                          now)] == [a]
    s.updates.check_hours = 0
    with new_session() as session:
        assert updates.due(session, s, auto, now + dt.timedelta(days=4)) == []


def test_a_worker_pass_checks_what_is_due(env):
    _, hub, s = env
    a = _add(hub, "m")
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(38)))
    worker = Worker(s, source=hub)
    worker.tick()
    assert _art(a).update_state == "available"
    hub.calls.clear()
    worker.tick()   # checked: not due again for 24 hours
    assert hub.calls == []


def test_a_failing_update_check_leaves_the_pass_alone(env, caplog):
    _, hub, s = env
    _add(hub, "m")
    hub.fail = RuntimeError("a bug")
    with caplog.at_level(logging.ERROR, logger="modelharbor.agent"):
        Worker(s, source=hub).tick()
    assert any("update check failed" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------ the API
def test_check_now_and_status(env):
    client, hub, _ = env
    a = _add(hub, "m")
    _add(hub, "q4", repo=GGUF, quant="Q4_K_M")
    assert _update(client, "m") is None
    assert client.get("/api/catalog/updates/status").json() == {
        "last_check_at": None, "check_hours": 24}
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(39)))
    r = client.post("/api/catalog/updates/check")
    assert r.status_code == 200
    rows = {x["alias"]: x["update"] for x in r.json()["checked"]}
    assert set(rows) == {"m", "q4"}
    assert rows["m"]["state"] == "available" and rows["q4"]["state"] == "current"
    status = client.get("/api/catalog/updates/status").json()
    assert status["last_check_at"] is not None and status["check_hours"] == 24
    hub.calls.clear()
    one = client.post("/api/catalog/updates/check", json={"artifact_id": a})
    assert [x["alias"] for x in one.json()["checked"]] == ["m"]
    assert hub.calls == [("repo_detail", MLX, None)]
    assert client.post("/api/catalog/updates/check",
                       json={"artifact_id": 9999}).status_code == 404


def test_check_now_needs_the_admin_token(env, monkeypatch):
    client, hub, _ = env
    _add(hub, "m")
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    assert client.post("/api/catalog/updates/check").status_code == 401
    assert client.get("/api/catalog/updates/status").status_code == 200
    r = client.post("/api/catalog/updates/check", headers={"X-Admin-Token": TOKEN})
    assert r.status_code == 200 and len(r.json()["checked"]) == 1


def test_the_model_page_is_a_read_and_asks_for_its_check(env):
    client, hub, _ = env
    _add(hub, "m")
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(41)))
    before = _update(client, "m")
    assert client.get(f"/api/sources/hf/models/{MLX}").status_code == 200
    assert _update(client, "m") == before   # opening the page changes nothing
    hub.calls.clear()
    r = client.post("/api/catalog/updates/check", json={"repos": [MLX, "other/repo"]})
    assert [x["alias"] for x in r.json()["checked"]] == ["m"]
    assert hub.calls == [("repo_detail", MLX, None)]
    assert _update(client, "m")["state"] == "available"


# ------------------------------------------------------------------ Settings
def test_the_update_settings_round_trip(env):
    client, _, _ = env
    body = client.get("/api/automation").json()["settings"]
    assert (body["update"], body["update_check_hours"]) == ("auto", None)
    r = client.put("/api/automation", json=body | {"update": "propose",
                                                   "update_check_hours": 6})
    assert r.status_code == 200
    got = client.get("/api/automation").json()["settings"]
    assert (got["update"], got["update_check_hours"]) == ("propose", 6)
    assert client.get("/api/catalog/updates/status").json()["check_hours"] == 6
    assert client.put("/api/automation",
                      json=got | {"update_check_hours": 0}).status_code == 200
    assert client.get("/api/catalog/updates/status").json()["check_hours"] == 0
    assert client.put("/api/automation",
                      json=got | {"update_check_hours": -1}).status_code == 422


def test_settings_saved_before_updates_still_load(env):
    client, _, _ = env
    with new_session() as session:
        session.add(Setting(key="automation", value={"demand": "auto", "idle": "off",
                                                     "pressure": "propose",
                                                     "archive": "propose"}))
        session.commit()
    got = client.get("/api/automation").json()["settings"]
    assert (got["demand"], got["update"], got["update_check_hours"]) == ("auto", "auto", None)


def test_the_config_default_interval(tmp_path):
    from modelharbor.config import load_settings

    path = tmp_path / "harbor.yml"
    path.write_text("updates:\n  check_hours: 12\n", encoding="utf-8")
    assert load_settings(path).updates.check_hours == 12
    assert Settings().updates.check_hours == 24


# ------------------------------------------------------------------ schema
def test_startup_adds_the_update_columns_to_an_older_database(env):
    client, hub, s = env
    _add(hub, "m")
    dropped = {"artifact": ["update_state", "update_revision", "update_files", "update_error",
                            "update_checked_at", "update_approved"],
               "artifact_file": ["blob_id"]}
    with new_session() as session:   # as a version before update monitoring left it
        for table, columns in dropped.items():
            for column in columns:
                session.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        forget_version(session)
        session.commit()
    client = TestClient(create_app(s))   # the service starts again
    client.app.state.hf = hub
    with new_session() as session:
        for table, columns in dropped.items():
            have = {c["name"] for c in inspect(session.get_bind()).get_columns(table)}
            assert set(columns) <= have
    assert _update(client, "m") is None
    assert client.post("/api/catalog/updates/check").status_code == 200
    assert _update(client, "m")["state"] == "current"


# ------------------------------------------------------------------ MCP
def _call(server, name: str, **args):
    result = asyncio.run(server.call_tool(name, args))
    assert not result.is_error, result
    if result.structured_content is not None:
        value = result.structured_content
        return value.get("result", value) if isinstance(value, dict) else value
    return json.loads(result.content[0].text)


def test_list_models_shows_the_update_read_only(env):
    client, hub, _ = env
    _add(hub, "m")
    server = build(client)
    assert _call(server, "list_models")[0]["update"] is None
    hub.commit(MLX, REV2, tokenizer__json=(70, None, _blob(42)))
    client.post("/api/catalog/updates/check")
    [m] = _call(server, "list_models")
    assert m["update"] == {"state": "available", "latest_revision": REV2}


def _select(art_id: int, include: list[str]) -> None:
    """The artifact as a registry import with this include leaves it: the lock holds only
    the files the include selects."""
    import fnmatch

    with new_session() as session:
        art = session.get(Artifact, art_id)
        art.include = include
        for f in list(art.files):
            if not any(fnmatch.fnmatchcase(f.path, p) for p in include):
                art.files.remove(f)
        session.commit()


def test_a_mixed_include_keeps_its_literal_paths(env):
    _, hub, _ = env
    a = _add(hub, "m")
    _select(a, ["*.safetensors", "config.json"])
    hub.commit(MLX, REV2, README__md=(12, None, _blob(40)))
    _check(hub, a)
    assert (_art(a).update_state, _art(a).update_files) == ("current", [])
    hub.commit(MLX, REV3, config__json=(51, None, _blob(41)))
    _check(hub, a)
    assert (_art(a).update_state, _art(a).update_files) == ("available", ["config.json"])
