"""What the job list and the move request list show (issue 332): everything that is not over,
however old, and only the newest of the rest. The Transfers page, its badge and the MCP tools
are built from these two lists."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from test_automation import _add, _call, env  # noqa: F401

from modelharbor.catalog.models import JobState, MoveRequest, MoveState, Tier, TransferJob, utcnow
from modelharbor.db import new_session
from modelharbor.mcp_server import build

WAITS = ("proposed", "queued", "running", "cancelling", "failed")   # for the user or an agent
UI = "/api/jobs?limit=30"   # what the Transfers page asks for


def _job(art: int, state: str, op: str = "copy", tier: str = "flash", n: int = 1) -> int:
    """`n` jobs in a row; the id of the first."""
    with new_session() as s:
        tier_id = s.scalars(select(Tier.id).where(Tier.name == tier)).one()
        ended = utcnow() if state in ("done", "failed", "cancelled") else None
        rows = [TransferJob(op=op, artifact_id=art, tier_id=tier_id, state=JobState(state),
                            rule="request", reason="r", finished=ended) for _ in range(n)]
        s.add_all(rows)
        s.commit()
        return rows[0].id


def _listed(client, url: str = UI) -> dict[int, str]:
    jobs = client.get(url).json()["jobs"]
    assert [j["id"] for j in jobs] == sorted((j["id"] for j in jobs), reverse=True)
    return {j["id"]: j["state"] for j in jobs}


@pytest.fixture
def arts(env) -> tuple[int, int]:  # noqa: F811
    return _add("m"), _add("busy")


def test_a_job_that_waits_is_listed_however_many_newer_ones_finished(env, arts):  # noqa: F811
    client, _, _ = env
    m, busy = arts
    finished = _job(m, "done", op="import")
    # One operation and tier each, so that none replaces another.
    waits = {_job(m, state, op, tier): state for state, op, tier in zip(
        WAITS, ("copy", "copy", "download", "download", "remove"),
        ("ssd", "archive", "ssd", "flash", "ssd"), strict=True)}
    _job(busy, "done", n=20)
    _job(busy, "cancelled", n=20)
    listed = _listed(client)
    assert {i: s for i, s in listed.items() if s in WAITS} == waits
    assert finished not in listed
    assert len(listed) == len(waits) + 30   # the limit still holds for the finished ones


def test_the_limit_counts_finished_jobs_only(env, arts):  # noqa: F811
    client, _, _ = env
    m, busy = arts
    waiting = _job(m, "proposed")
    first = _job(busy, "done", n=60)
    newest = [waiting, *range(first, first + 60)]
    assert sorted(_listed(client, "/api/jobs?limit=2")) == [waiting, *newest[-2:]]
    assert sorted(_listed(client, "/api/jobs?limit=0")) == [waiting]
    assert sorted(_listed(client, "/api/jobs")) == [waiting, *newest[-50:]]


@pytest.mark.parametrize("newer", ["done", "cancelled", "failed", "queued"])
def test_a_failed_job_that_a_newer_one_replaced_leaves_with_the_finished_ones(
        env, arts, newer):  # noqa: F811
    client, _, _ = env
    m, busy = arts
    old, new = _job(m, "failed"), _job(m, newer)
    _job(busy, "done", n=28)
    assert {old, new} <= set(_listed(client))   # it still counts as a recent job
    _job(busy, "done", n=2)
    listed = _listed(client)
    assert old not in listed
    assert (new in listed) == (newer in WAITS)   # the newer one stands for itself


@pytest.mark.parametrize("op, tier, other", [
    ("remove", "flash", False), ("copy", "ssd", False), ("copy", "flash", True)])
def test_a_job_for_something_else_replaces_no_failed_one(
        env, arts, op, tier, other):  # noqa: F811
    client, _, _ = env
    m, busy = arts
    failed = _job(m, "failed")
    _job(busy if other else m, "done", op, tier, n=35)
    assert _listed(client)[failed] == "failed"


def test_every_waiting_move_request_is_listed(env, arts):  # noqa: F811
    client, _, _ = env
    m, busy = arts
    with new_session() as s:
        flash = s.scalars(select(Tier.id).where(Tier.name == "flash")).one()

        def ask(art: int, state: MoveState) -> MoveRequest:
            req = MoveRequest(artifact_id=art, tier_id=flash, source="mcp", state=state.value)
            s.add(req)
            s.flush()
            return req

        gone = ask(m, MoveState.cancelled).id
        pending, approved = ask(m, MoveState.pending).id, ask(busy, MoveState.approved).id
        closed = [ask(busy, MoveState.done).id for _ in range(30)]
        s.commit()
    listed = [r["id"] for r in client.get("/api/moves").json()]
    assert listed == [*reversed(closed), approved, pending]
    assert gone not in listed
    assert [r["id"] for r in client.get("/api/moves?limit=1").json()] == \
        [closed[-1], approved, pending]
    assert [r["id"] for r in _call(build(client), "list_moves")["requests"]] == listed


def test_the_mcp_tools_list_the_same_jobs(env, arts):  # noqa: F811
    client, _, _ = env
    m, busy = arts
    _job(m, "failed", op="download")
    _job(m, "done", op="download")     # replaced it
    waits = [_job(m, "failed", tier="ssd"), _job(m, "proposed", op="remove")]
    _job(busy, "done", n=60)
    out = [j["id"] for j in _call(build(client), "list_jobs", limit=30)["jobs"]]
    assert out == list(_listed(client))
    assert out[-2:] == waits[::-1]
    moves = [j["id"] for j in _call(build(client), "list_moves")["jobs"]]
    assert moves == list(_listed(client, "/api/jobs"))
