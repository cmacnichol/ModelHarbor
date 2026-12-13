"""A removal that fails part way or before it starts (issue 100).

A failed removal that deleted nothing leaves its copy verified; one that deleted some files
leaves it partial. Either way the removal stays wanted, so Retry runs it again and finishes
it once the file can be deleted, and a move request is not done while files are left.
"""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from test_host_agent import (  # noqa: F401  (world is a fixture)
    FILES,
    _add_agent,
    _artifact,
    _copies,
    _host,
    _jobs,
    _markers,
    world,
)

from modelharbor.agent import executor
from modelharbor.agent.spec import JobResult, JobSpec, Place
from modelharbor.agent.transfer import FileSpec
from modelharbor.catalog.models import Copy, CopyState, JobState, Tier, TransferJob
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers import jobs as jobq

WINDOWS = os.name == "nt"
ROOT_USER = not WINDOWS and os.geteuid() == 0


@contextlib.contextmanager
def undeletable(path: Path) -> Iterator[None]:
    """While open, deleting `path` fails: on Windows another handle holds it open (as an
    engine with the model loaded would); on POSIX its folder loses write permission (a
    read-only mount or a share that refuses the delete)."""
    if WINDOWS:
        with path.open("rb"):
            yield
        return
    folder = path.parent
    mode = folder.stat().st_mode
    folder.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    try:
        yield
    finally:
        folder.chmod(mode)


needs_permissions = pytest.mark.skipif(
    ROOT_USER, reason="root deletes files in a folder without write permission")


class Report:
    def progress(self, n: int) -> None:
        pass

    def status(self, text: str) -> None:
        pass

    def checkpoint(self) -> None:
        pass

    def confirm(self) -> bool:
        return True


def _remove_spec(folder: str, files: dict[str, bytes]) -> JobSpec:
    return JobSpec(job=1, claim="c1", op="remove", dest=Place("flash", folder),
                   files=[FileSpec(p, len(b)) for p, b in files.items()])


# Lock order: the top file goes first, then the one in the sub folder.
TWO = {"model.safetensors": b"w" * 64, "sub/config.json": b"{}"}


def _put(root: Path, folder: str, files: dict[str, bytes]) -> None:
    for path, data in files.items():
        target = root / folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


# ------------------------------------------------------------------ the executor
@needs_permissions
def test_a_removal_that_deleted_nothing_reports_untouched(tmp_path):
    root = tmp_path / "flash"
    _put(root, "hf/org/m", TWO)
    spec = _remove_spec("hf/org/m", TWO)
    with undeletable(root / "hf/org/m/model.safetensors"):   # the first file in the lock
        result = executor.run(spec, {"flash": root}, Report())
    assert result.status == "failed" and result.touched is False
    assert result.reason and "removing from hf/org/m" in result.reason
    assert sorted(p.name for p in (root / "hf/org/m").rglob("*") if p.is_file()) == [
        "config.json", "model.safetensors"]

    again = executor.run(spec, {"flash": root}, Report())
    assert (again.status, again.touched) == ("done", True)
    assert not (root / "hf").exists()   # the empty folders went too, up to the tier root


@needs_permissions
def test_a_removal_that_deleted_some_files_reports_touched(tmp_path):
    root = tmp_path / "flash"
    _put(root, "hf/org/m", TWO)
    spec = _remove_spec("hf/org/m", TWO)
    with undeletable(root / "hf/org/m/sub/config.json"):
        result = executor.run(spec, {"flash": root}, Report())
    assert result.status == "failed" and result.touched is True
    assert not (root / "hf/org/m/model.safetensors").exists()
    assert (root / "hf/org/m/sub/config.json").exists()

    again = executor.run(spec, {"flash": root}, Report())
    assert again.status == "done"
    assert not (root / "hf").exists()


def test_a_removal_of_files_already_gone_is_done_and_untouched(tmp_path):
    root = tmp_path / "flash"
    (root / "hf/org/m").mkdir(parents=True)
    result = executor.run(_remove_spec("hf/org/m", TWO), {"flash": root}, Report())
    assert (result.status, result.touched) == ("done", False)


# ------------------------------------------------------------------ the service
def _two_copies(client, roots) -> int:
    """The artifact `m` with verified copies on ssd and flash, its files on both."""
    art = _artifact(roots, on="flash")
    for path, data in FILES.items():
        target = roots["ssd"] / "hf/org/m" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    with new_session() as session:
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(Copy(artifact_id=art, tier=ssd, path="hf/org/m", state=CopyState.verified))
        session.commit()
    return art


def _ready(client, roots):
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    return agent


def _reconcile(settings) -> None:
    with new_session() as session:
        jobq.reconcile(session, settings.policy.idle_days)


def _move_to_flash(client, settings) -> int:
    """A one-time move to flash: its copy is there, so it only removes the ssd copy."""
    r = client.post("/api/moves", json={"artifact": "m", "tier": "flash"})
    assert r.status_code == 201, r.text
    _reconcile(settings)
    assert _jobs(client)[-1] == ("remove", "ssd", "queued", None)
    return r.json()["id"]


def _move_state(client, move_id) -> str:
    return client.get(f"/api/moves/{move_id}").json()["state"]


def _remove_job(client) -> dict:
    return next(j for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "remove")


def _retry_and_finish(client, settings, roots, agent, move_id) -> None:
    job = _remove_job(client)
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    _reconcile(settings)   # the worker's pass: the removal is still wanted
    assert _remove_job(client)["state"] == "queued"
    assert agent.once() is True
    assert _remove_job(client)["state"] == "done"
    assert _copies(client) == {"flash": "verified"}
    assert not (roots["ssd"] / "hf").exists()
    _reconcile(settings)
    assert _move_state(client, move_id) == "done"


@needs_permissions
def test_a_failed_removal_that_deleted_nothing_keeps_the_copy_verified(world):  # noqa: F811
    client, settings, roots = world
    agent = _ready(client, roots)
    _two_copies(client, roots)
    move_id = _move_to_flash(client, settings)
    # FILES lists model.safetensors first, so nothing is deleted.
    with undeletable(roots["ssd"] / "hf/org/m/model.safetensors"):
        assert agent.once() is True
    job = _remove_job(client)
    assert job["state"] == "failed" and "removing from hf/org/m" in job["detail"]
    assert _copies(client) == {"ssd": "verified", "flash": "verified"}
    assert (roots["ssd"] / "hf/org/m/model.safetensors").exists()
    _reconcile(settings)
    assert _move_state(client, move_id) == "approved"   # not done while files are left
    _retry_and_finish(client, settings, roots, agent, move_id)


@needs_permissions
def test_a_failed_removal_that_deleted_some_files_leaves_the_copy_partial(world):  # noqa: F811
    client, settings, roots = world
    agent = _ready(client, roots)
    _two_copies(client, roots)
    move_id = _move_to_flash(client, settings)
    with undeletable(roots["ssd"] / "hf/org/m/sub/config.json"):
        assert agent.once() is True
    assert _remove_job(client)["state"] == "failed"
    assert _copies(client) == {"ssd": "partial", "flash": "verified"}
    assert not (roots["ssd"] / "hf/org/m/model.safetensors").exists()
    assert (roots["ssd"] / "hf/org/m/sub/config.json").exists()
    _reconcile(settings)
    assert _move_state(client, move_id) == "approved"
    _retry_and_finish(client, settings, roots, agent, move_id)


@pytest.mark.parametrize(("touched", "state"), [(False, CopyState.verified),
                                                 (True, CopyState.partial)])
def test_apply_keeps_a_failed_removals_copy_by_what_it_deleted(world, touched, state):  # noqa: F811
    """Through apply() alone. An older agent sends touched for every removal it started:
    the copy is then partial, never missing, so a retry still runs."""
    client, settings, roots = world
    art = _two_copies(client, roots)
    _move_to_flash(client, settings)
    with new_session() as session:
        job = session.scalars(select(TransferJob).where(TransferJob.op == "remove")).one()
        job.state, job.claim_id = JobState.running, "c1"
        session.commit()
        dispatch.apply(session, job, "c1", JobResult(
            "failed", "removing from hf/org/m: busy", touched=touched), settings)
        row = session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == art, Tier.name == "ssd")).one()
        assert row.state == state
        assert (job.state, job.detail) == (JobState.failed, "removing from hf/org/m: busy")
        jobq.retry(session, job)
    _reconcile(settings)
    assert _remove_job(client)["state"] == "queued"


def test_a_removal_whose_lease_ran_out_leaves_the_copy_partial_and_retry_runs(world):  # noqa: F811
    """Lease expiry: nothing is known about the files, so the copy is partial, never
    missing, and the retried removal stays queued."""
    client, settings, roots = world
    art = _two_copies(client, roots)
    _move_to_flash(client, settings)
    with new_session() as session:
        job = session.scalars(select(TransferJob).where(TransferJob.op == "remove")).one()
        job.state = JobState.running
        dispatch.unconfirm(session, job)
        job.state, job.detail = JobState.failed, dispatch.LEASE_EXPIRED
        session.commit()
        row = session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == art, Tier.name == "ssd")).one()
        assert row.state == CopyState.partial
        jobq.retry(session, job)
    _reconcile(settings)
    assert _remove_job(client)["state"] == "queued"
