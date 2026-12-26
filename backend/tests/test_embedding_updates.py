"""The update rule asks first for an embedding model (issue 236; docs/tiering.md, "Updates",
"Embedding models ask first"): with the rule on automatic, the update of an embedding model,
and of one whose type the source cannot settle, waits as a proposal; every other model
updates. The type is read from the source before the rule decides, never after."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select
from test_apply_updates import (
    LOCAL_NIGHT,
    LOCAL_NOON,
    REV,
    REV2,
    _check,
    _copies,
    _current,
    _install,
    _jobs,
    _rule,
    _run,
    _served,
    _set,
    env,  # noqa: F401
)
from test_apply_updates import NEW as NEW_FILES
from test_artifact_type import FAILURES, Typed, _put_type, _stored

from modelharbor.catalog.models import Artifact, JobState, TransferJob, utcnow
from modelharbor.db import new_session
from modelharbor.sources.base import SourceRateLimited, SourceUnavailable, waits_on_rate_limit

WARNING = "may have to be rebuilt, even when the vector size is the same"
UNSETTLED = "did not settle"
PROPOSED = [("download", "update", "proposed")]
UPDATED = [("download", "update", "queued")]


def _found(client, hub, kind: str | None, on=("flash",)) -> int:
    """The library's `m`, recorded as this type, with an update the check found."""
    art = _install(hub, on)
    hub.commit(REV2)
    _check(client)
    assert _current(client)["update"]["state"] == "available"
    _put_type(kind)
    return art


def _source(hub, own="unknown", base="unknown") -> tuple[Typed, list[bool]]:
    """What the source says of the type from now on, and a list that grows by one for each
    read of the repository (whether that read would wait out a rate limit)."""
    typed, reads = Typed(hub, own, base), []
    real = hub.repo_detail

    def counted(*args, **kwargs):
        reads.append(waits_on_rate_limit())
        return real(*args, **kwargs)

    hub.repo_detail = counted
    return typed, reads


def _reason() -> str:
    """The reason of the latest update job."""
    with new_session() as session:
        return session.scalars(select(TransferJob).where(
            TransferJob.rule == "update").order_by(TransferJob.id.desc())).first().reason


def _job_id(client) -> int:
    return client.get("/api/jobs").json()["jobs"][0]["id"]


# ------------------------------------------------------------------ a known type
def test_an_embedding_model_waits_as_a_proposal_with_the_warning(env):  # noqa: F811
    client, worker, hub, root = env
    old = _found(client, hub, "embedding")
    _, reads = _source(hub, "embedding")
    # Like any proposal, it does not wait for the housekeeping window.
    _set(client, update="auto", window_start="01:00", window_end="05:00")
    assert _rule(hub, LOCAL_NOON) == PROPOSED
    assert WARNING in _reason()
    for clock in (LOCAL_NOON, LOCAL_NIGHT):
        assert _rule(hub, clock) == []   # neither applied nor proposed again
    _set(client, window_start=None, window_end=None)
    _run(worker)
    assert (_current(client)["id"], _current(client)["revision"]) == (old, REV)
    assert _jobs(client) == [("download", "m", "flash", "update", "proposed")]
    assert _copies(client) == {"m": {"flash": "verified"}}
    assert reads == []   # a proposal reads nothing


@pytest.mark.parametrize("kind", ["text", "reranker", "unknown", "other"])
def test_other_models_update_as_before(env, kind):  # noqa: F811
    client, _, hub, _ = env
    _found(client, hub, kind)
    _source(hub, kind)
    _set(client, update="auto")
    assert _rule(hub) == UPDATED
    assert _current(client)["revision"] == REV2
    assert "rebuilt" not in _reason()


def test_a_proposal_stays_one_when_the_rule_becomes_automatic(env):  # noqa: F811
    client, _, hub, _ = env
    _found(client, hub, "embedding")
    _set(client, update="propose")
    assert _rule(hub) == PROPOSED
    with new_session() as session:   # written before proposals carried the warning
        session.scalars(select(TransferJob)).one().reason = "Update to bbbbbbbb"
        session.commit()
    _set(client, update="auto")
    assert _rule(hub) == []
    assert _jobs(client) == [("download", "m", "flash", "update", "proposed")]
    assert WARNING in _reason() and _current(client)["revision"] == REV


@pytest.mark.parametrize("kind", ["embedding", "text", None])
def test_propose_and_off_change_nothing_but_the_warning(env, kind):  # noqa: F811
    client, _, hub, _ = env
    _found(client, hub, kind)
    _, reads = _source(hub, "embedding")
    _set(client, update="off")
    assert _rule(hub) == [] and _jobs(client) == []
    _set(client, update="propose")
    assert _rule(hub) == PROPOSED
    plain = f"Update to {REV2[:8]}: 1 file changed on the source"
    assert _reason().startswith(plain)
    assert (_reason() != plain, WARNING in _reason()) == (kind == "embedding",) * 2
    assert reads == [] and _stored() == {"m": kind}
    _set(client, update="off")
    assert _rule(hub) == []
    assert _jobs(client) == [("download", "m", "flash", "update", "cancelled")]


def test_dismissed_it_stays_quiet_and_approved_it_updates_every_tier(env):  # noqa: F811
    client, worker, hub, root = env
    _found(client, hub, "embedding", on=("ssd", "flash", "archive"))
    _set(client, update="auto", dismiss_days=7)
    assert _rule(hub) == PROPOSED
    job = _job_id(client)
    assert client.post(f"/api/jobs/{job}/cancel").json()["state"] == "cancelled"
    assert _rule(hub) == []
    with new_session() as session:
        session.get(TransferJob, job).finished = utcnow() - dt.timedelta(days=8)
        session.commit()
    assert _rule(hub) == PROPOSED   # raised again, still only as a proposal

    r = client.post(f"/api/jobs/{_job_id(client)}/approve")
    assert r.status_code == 200, r.text
    assert _current(client)["revision"] == REV2
    _run(worker)
    tiers = ("ssd", "flash", "archive")
    assert _copies(client) == {"m": dict.fromkeys(tiers, "verified")}
    assert [_served(root, t) for t in tiers] == [NEW_FILES] * 3


def test_a_click_on_update_applies_at_once(env):  # noqa: F811
    client, _, hub, _ = env
    old = _found(client, hub, "embedding")
    _source(hub, "embedding")
    _set(client, update="auto")
    assert _rule(hub) == PROPOSED
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 201
    assert _current(client)["revision"] == REV2
    assert _rule(hub) == []
    assert _jobs(client) == [("download", f"m@{REV[:8]}", "flash", "update", "cancelled"),
                             ("download", "m", "flash", "update", "queued")]


@pytest.mark.parametrize(("kind", "asks"), [("embedding", True), (None, True), ("text", False),
                                            ("reranker", False), ("unknown", False)])
def test_the_catalog_says_which_updates_ask_first(env, kind, asks):  # noqa: F811
    client, _, hub, _ = env
    _found(client, hub, kind)
    assert _current(client)["update"]["asks_first"] is asks


# ------------------------------------------------------------------ an empty type
@pytest.mark.parametrize(("own", "base", "stored", "proposed"), [
    ("embedding", "unknown", "embedding", True),
    ("unknown", "embedding", "embedding", True),
    *[("unknown", e, None, True) for e in FAILURES],   # nothing is settled
    ("text", "unknown", "text", False),
    ("unknown", "reranker", "reranker", False),
    ("unknown", "unknown", "unknown", False),   # the source was read and names no type
])
def test_an_empty_type_is_read_before_the_rule_decides(env, own, base, stored,  # noqa: F811
                                                       proposed):
    client, _, hub, _ = env
    _found(client, hub, None)
    typed, reads = _source(hub, own, base)
    _set(client, update="auto")
    assert _rule(hub) == (PROPOSED if proposed else UPDATED)
    assert _stored()["m"] == stored
    assert _current(client)["revision"] == (REV if proposed else REV2)
    assert (WARNING in _reason()) == proposed
    assert (UNSETTLED in _reason()) == (stored is None)
    assert reads and not any(reads) and not typed.waited
    if proposed:   # it waits for the user, not for another read on every pass
        n = len(reads)
        assert _rule(hub) == [] and len(reads) == n
        assert _jobs(client) == [("download", "m", "flash", "update", "proposed")]


def test_a_type_read_outside_the_window_applies_nothing_until_it_opens(env):  # noqa: F811
    client, _, hub, _ = env
    _found(client, hub, None)
    _, reads = _source(hub, "text")
    _set(client, update="auto", window_start="01:00", window_end="05:00")
    assert _rule(hub, LOCAL_NOON) == [] and _jobs(client) == []
    assert _stored() == {"m": "text"} and len(reads) == 1
    assert _rule(hub, LOCAL_NOON) == [] and len(reads) == 1
    assert _rule(hub, LOCAL_NIGHT) == UPDATED


def test_a_repository_that_cannot_be_read_leaves_a_proposal(env):  # noqa: F811
    client, _, hub, _ = env
    _found(client, hub, None)

    def down(*_):
        raise SourceUnavailable("down")

    real, hub.repo_detail = hub.repo_detail, down
    _set(client, update="auto")
    assert _rule(hub) == PROPOSED
    assert UNSETTLED in _reason() and _current(client)["revision"] == REV
    # The next update check settles the type, and the rule decides again.
    hub.repo_detail = real
    typed, _ = _source(hub, "embedding")
    _check(client)
    assert _rule(hub) == []
    assert WARNING in _reason() and UNSETTLED not in _reason()
    typed.own = "text"
    _check(client)
    assert _rule(hub) == UPDATED
    assert _current(client)["revision"] == REV2


def test_a_proposal_without_a_type_is_asked_about_when_the_rule_becomes_automatic(
        env):  # noqa: F811
    client, _, hub, _ = env
    _found(client, hub, None)
    _set(client, update="propose")
    assert _rule(hub) == PROPOSED
    _, reads = _source(hub, "embedding")
    _set(client, update="auto")
    assert _rule(hub) == [] and len(reads) == 1
    assert _jobs(client) == [("download", "m", "flash", "update", "proposed")]
    assert WARNING in _reason() and _stored() == {"m": "embedding"}


def test_a_rate_limited_read_of_the_type_waits_out_the_rest(env, monkeypatch):  # noqa: F811
    from modelharbor.agent import local

    client, worker, hub, _ = env
    _found(client, hub, None)
    _set(client, update="auto")
    clock = [1000.0]
    monkeypatch.setattr(local.time, "monotonic", lambda: clock[0])
    real, reads = hub.repo_detail, []

    def limited(*_):
        reads.append(waits_on_rate_limit())
        raise SourceRateLimited("the source answered 429", 60)

    hub.repo_detail = limited
    worker.tick()
    worker.tick()   # resting: the source is not asked again, and nothing is decided
    assert reads == [False] and worker.source_resting()
    assert _jobs(client) == [] and _stored() == {"m": None}
    clock[0] += 61
    hub.repo_detail = real
    Typed(hub, "embedding")
    worker.tick()
    assert _jobs(client) == [("download", "m", "flash", "update", "proposed")]


# ------------------------------------------------------------------ the read that applies it
@pytest.mark.parametrize("before", ["text", "unknown"])
def test_the_read_that_applies_an_update_can_make_it_a_proposal(env, before):  # noqa: F811
    client, _, hub, _ = env
    old = _found(client, hub, before)
    _, reads = _source(hub, "embedding")
    _set(client, update="auto")
    assert _rule(hub) == PROPOSED
    assert _current(client)["id"] == old and _stored() == {"m": "embedding"}
    assert WARNING in _reason() and len(reads) == 1
    assert _rule(hub) == [] and len(reads) == 1   # recorded: not read again on every pass


@pytest.mark.parametrize("before", [None, "text"])
@pytest.mark.parametrize("act", ["hold", "update"])
def test_what_the_user_does_during_the_read_counts(env, before, act):  # noqa: F811
    """Held or updated while the source was asked: no proposal, and no type written over."""
    client, _, hub, _ = env
    old = _found(client, hub, before)
    _source(hub, "embedding")
    _set(client, update="auto")
    real = hub.repo_detail

    def acted(*args, **kwargs):
        hub.repo_detail = real
        r = client.patch(f"/api/catalog/artifacts/{old}", json={"held": True}) \
            if act == "hold" else client.post(f"/api/catalog/artifacts/{old}/update")
        assert r.status_code < 300, r.text
        return real(*args, **kwargs)

    hub.repo_detail = acted
    assert _rule(hub) == []
    with new_session() as session:
        assert session.get(Artifact, old).model_type == before
        assert session.scalars(select(TransferJob).where(
            TransferJob.state == JobState.proposed)).all() == []
