"""When the update check writes (issue 296; docs/tiering.md, "Update check"): never while it
waits for the source, repository by repository, and never over what changed meanwhile. A
second connection tries to write before each source request."""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable

import pytest
from databases import on_postgresql
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_updates import (
    GGUF,
    MLX,
    REV,
    REV2,
    REV3,
    Hub,
    _add,
    _art,
    _blob,
    _mlx_files,
    env,  # noqa: F401  (a fixture)
)

from modelharbor import db
from modelharbor.agent.local import Worker
from modelharbor.catalog import updates
from modelharbor.catalog.models import Artifact, ArtifactFile, Tier, utcnow
from modelharbor.db import new_session
from modelharbor.sources.base import SourceRateLimited, SourceUnavailable
from modelharbor.tiers.automation import Automation

REPOS = [f"org/r{n}-mlx-4bit" for n in range(1, 5)]
NEW_TOKENIZER = {"tokenizer__json": (70, None, _blob(35))}


def _can_write() -> bool:
    """Whether another connection could write to every artifact now, without waiting."""
    assert db._engine is not None
    if on_postgresql():
        try:
            with db._engine.connect() as conn:
                conn.execute(text("SELECT id FROM artifact FOR UPDATE NOWAIT")).all()
            return True
        except DBAPIError:
            return False
    conn = sqlite3.connect(db._engine.url.database, timeout=0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


class Watched(Hub):
    """Notes before each request whether another connection could write, then runs what
    `during` holds for that request: (repository, commit or "base")."""

    def __init__(self) -> None:
        super().__init__()
        self.writable: list[tuple[str, str | None, bool]] = []
        self.during: dict[tuple[str, str | None], Callable[[], None]] = {}
        self.base: str | None = "text"

    def _request(self, repo: str, what: str | None) -> None:
        self.writable.append((repo, what, _can_write()))
        act = self.during.get((repo, what))
        if act is not None:
            act()

    def repo_detail(self, repo, revision, memory_budget_gb):
        self._request(repo, revision)
        return super().repo_detail(repo, revision, memory_budget_gb)

    def base_type(self, detail):
        self._request(detail.summary.repo, "base")
        return self.base

    def requests(self) -> list[tuple[str, str | None]]:
        return [(repo, what) for repo, what, _ in self.writable]


@pytest.fixture
def watched(env):  # noqa: F811
    client, _, settings = env
    hub = Watched()
    for repo in REPOS:
        hub.repos[repo] = {REV: _mlx_files()}
        hub.commit(repo, REV2, **NEW_TOKENIZER)
    client.app.state.hf = hub
    return client, hub, settings


def _regular(client, hub, settings) -> None:
    with new_session() as session:
        updates.check_due(session, hub, settings, Automation(), utcnow())


def _check_now(client, hub, settings) -> None:
    assert client.post("/api/catalog/updates/check").status_code == 200


BOTH = pytest.mark.parametrize("run", [_regular, _check_now], ids=["regular", "check-now"])


def _set(art_id: int, **values) -> None:
    with new_session() as session:
        session.execute(update(Artifact).where(Artifact.id == art_id).values(**values))
        session.commit()


def _states(ids: list[int]) -> list[str | None]:
    return [_art(i).update_state for i in ids]


def _raise(e: Exception) -> Callable[[], None]:
    def act() -> None:
        raise e
    return act


# ------------------------------------------------------------------ no open write
@BOTH
def test_no_write_is_open_during_a_request(watched, run):
    _, hub, _ = watched
    ids = [_add(hub, f"m{n}", repo=repo) for n, repo in enumerate(REPOS)]
    run(*watched)
    assert hub.writable == [(repo, what, True) for repo in REPOS for what in (None, "base")]
    assert _states(ids) == ["available"] * 4


@BOTH
def test_no_write_is_open_while_blob_ids_are_read(watched, run):
    """Two artifacts of one repository, locked at two commits: two requests beside the one
    for the latest commit."""
    _, hub, _ = watched
    ids = [_add(hub, f"m{n}", repo=repo, blob_ids=False, model_type="text")
           for n, repo in enumerate(REPOS[:3])]
    second = _add(hub, "second", repo=REPOS[0], blob_ids=False, model_type="text", held=True)
    _set(second, revision=REV2)
    hub.commit(REPOS[0], REV3, config__json=(50, None, _blob(36)))
    run(*watched)
    assert hub.writable == [
        (REPOS[0], None, True), (REPOS[0], REV, True), (REPOS[0], REV2, True),
        (REPOS[1], None, True), (REPOS[1], REV, True),
        (REPOS[2], None, True), (REPOS[2], REV, True)]
    assert _states([*ids, second]) == ["available"] * 3 + ["held"]
    with new_session() as session:
        assert all(f.blob_id or f.sha256 for f in session.scalars(select(ArtifactFile)))


@BOTH
def test_no_write_is_open_while_a_base_model_is_read(watched, run):
    """The first artifact has a type, so only the second one needs the base model."""
    _, hub, _ = watched
    typed = _add(hub, "q4", repo=GGUF, quant="Q4_K_M", model_type="embedding")
    untyped = _add(hub, "q8", repo=GGUF, quant="Q8_0")
    others = [_add(hub, f"m{n}", repo=repo) for n, repo in enumerate(REPOS[:2])]
    run(*watched)
    assert hub.writable == [(repo, what, True) for repo in (GGUF, *REPOS[:2])
                            for what in (None, "base")]
    assert _art(typed).model_type == "embedding"
    assert [_art(i).model_type for i in (untyped, *others)] == ["text"] * 3


def test_no_write_is_open_in_a_worker_pass(watched):
    _, hub, settings = watched
    ids = [_add(hub, f"m{n}", repo=repo, held=True) for n, repo in enumerate(REPOS)]
    Worker(settings, source=hub).tick()
    # Each repository at its latest commit, its base model, and, as the artifact is held, the
    # lock's own commit, for files missing from the entry (issue 455).
    assert len(hub.writable) == 12 and all(ok for *_, ok in hub.writable)
    assert sorted(r for r, at, _ in hub.writable if at == REV) == sorted(REPOS)
    assert _states(ids) == ["held"] * 4


def test_a_callers_open_write_is_saved_before_the_first_request(watched):
    _, hub, _ = watched
    a = _add(hub, "m", repo=REPOS[0])
    with new_session() as session:
        art = session.get(Artifact, a)
        art.held = True
        session.flush()
        assert [x.id for x in updates.check(session, hub, [art], utcnow())] == [a]
        assert art.update_state == "held"   # the caller's own object has the result
    assert all(ok for *_, ok in hub.writable)


# ------------------------------------------------------------------ what an error leaves
def test_a_rate_limit_keeps_the_repositories_before_it(watched):
    _, hub, settings = watched
    ids = [_add(hub, f"m{n}", repo=repo) for n, repo in enumerate(REPOS)]
    hub.during[REPOS[2], None] = _raise(SourceRateLimited("the source answered 429", 60))
    with pytest.raises(SourceRateLimited):
        _regular(*watched)
    assert _states(ids) == ["available", "available", None, None]
    with new_session() as session:
        left = updates.due(session, settings, Automation(), utcnow())
        assert [a.id for a in left] == ids[2:]


def test_a_rate_limit_within_a_repository_keeps_the_artifacts_before_it(watched):
    _, hub, _ = watched
    first = _add(hub, "first", repo=REPOS[0], blob_ids=False)
    second = _add(hub, "second", repo=REPOS[0], blob_ids=False, held=True)
    _set(second, revision=REV2)
    hub.commit(REPOS[0], REV3, config__json=(50, None, _blob(36)))
    hub.during[REPOS[0], REV2] = _raise(SourceRateLimited("the source answered 429", 60))
    with pytest.raises(SourceRateLimited):
        _regular(*watched)
    assert _states([first, second]) == ["available", None]


@BOTH
def test_an_unexpected_error_keeps_the_repositories_before_it(watched, run):
    _, hub, _ = watched
    ids = [_add(hub, f"m{n}", repo=repo) for n, repo in enumerate(REPOS)]
    hub.during[REPOS[3], None] = _raise(RuntimeError("a bug"))
    with pytest.raises(RuntimeError, match="a bug"):
        run(*watched)
    assert _states(ids) == ["available"] * 3 + [None]
    assert _art(ids[3]).update_checked_at is None


@BOTH
def test_a_source_error_is_recorded_and_the_check_goes_on(watched, run):
    _, hub, _ = watched
    ids = [_add(hub, f"m{n}", repo=repo) for n, repo in enumerate(REPOS)]
    hub.during[REPOS[1], None] = _raise(SourceUnavailable("the source did not answer"))
    run(*watched)
    assert _states(ids) == ["available", "error", "available", "available"]


def test_blob_ids_that_cannot_be_read_are_an_error_of_that_lock_only(watched):
    _, hub, _ = watched
    first = _add(hub, "first", repo=REPOS[0], blob_ids=False)
    second = _add(hub, "second", repo=REPOS[0], blob_ids=False, held=True)
    _set(second, revision=REV2)
    hub.commit(REPOS[0], REV3, config__json=(50, None, _blob(36)))
    hub.during[REPOS[0], REV] = _raise(SourceUnavailable("the source did not answer"))
    _check_now(*watched)
    assert _states([first, second]) == ["error", "held"]


# ------------------------------------------------------------------ changed meanwhile
def _supersede(art_id: int) -> None:
    with new_session() as session:
        old = session.get(Artifact, art_id)
        new = Artifact(alias=f"{old.alias}-next", repo=old.repo, format=old.format,
                       quantization=old.quantization, revision=REV2, include=old.include)
        session.add(new)
        session.flush()
        old.superseded_by_id = new.id
        session.commit()


def _delete_file(art_id: int) -> None:
    with new_session() as session:
        session.delete(session.scalars(select(ArtifactFile).where(
            ArtifactFile.artifact_id == art_id, ArtifactFile.path == "config.json")).one())
        session.commit()


def _delete(art_id: int) -> None:
    with new_session() as session:
        session.delete(session.get(Artifact, art_id))
        session.commit()


CHANGES = {
    "superseded": _supersede,
    "removed": lambda i: _set(i, removed_at=dt.datetime(2026, 12, 23, tzinfo=dt.UTC)),
    "another commit": lambda i: _set(i, revision=REV2),
    "another include": lambda i: _set(i, include=["*.safetensors"]),
    "a file gone": _delete_file,
}


@BOTH
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
@pytest.mark.parametrize("when", [None, REV, "base"], ids=["latest", "blob ids", "base"])
def test_an_artifact_changed_during_a_request_gets_no_result(watched, run, change, when):
    _, hub, _ = watched
    ids = [_add(hub, f"m{n}", repo=repo, blob_ids=False)
           for n, repo in enumerate(REPOS[:3])]
    beside = _add(hub, "beside", repo=REPOS[1], held=True)
    before = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    _set(ids[1], update_state="current", update_revision=REV, update_checked_at=before)
    hub.during[REPOS[1], when] = lambda: change(ids[1])
    run(*watched)
    art = _art(ids[1])
    assert (art.update_state, art.update_revision, art.update_checked_at) == (
        "current", REV, before)
    assert _states([ids[0], beside, ids[2]]) == ["available", "held", "available"]


@BOTH
def test_an_artifact_deleted_during_a_request_does_not_stop_the_check(watched, run):
    _, hub, _ = watched
    ids = [_add(hub, f"m{n}", repo=repo) for n, repo in enumerate(REPOS[:3])]
    hub.during[REPOS[1], None] = lambda: _delete(ids[1])
    run(*watched)
    assert _states([ids[0], ids[2]]) == ["available", "available"]
    with new_session() as session:
        assert session.get(Artifact, ids[1]) is None


@BOTH
def test_an_artifact_that_changed_before_its_turn_is_checked_as_it_is(watched, run):
    """Removed or deleted while an earlier repository was read: no request is made for it."""
    _, hub, _ = watched
    ids = [_add(hub, f"m{n}", repo=repo) for n, repo in enumerate(REPOS)]

    def change() -> None:
        CHANGES["removed"](ids[1])
        _delete(ids[2])
        _set(ids[3], held=True)
    hub.during[REPOS[0], None] = change
    run(*watched)
    assert {repo for repo, _ in hub.requests()} == {REPOS[0], REPOS[3]}
    assert _states([ids[0], ids[1], ids[3]]) == ["available", None, "held"]


@BOTH
def test_a_hold_or_assignment_made_during_a_request_counts(watched, run):
    _, hub, _ = watched
    held, released, retired = (
        _add(hub, "held", repo=REPOS[0]), _add(hub, "released", repo=REPOS[1], held=True),
        _add(hub, "retired", repo=REPOS[2]))
    with new_session() as session:
        archive = session.scalars(select(Tier.id).where(Tier.name == "archive")).one()
    hub.during[REPOS[0], None] = lambda: _set(held, held=True)
    hub.during[REPOS[1], None] = lambda: _set(released, held=False)
    hub.during[REPOS[2], None] = lambda: _set(retired, assigned_tier_id=archive)
    run(*watched)
    assert _states([held, released, retired]) == ["held", "available", "retired"]


def test_blob_ids_filled_meanwhile_do_not_count_as_a_change(watched):
    """A second check of the same repository (a model page) filled them in first."""
    _, hub, _ = watched
    a = _add(hub, "m", repo=REPOS[0], blob_ids=False)

    def fill() -> None:
        with new_session() as session:
            for f in session.scalars(select(ArtifactFile)):
                if f.sha256 is None:
                    f.blob_id = _mlx_files()[f.path][2]
            session.commit()
    hub.during[REPOS[0], REV] = fill
    _check_now(*watched)
    art = _art(a)
    assert (art.update_state, art.update_files) == ("available", ["tokenizer.json"])


def test_an_edit_made_during_a_request_is_kept(watched):
    _, hub, _ = watched
    a = _add(hub, "m", repo=REPOS[0])
    hub.during[REPOS[0], None] = lambda: _set(a, user_note="mine", tags=["one"])
    _check_now(*watched)
    art = _art(a)
    assert (art.update_state, art.user_note, art.tags) == ("available", "mine", ["one"])


# ------------------------------------------------------------------ requests
def test_artifacts_at_one_commit_share_its_request(watched):
    _, hub, _ = watched
    for alias in ("one", "two"):
        _add(hub, alias, repo=MLX, blob_ids=False, held=alias == "two")
    hub.commit(MLX, REV2, **NEW_TOKENIZER)
    _check_now(*watched)
    assert hub.requests() == [(MLX, None), (MLX, REV), (MLX, "base")]


def test_the_session_is_left_without_an_open_write(watched):
    _, hub, _ = watched
    a = _add(hub, "m", repo=REPOS[0])
    session: Session
    with new_session() as session:
        updates.check(session, hub, [session.get(Artifact, a)], utcnow())
        assert _can_write()
