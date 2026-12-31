"""The model type recorded with an artifact (issue 285; docs/model-browser.md, "Model type"):
what writes it, what never clears it, and what does not read it. The one decision that does,
the update rule's, is in test_embedding_updates.py."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from databases import forget_version
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text
from test_apply_updates import _current, _install, _set
from test_apply_updates import _make as _updates_env
from test_hold import _provisioning
from test_import import Q4, REPO, REV, REV2, _import, _one, _put
from test_import import _make as _import_env
from test_mcp_tools import _call
from test_ready import _add, _inventory, env  # noqa: F401
from test_updates import GGUF
from test_updates import REV2 as LATER
from test_updates import _add as _lock
from test_updates import _check as _check_at
from test_updates import env as checks  # noqa: F401

from modelharbor.app import create_app
from modelharbor.catalog import updates
from modelharbor.catalog.importer import import_registry
from modelharbor.catalog.models import Artifact, Copy, CopyState, Tier, utcnow
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.sources.base import (
    SourceNotFound,
    SourceRateLimited,
    SourceUnavailable,
    waits_on_rate_limit,
)
from modelharbor.tiers.jobs import current_proposal


class Typed:
    """Gives a fake source model types: `own`, what the repository says itself, and `base`,
    what its base model says (an exception is raised). Counts the reads of the base."""

    def __init__(self, hub, own="unknown", base="unknown"):
        self.own, self.base, self.reads, self.waited = own, base, 0, False
        for name in ("detail", "repo_detail"):
            if hasattr(hub, name):
                setattr(hub, name, self._typed(getattr(hub, name)))
        hub.base_type = self._base_type

    def _typed(self, read):
        def detail(*args, **kwargs):
            found = read(*args, **kwargs)
            found.summary.model_type = self.own
            return found
        return detail

    def _base_type(self, detail):
        self.reads += 1
        self.waited = self.waited or waits_on_rate_limit()
        if isinstance(self.base, Exception):
            raise self.base
        return self.base


def _stored(alias: str = "m") -> dict[str, str | None]:
    """Label -> what the database holds, for every revision of the alias."""
    with new_session() as session:
        return {a.label: a.model_type for a in session.scalars(
            select(Artifact).where(Artifact.alias == alias))}


def _put_type(kind: str | None, alias: str = "m") -> None:
    with new_session() as session:
        for a in session.scalars(select(Artifact).where(Artifact.alias == alias)):
            a.model_type = kind
        session.commit()


def _now_check(client) -> None:
    assert client.post("/api/catalog/updates/check").status_code == 200


FAILURES = [SourceUnavailable("down"), SourceRateLimited("the source answered 429", 60),
            SourceNotFound("gone"), httpx.ConnectError("no route"), ValueError("not JSON")]


# ------------------------------------------------------------------ download
def _download(client, **body):
    return client.post("/api/downloads",
                       json={"repo": REPO, "variant": "Q4", "alias": "m"} | body)


@pytest.mark.parametrize(("own", "base", "stored", "reads"), [
    ("embedding", "text", "embedding", 0),      # the repository's own task decides
    ("unknown", "image", "image", 1),
    ("unknown", "unknown", "unknown", 1),       # asked, and no type is named
    *[("unknown", e, None, 1) for e in FAILURES],   # not settled
])
def test_a_download_records_the_type(tmp_path, own, base, stored, reads):
    client, _, hub, _ = _updates_env(tmp_path)
    source = Typed(hub, own, base)
    r = _download(client)
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["model_type"] == (stored or "unknown")
    assert _stored() == {"m": stored}
    assert source.reads == reads and not source.waited


def test_a_download_request_records_the_type(tmp_path):
    client, _, hub, _ = _updates_env(tmp_path)
    Typed(hub, base="audio")
    r = client.post("/api/downloads/requests", json={"repo": REPO, "variant": "Q4", "alias": "m"})
    assert r.status_code == 201, r.text
    assert _stored() == {"m": "audio"}


def test_a_new_alias_of_a_model_starts_with_its_type(tmp_path):
    client, _, hub, _ = _updates_env(tmp_path)
    _install(hub, ("flash",), model_type="embedding", held=True)
    hub.commit(REV2)
    Typed(hub, base=SourceUnavailable("down"))
    assert _download(client, alias="m2", new_alias=True).status_code == 201
    assert _stored("m2") == {"m2": "embedding"}


# ------------------------------------------------------------------ update
@pytest.mark.parametrize(("own", "base", "before", "after", "reads"), [
    ("reranker", "text", "embedding", "reranker", 0),
    ("unknown", "text", "embedding", "embedding", 0),    # none of its own: the old one's
    ("unknown", "text", None, "text", 1),
    ("unknown", SourceUnavailable("down"), "unknown", "unknown", 1),
    ("unknown", SourceUnavailable("down"), None, None, 1),
])
@pytest.mark.parametrize("click", ["update", "download"])
def test_a_new_revision_has_its_own_type_or_the_old_ones(tmp_path, click, own, base, before,
                                                         after, reads):
    client, _, hub, _ = _updates_env(tmp_path)
    art = _install(hub, ("flash",), model_type=before)
    hub.commit(REV2)
    _now_check(client)
    _put_type(before)
    source = Typed(hub, own, base)
    r = client.post(f"/api/catalog/artifacts/{art}/update") if click == "update" \
        else _download(client)
    assert r.status_code < 300, r.text
    assert _stored() == {"m": after, f"m@{REV[:8]}": before}
    assert source.reads == reads


def test_the_update_rule_records_the_type(tmp_path):
    client, worker, hub, _ = _updates_env(tmp_path)
    _install(hub, ("flash",))
    hub.commit(REV2)
    Typed(hub, "reranker")
    _set(client, update="auto")
    worker.tick()
    assert _current(client)["revision"] == REV2
    assert _stored()["m"] == "reranker"


def test_a_revision_made_current_again_keeps_its_own_type_or_takes_the_newer_ones(tmp_path):
    client, _, hub, _ = _updates_env(tmp_path)
    _install(hub, ())
    hub.commit(REV2)
    source = Typed(hub, "embedding")
    r = _download(client)
    assert r.status_code == 201, r.text
    client.post(f"/api/jobs/{r.json()['job']['id']}/cancel")
    source.own = "unknown"
    assert _stored() == {"m": "embedding", f"m@{REV[:8]}": None}
    assert _download(client, revision=REV).status_code == 201
    assert _stored() == {"m": "embedding", f"m@{REV2[:8]}": "embedding"}
    assert source.reads == 0


# ------------------------------------------------------------------ import
def test_importing_a_found_model_records_the_type(tmp_path):
    client, worker, hub, root = _import_env(tmp_path)
    source = Typed(hub, base="embedding")
    _put(root, "flash", "lmstudio/m-GGUF", Q4)
    hub.results = [REPO]
    found = _one(client, worker)
    assert source.reads == 0   # matching does not ask for it
    r = _import(client, found["id"], alias="m")
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["model_type"] == "embedding" and _stored() == {"m": "embedding"}
    assert source.reads == 1


def test_a_local_artifact_has_no_type_and_the_source_is_not_asked(tmp_path):
    client, worker, hub, root = _import_env(tmp_path)
    source = Typed(hub, "text")
    _put(root, "flash", "own/tune", {"tune-Q4.gguf": b"t" * 100})
    found = _one(client, worker)
    r = _import(client, found["id"], local=True, alias="m")
    assert r.status_code == 201, r.text
    _now_check(client)
    assert r.json()["artifact"]["model_type"] == "unknown" and _stored() == {"m": None}
    assert source.reads == 0


def test_a_registry_import_keeps_a_type_until_the_alias_names_another_repository(tmp_path):
    client, _, _, _ = _import_env(tmp_path / "svc")
    repo = tmp_path / "provisioning"
    _provisioning(repo, REV)
    with new_session() as session:
        import_registry(session, repo)
    assert _stored("big") == {"big": None}
    _put_type("embedding", "big")
    for revision in (REV, REV2):   # the same lock again, then a newer one
        _provisioning(repo, revision)
        with new_session() as session:
            import_registry(session, repo)
        assert _stored("big")["big"] == "embedding"
    for name in ("models.yml", "models.lock.json"):
        path = repo / "storage" / name
        path.write_text(path.read_text(encoding="utf-8").replace("Big-4bit", "Other-4bit")
                        .replace(REV2, "c" * 40), encoding="utf-8")
    with new_session() as session:
        import_registry(session, repo)
    assert _stored("big")["big"] is None


# ------------------------------------------------------------------ the update check
def test_the_check_reads_the_base_once_for_a_repository_and_only_when_needed(checks):  # noqa: F811
    _, hub, _ = checks
    source = Typed(hub, base="embedding")
    ids = [_lock(hub, "four", GGUF, "Q4_K_M"), _lock(hub, "eight", GGUF, "Q8_0")]
    _check_at(hub, *ids)
    assert _stored("four") | _stored("eight") == {"four": "embedding", "eight": "embedding"}
    assert source.reads == 1 and not source.waited
    source.base = "text"   # a type is known: a base never replaces it, and is not read
    _check_at(hub, *ids)
    assert source.reads == 1 and _stored("four") == {"four": "embedding"}
    source.own = "reranker"   # the repository names one now: recorded
    _check_at(hub, *ids)
    assert source.reads == 1
    assert _stored("four") | _stored("eight") == {"four": "reranker", "eight": "reranker"}


@pytest.mark.parametrize("error", FAILURES)
def test_a_base_that_cannot_be_read_fails_no_check_and_settles_nothing(checks, error):  # noqa: F811
    _, hub, _ = checks
    source = Typed(hub, base=error)
    ids = [_lock(hub, "four", GGUF, "Q4_K_M"), _lock(hub, "eight", GGUF, "Q8_0")]
    _check_at(hub, *ids)
    assert source.reads == 1   # not tried again for the second artifact
    with new_session() as session:
        for i in ids:
            art = session.get(Artifact, i)
            assert (art.update_state, art.model_type) == ("current", None)
            assert art.update_checked_at is not None
    source.base = "unknown"
    _check_at(hub, *ids)
    assert _stored("four") == {"four": "unknown"}   # checked: the source names no type


def test_a_failed_check_or_a_missing_task_clears_no_type(checks):  # noqa: F811
    _, hub, _ = checks
    source = Typed(hub, "embedding")
    art = _lock(hub, "four", GGUF, "Q4_K_M")
    _check_at(hub, art)
    source.own = "unknown"
    _check_at(hub, art)
    assert _stored("four") == {"four": "embedding"}
    hub.fail = SourceUnavailable("down")
    _check_at(hub, art)
    assert _stored("four") == {"four": "embedding"}
    with new_session() as session:
        assert session.get(Artifact, art).update_state == "error"


def test_a_base_read_for_one_artifact_replaces_no_type_of_another(checks):  # noqa: F811
    _, hub, _ = checks
    Typed(hub, base="text")
    ids = [_lock(hub, "four", GGUF, "Q4_K_M"),
           _lock(hub, "eight", GGUF, "Q8_0", model_type="embedding")]
    _check_at(hub, *ids)
    assert _stored("four") | _stored("eight") == {"four": "text", "eight": "embedding"}


def test_the_type_is_recorded_when_the_variant_is_gone_and_for_a_held_model(checks):  # noqa: F811
    _, hub, _ = checks
    Typed(hub, "embedding")
    gone = _lock(hub, "four", GGUF, "Q4_K_M")
    held = _lock(hub, "eight", GGUF, "Q8_0", held=True)
    hub.commit(GGUF, LATER, **{"m-Q4_K_M__gguf": None})
    _check_at(hub, gone, held)
    assert _stored("four") | _stored("eight") == {"four": "embedding", "eight": "embedding"}


@pytest.mark.parametrize(("base", "kind"), [
    ("unknown", "audio"), (SourceUnavailable("down"), "audio"), ("speech", "speech")])
def test_a_type_from_before_audio_was_split_is_asked_for_again(checks, base, kind):  # noqa: F811
    _, hub, _ = checks
    four = _lock(hub, "four", GGUF, "Q4_K_M")
    _put_type("audio", "four")
    source = Typed(hub, base=base)
    _check_at(hub, four)
    assert _stored("four") == {"four": kind}
    _check_at(hub, four)
    assert source.reads == (1 if kind == "speech" else 2)   # once settled, not again


def test_the_front_door_is_told_a_known_type_and_nothing_else(env):  # noqa: F811
    _, _, _, sc = env
    _add("m", on=("ssd",))
    for kind in (None, "unknown"):
        _put_type(kind)
        assert "model_type" not in _inventory(sc)["m"]
    for kind in ("speech", "transcription", "audio", "text", "other"):
        _put_type(kind)
        assert _inventory(sc)["m"]["model_type"] == kind


def test_the_worker_pass_fills_in_the_types_of_an_existing_library(checks):  # noqa: F811
    _, hub, settings = checks
    Typed(hub, base="audio")
    _lock(hub, "four", GGUF, "Q4_K_M")
    with new_session() as session:
        updates.check_due(session, hub, settings, None, utcnow() + dt.timedelta(days=2))
    assert _stored("four") == {"four": "audio"}


# ------------------------------------------------------------------ stored and shown
def test_a_database_from_before_model_types_is_upgraded_at_startup(checks):  # noqa: F811
    client, hub, settings = checks
    _lock(hub, "four", GGUF, "Q4_K_M")
    with new_session() as session:
        session.execute(text("ALTER TABLE artifact DROP COLUMN model_type"))
        forget_version(session)
        session.commit()
        assert "model_type" not in {
            c["name"] for c in inspect(session.get_bind()).get_columns("artifact")}
    app = create_app(settings)
    app.state.hf = hub
    client = TestClient(app)
    assert [(a["alias"], a["model_type"]) for a in
            client.get("/api/catalog/artifacts").json()] == [("four", "unknown")]
    assert _stored("four") == {"four": None}
    Typed(hub, "embedding")
    [checked] = client.post("/api/catalog/updates/check").json()["checked"]
    assert checked["model_type"] == "embedding" and _stored("four") == {"four": "embedding"}


def test_the_catalog_and_mcp_return_the_type(env):  # noqa: F811
    client, _, _, _ = env
    _add("m")
    server = build(client)
    for stored, shown in ((None, "unknown"), ("unknown", "unknown"), ("embedding", "embedding")):
        _put_type(stored)
        [row] = client.get("/api/catalog/artifacts").json()
        [listed] = _call(server, "list_models")
        assert row["model_type"] == listed["model_type"] == shown
        assert _call(server, "get_model", model="m")["model_type"] == shown


def test_the_type_changes_nothing_that_decides_about_copies_or_serving(env):  # noqa: F811
    """The same policy, proposal, removal preview, in-use state and front-door inventory,
    whatever the type. (The update rule, outside the policy engine, does read it, and a
    model for images, video or sound has no default engine: test_video_engines.py. The inventory
    names the type.)"""
    client, _, _, sc = env
    _set(client, archive="propose", idle="propose", demand="propose", pressure="propose")
    ids = [_add("m", on=("ssd", "flash")), _add("n", on=("flash",)), _add("o", on=("ssd",))]
    with new_session() as session:   # one that is due for a retirement
        archive = session.scalars(select(Tier).where(Tier.role == "archive")).one()
        art = session.get(Artifact, ids[0])
        art.assigned_tier = archive
        session.add(Copy(artifact=art, tier=archive, path="hf/org/m", state=CopyState.verified))
        session.commit()

    def seen() -> tuple:
        rows = [{k: v for k, v in a.items() if k != "model_type"}
                for a in client.get("/api/catalog/artifacts").json()]
        with new_session() as session:
            proposal = current_proposal(session, now=utcnow().replace(hour=0, minute=0, second=0,
                                                                      microsecond=0))
        told = {alias: {k: v for k, v in m.items() if k != "model_type"}
                for alias, m in _inventory(sc).items()}
        return rows, proposal, told

    before = seen()
    assert before[1].actions and before[2]
    for kind in ("text", "embedding", "reranker", "other", "unknown"):
        for alias in ("m", "n", "o"):
            _put_type(kind, alias)
        assert seen() == before
