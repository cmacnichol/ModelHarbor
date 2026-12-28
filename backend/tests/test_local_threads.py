"""A share that stops answering holds up only the local agent's file work on it (issue 311):
housekeeping goes on, its tier turns not reached, and the job ends by itself. The worker runs
on its real threads, on temporary folders; the calls that block are stand-ins, not a real
outage."""

from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from test_host_agent import (
    _add_agent,
    _artifact,
    _assign,
    _auth,
    _copies,
    _tier_id,
)

from modelharbor.agent import engines as engine_io
from modelharbor.agent import executor, local, runner, transfer
from modelharbor.agent.local import Worker
from modelharbor.app import create_app
from modelharbor.catalog import found
from modelharbor.catalog.models import (
    Artifact,
    JobState,
    Scan,
    ScanState,
    StagingCleanup,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import EngineConfig, Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import dispatch, space
from modelharbor.tiers import jobs as jobq

LOCAL = ("flash", "slow", "cold")   # ssd and far belong to a host agent


class Share:
    """A tier's share that stops answering: listing its folder, a copy that reads from or
    writes to it, and a scan of it block until `answer`."""

    def __init__(self, monkeypatch):
        self.root: Path | None = None
        self.at_copy: Path | None = None   # goes at the start of the next copy that uses it
        self.back = threading.Event()
        self.back.set()
        self.listings = 0       # that blocked
        self.working = threading.Event()   # a job or scan hangs
        listed, copied, scanned = os.scandir, transfer._copy_one, local.scan_tier

        def scandir(path="."):
            if self.gone(path, exact=True):
                self.listings += 1
                self.wait()
            return listed(path)

        def copy_one(src, dst, *args):
            if self.at_copy and (self.under(src, self.at_copy) or self.under(dst, self.at_copy)):
                self.stop(self.at_copy)
            if self.gone(src) or self.gone(dst):
                self.working.set()
                self.wait()
            return copied(src, dst, *args)

        def scan_tier(root, *args):
            if self.gone(root):
                self.working.set()
                self.wait()
            return scanned(root, *args)
        monkeypatch.setattr(os, "scandir", scandir)
        monkeypatch.setattr(transfer, "_copy_one", copy_one)
        monkeypatch.setattr(local, "scan_tier", scan_tier)

    def gone(self, path, exact: bool = False) -> bool:
        if self.back.is_set() or self.root is None:
            return False
        if isinstance(path, int):   # a folder shutil.rmtree has open (macOS, Linux)
            return False
        return self.under(path, self.root, exact)

    @staticmethod
    def under(path, root: Path, exact: bool = False) -> bool:
        plain = transfer.plain_path(Path(path))
        return plain == root or (not exact and root in plain.parents)

    def wait(self) -> None:
        assert self.back.wait(30)

    def stop(self, root: Path) -> None:
        self.root, self.at_copy = root, None
        self.back.clear()

    def stop_at_copy(self, root: Path) -> None:
        """Stop once a copy runs. Stopped before it, a look may say so first on a slow
        machine, and the job then waits instead of hanging."""
        self.at_copy = root

    def answer(self) -> None:
        self.back.set()


class World:
    def __init__(self, client, settings, roots, share, worker):
        self.client, self.settings, self.roots = client, settings, roots
        self.share, self.worker = share, worker

    def tier(self, name: str) -> dict:
        return next(t for t in self.client.get("/api/tiers").json() if t["name"] == name)

    def reached(self) -> dict[str, bool | None]:
        """Each local tier on the Agents page, once it was checked."""
        rows = self.client.get("/api/agents").json()["local"]["tiers"]
        return {t["tier"]: t["reached"] for t in rows if t["checked"]}

    def job(self, job_id: int) -> dict:
        return next(j for j in self.client.get("/api/jobs").json()["jobs"]
                    if j["id"] == job_id)

    def latest(self) -> dict:
        return self.client.get("/api/jobs").json()["jobs"][0]

    def scan(self, name: str) -> int:
        r = self.client.post("/api/scans", json={"tier_id": _tier_id(self.client, name)})
        assert r.status_code == 201, r.text
        return r.json()[0]["id"]

    def scan_row(self, scan_id: int) -> dict:
        return next(s for s in self.client.get("/api/scans").json() if s["id"] == scan_id)

    def hang_a_copy(self, on: str = "flash") -> int:
        """A copy from flash to slow that hangs because the share of `on` is gone."""
        art = _artifact(self.roots, on="flash")
        self.share.stop_at_copy(self.roots[on])
        _assign(self.client, art, "slow")
        self.worker.wake()
        assert self.share.working.wait(10)
        return self.latest()["id"]


def _until(done: Callable[[], object], what: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, what
        time.sleep(0.02)


def _threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("modelharbor-")]


@pytest.fixture
def world(tmp_path, monkeypatch):
    names = ("ssd", "far", "flash", "slow", "cold")
    s = Settings(database_url=database_url(tmp_path), tiers=[
        TierConfig(name=n, level=i, role="serving" if n == "ssd" else "ready",
                   host="local" if n in LOCAL else "ai-01", root=str(tmp_path / n),
                   budget_gb=1, local_agent=n in LOCAL)
        for i, n in enumerate(names, start=1)])
    s.llm.enabled = False
    s.jobs.interval_s = 0.1
    s.agents.engine_interval_s = 0.05
    roots = {n: tmp_path / n for n in names}
    for root in roots.values():
        root.mkdir()
    client = TestClient(create_app(s))
    share, worker = Share(monkeypatch), Worker(s)
    worker.agent.reach_s, worker.agent.probe_timeout_s = 0.2, 1.0
    monkeypatch.setattr(space, "LOCAL_WAIT_S", 0.3)
    yield World(client, s, roots, share, worker)
    share.answer()
    worker.stop()
    for thread in _threads():
        thread.join(20)
    assert _threads() == []


@pytest.fixture
def running(world):
    world.worker.start()
    _until(lambda: len(world.reached()) == len(LOCAL), "the first checks")
    return world


# ------------------------------------------------------------------ not reached
@pytest.mark.parametrize("on", ["flash", "slow"])
def test_a_tier_turns_not_reached_while_a_copy_hangs_on_it(running, on):
    """Its source, or its destination."""
    job = running.hang_a_copy(on)
    _until(lambda: running.reached()[on] is False, f"{on} not reached")
    assert running.reached() == {n: n != on for n in LOCAL}
    shown = running.tier(on)
    assert "does not reach" in shown["access_error"] and "timed out" in shown["access_error"]
    assert running.job(job)["state"] == "running"
    # The other tiers go on being checked, and the blocked look is the only one there is.
    looks: list[str] = []
    real = runner.read_root
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runner, "read_root", lambda r: (looks.append(r.name), real(r)))
        _until(lambda: looks.count("cold") >= 3, "looks at cold")
    assert running.share.listings == 1 and on not in looks
    # The share answers: the job goes on by itself, and the tier is back without a restart.
    running.share.answer()
    _until(lambda: running.job(job)["state"] == "done", "the copy")
    _until(lambda: all(running.reached().values()), f"{on} reached again")
    assert running.job(job)["attempts"] == 1
    assert _copies(running.client)["slow"] == "verified"
    assert running.tier(on)["access_error"] is None


def test_a_tier_turns_not_reached_while_a_scan_of_it_hangs(running):
    running.share.stop(running.roots["flash"])
    scan = running.scan("flash")
    _until(lambda: running.reached()["flash"] is False, "flash not reached")
    running.share.working.wait(1)
    if running.scan_row(scan)["state"] != "running":   # the look came before the scan
        assert "does not reach flash" in running.scan_row(scan)["detail"]
    running.share.answer()
    _until(lambda: running.scan_row(scan)["state"] == "done", "the scan")
    _until(lambda: all(running.reached().values()), "flash reached again")


def test_a_running_scan_that_hangs_stays_running(world, monkeypatch):
    world.scan("flash")
    world.share.stop(world.roots["flash"])
    # The scan starts before the first look knows better.
    monkeypatch.setattr(world.worker._looked, "wait", lambda _t: True)
    monkeypatch.setattr(world.worker.agent, "check_access", _late(world))
    world.worker.start()
    assert world.share.working.wait(10)
    _until(lambda: world.reached().get("flash") is False, "flash not reached")
    # Each tier's result is saved by itself, so the others may follow a moment later.
    _until(lambda: len(world.reached()) == len(LOCAL), "the first checks")
    assert world.scan_row(1)["state"] == "running"
    assert {n: r for n, r in world.reached().items() if n != "flash"} == {
        "slow": True, "cold": True}


def _late(world):
    """The checks, held back until the scan hangs. Not each look: all looks share one deadline,
    and a scan slow to start would have every tier miss it."""
    real = world.worker.agent.check_access

    def check_access(*args, **kwargs):
        world.share.working.wait(10)
        return real(*args, **kwargs)
    return check_access


def test_a_tier_without_work_turns_not_reached(running):
    running.share.stop(running.roots["cold"])
    _until(lambda: running.reached()["cold"] is False, "cold not reached")
    art = _artifact(running.roots, on="flash")   # the healthy tiers work on
    _assign(running.client, art, "slow")
    running.worker.wake()
    _until(lambda: _copies(running.client).get("slow") == "verified", "a copy beside it")
    # A job for the tier waits instead of hanging on it.
    _assign(running.client, art, "cold")
    running.worker.wake()
    _until(lambda: running.latest()["tier"] == "cold", "the next job")
    assert "does not reach cold" in running.latest()["waits_for"]
    running.share.answer()
    _until(lambda: _copies(running.client).get("cold") == "verified", "the copy to cold")


# ------------------------------------------------------------------ housekeeping
def test_housekeeping_goes_on_while_a_copy_hangs(running, monkeypatch):
    """A host agent's lost job ends, an assignment on its tiers is queued, engines are read."""
    client = running.client
    agent_id, token = _add_agent(client, tiers=("ssd", "far"))
    roots = {n: running.roots[n] for n in ("ssd", "far")}
    lost = _artifact(running.roots, on="far", alias="lost")
    wanted = _artifact(running.roots, on="far", alias="wanted")
    _reach(client, token, roots)
    reads: list[float] = []
    monkeypatch.setattr(engine_io, "read_all",
                        lambda *_a, **_k: reads.append(time.monotonic()) or [])
    running.settings.engines = [EngineConfig(name="e", type="omlx", url="http://127.0.0.1:9")]
    hung = running.hang_a_copy()

    _assign(client, lost, "ssd")
    out = client.post("/api/agent/jobs/claim", json={"ops": []}, headers=_auth(token)).json()
    claimed = out["spec"]["job"]
    with new_session() as session:
        session.execute(update(TransferJob).where(TransferJob.id == claimed).values(
            lease_until=utcnow() - dt.timedelta(seconds=1)))
        session.commit()
    _until(lambda: running.job(claimed)["state"] == "queued", "the lost job")   # to retry
    with new_session() as session:   # as an assignment no request reconciled
        session.execute(update(Artifact).where(Artifact.id == wanted).values(
            assigned_tier_id=_tier_id(client, "ssd")))
        session.commit()
    _until(lambda: running.latest()["artifact"] == "wanted", "the assignment")
    assert (running.latest()["state"], running.latest()["has_agent"]) == ("queued", True)
    before = len(reads)
    _until(lambda: len(reads) > before + 2, "engine reads")
    assert running.job(hung)["state"] == "running"


def _reach(client, token, roots) -> None:
    from test_host_agent import _host, _markers

    _markers(client, token, roots)
    _host(client, token, roots).hello()


@pytest.mark.parametrize("where", ["view", "staging"])
def test_housekeeping_goes_on_while_other_file_work_hangs(world, monkeypatch, where):
    held, go = threading.Event(), threading.Event()

    def hang(*_args, **_kwargs):
        held.set()
        go.wait(20)
    if where == "view":
        monkeypatch.setattr(world.worker.agent, "tend_views", hang)
    else:
        with new_session() as session:
            session.add(StagingCleanup(tier_id=_tier_id(world.client, "flash"),
                                       folder=".modelharbor-staging/job9"))
            session.commit()
        monkeypatch.setattr(local, "remove_staging", hang)
    world.worker.start()
    try:
        assert held.wait(10)
        _assign(world.client, _artifact(world.roots, on="flash"), "slow")
        first = world.worker.last_pass
        _until(lambda: world.worker.last_pass > first, "housekeeping")
        with new_session() as session:   # nothing locks the rows meanwhile
            session.execute(update(StagingCleanup).values(folder=StagingCleanup.folder))
            session.execute(update(Tier).values(budget_gb=Tier.budget_gb))
            session.commit()
    finally:
        go.set()


# ------------------------------------------------------------------ what waits says so
def test_a_job_and_a_scan_behind_a_hung_job_say_so(running):
    job = running.hang_a_copy()
    _until(lambda: running.reached()["flash"] is False, "flash not reached")
    art = _artifact(running.roots, on="slow", alias="n")
    _assign(running.client, art, "cold")
    behind = running.latest()
    scan = running.scan("cold")
    why = f"runs one job or scan at a time, and job {job} (copy of m, slow) is running"
    assert (behind["artifact"], behind["state"]) == ("n", "queued")
    behind = running.job(behind["id"])
    assert why in behind["waits_for"]
    assert "does not reach flash" in behind["waits_for"]
    assert why in running.scan_row(scan)["detail"]
    running.share.answer()
    _until(lambda: running.job(behind["id"])["state"] == "done", "the job behind")
    _until(lambda: running.scan_row(scan)["state"] == "done", "the scan behind")


def test_a_move_behind_a_hung_job_says_so(running):
    job = running.hang_a_copy()
    _artifact(running.roots, on="slow", alias="n")
    r = running.client.post("/api/moves", json={"artifact": "n", "tier": "cold"})
    assert r.status_code == 201, r.text
    _until(lambda: running.latest()["artifact"] == "n", "its job")
    row = next(m for m in running.client.get("/api/moves").json() if m["artifact"] == "n")
    assert row["phase"] == "queued", row
    assert f"job {job} (copy of m, slow) is running" in row["reason"]


# ------------------------------------------------------------------ the check that writes
def test_no_probe_file_is_written_where_a_job_runs(running, monkeypatch):
    probes: list[str] = []
    real = runner.write_probe
    monkeypatch.setattr(runner, "write_probe", lambda root, name: (
        probes.append(Path(root).name), real(root, name)))
    held, go = threading.Event(), threading.Event()
    copied = transfer._copy_one

    def slow_copy(*args):   # a healthy share: only the copy takes long
        held.set()
        assert go.wait(20)
        copied(*args)
    monkeypatch.setattr(transfer, "_copy_one", slow_copy)
    _assign(running.client, _artifact(running.roots, on="flash"), "slow")
    running.worker.wake()
    assert held.wait(10)
    try:
        time.sleep(0.3)   # a check that began before the claim is over
        running.worker.agent.access_s = 0.0   # the full check is due all the time
        probes.clear()
        _until(lambda: probes.count("cold") >= 3, "checks of cold")
        assert set(probes) == {"cold"}
        running.worker.agent.access_s = 1800.0
        time.sleep(0.5)
        probes.clear()
    finally:
        go.set()
    # Held back, and not due by the clock any more: they run because the job ended.
    _until(lambda: {"flash", "slow"} <= set(probes), "the checks held back")


def test_work_that_begins_during_a_check_keeps_the_probe_file_away(world, monkeypatch):
    agent = world.worker.agent
    real = runner.read_root
    wrote: list[str] = []
    monkeypatch.setattr(runner, "write_probe", lambda root, _n: wrote.append(root.name))

    def read_root(root):
        real(root)
        if root.name == "flash":
            agent._began("c1", ["flash"])   # a job is claimed while the folder is listed
    monkeypatch.setattr(runner, "read_root", read_root)
    with new_session() as session:
        agent.check_access(session)
        assert sorted(wrote) == ["cold", "slow"]
        agent._ended()
        monkeypatch.setattr(runner, "read_root", real)
        assert agent.check_access(session) == ["flash"] and wrote[-1] == "flash"


def test_a_folder_the_user_changed_during_a_look_keeps_no_result_of_the_old_one(world,
                                                                               monkeypatch):
    real = runner.read_root

    def read_root(root):
        real(root)
        if root.name == "flash":
            with new_session() as other:
                other.execute(update(Tier).where(Tier.name == "flash").values(
                    folder="other", local_access=None))
                other.commit()
    monkeypatch.setattr(runner, "read_root", read_root)
    with new_session() as session:
        world.worker.agent.check_access(session)
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        assert tier.local_access is None


# ------------------------------------------------------------------ cancel and stop
def _second_hangs(blocked):
    """The first file of a copy is staged before the share is gone."""
    files: list[str] = []

    def copy_one(src, dst, *args):
        files.append(src.name)
        if len(files) > 1:
            return blocked(src, dst, *args)
        dst.parent.mkdir(parents=True)
        dst.write_bytes(b"staged")
        return None
    return copy_one


def test_a_cancelled_job_ends_itself_and_keeps_its_staging_until_then(running, monkeypatch):
    monkeypatch.setattr(transfer, "_copy_one", _second_hangs(transfer._copy_one))
    job = running.hang_a_copy()
    staging = running.roots["slow"] / ".modelharbor-staging"
    assert len(list(staging.iterdir())) == 1
    assert running.client.post(f"/api/jobs/{job}/cancel").status_code == 200
    first = running.worker.last_pass
    _until(lambda: running.worker.last_pass > first + dt.timedelta(seconds=0.5), "passes")
    assert running.job(job)["state"] == "cancelling"
    assert len(list(staging.iterdir())) == 1
    # Still assigned to slow, the next pass would queue the copy again, which the last check
    # below could then see.
    art = running.job(job)["artifact_id"]
    r = running.client.patch(f"/api/catalog/artifacts/{art}", json={"assigned_tier_id": None})
    assert r.status_code == 200, r.text
    running.share.answer()
    _until(lambda: running.job(job)["state"] == "cancelled", "the cancel")
    _until(lambda: not staging.exists() or not list(staging.iterdir()), "its staging")
    assert _copies(running.client) == {"flash": "verified"}


def test_the_service_stops_while_a_job_hangs(world, monkeypatch):
    app = create_app(world.settings)
    app.state.hf = None
    art = _artifact(world.roots, on="flash")
    with TestClient(app):
        worker = app.state.worker
        _until(lambda: len(world.reached()) == len(LOCAL), "the first checks")
        world.share.stop_at_copy(world.roots["flash"])
        _assign(world.client, art, "slow")
        worker.wake()
        assert world.share.working.wait(10)
        began = time.monotonic()
    assert time.monotonic() - began < 2
    hung = [t.name for t in _threads()]
    assert all(t.daemon for t in _threads())   # the process does not wait for it either
    _until(lambda: [t.name for t in _threads()] == ["modelharbor-files"], str(hung))


def test_the_tiers_page_does_not_wait_for_a_disk(running, monkeypatch):
    go = threading.Event()
    real = shutil.disk_usage
    calls: list[str] = []

    def disk_usage(path):
        if threading.current_thread().name.endswith(str(running.roots["cold"].name)):
            calls.append(str(path))
            go.wait(20)
        return real(path)
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    space._local_cache.clear()
    try:
        for _ in range(2):
            began = time.monotonic()
            shown = {t["name"]: t["agents"][0] for t in
                     running.client.get("/api/tiers").json() if t["name"] in LOCAL}
            assert time.monotonic() - began < 5
            assert shown["cold"]["space_free"] is None
            assert shown["slow"]["space_free"] > 0
            space._local_cache.clear()
        assert len(calls) == 1
    finally:
        go.set()


# ------------------------------------------------------------------ housekeeping's writes
def _queued(world, op: str = "copy") -> int:
    """A job queued by an assignment that is taken back without telling the job list."""
    art = _artifact(world.roots, on="flash")
    _assign(world.client, art, "slow")
    with new_session() as session:
        session.execute(update(Artifact).values(assigned_tier_id=None))
        session.commit()
    return world.latest()["id"]


def test_a_job_claimed_in_the_same_moment_is_not_withdrawn(world):
    job = _queued(world)
    with new_session() as session:
        row = session.get(TransferJob, job)
        assert row.state == JobState.queued
        session.commit()
        with new_session() as other:   # the local agent's thread claims it first
            other.execute(update(TransferJob).where(TransferJob.id == job).values(
                state=JobState.running, claim_id="c1"))
            other.commit()
        assert not jobq.change_open(session, row, state=JobState.cancelled, detail="x")
        assert row.state == JobState.running and row.detail is None
        session.commit()
        assert jobq.reconcile(session).cancelled == []
    assert world.job(job)["state"] == "running"


def test_passes_at_the_same_time_make_one_job_for_one_action(world):
    """Housekeeping, the file thread and requests all bring the job list in line."""
    arts = [_artifact(world.roots, on="flash", alias=f"m{i}") for i in range(4)]
    with new_session() as session:
        session.execute(update(Artifact).values(assigned_tier_id=_tier_id(world.client, "slow")))
        session.commit()
    start, errors = threading.Barrier(4), []

    def look() -> None:
        with new_session() as session:
            start.wait(10)
            try:
                jobq.reconcile(session)
            except Exception as e:  # noqa: BLE001 - shown by the test
                errors.append(e)
    threads = [threading.Thread(target=look) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    jobs = world.client.get("/api/jobs").json()["jobs"]
    assert sorted((j["artifact"], j["state"]) for j in jobs) == [
        (f"m{i}", "queued") for i in range(len(arts))]


def test_a_scan_claimed_in_the_same_moment_is_not_parked(world, monkeypatch):
    scan = world.scan("ssd")   # its host agent is not there

    def scan_wait(row, _settings):
        with new_session() as other:
            other.execute(update(Scan).where(Scan.id == scan).values(
                state=ScanState.running.value, claim_id="c1"))
            other.commit()
        return "waiting"
    monkeypatch.setattr(found, "scan_wait", scan_wait)
    with new_session() as session:
        found.park_scans(session, world.settings)
        assert session.get(Scan, scan, populate_existing=True).state == "running"


def test_the_sweep_keeps_the_record_of_a_download_that_just_began(world, monkeypatch):
    """The record and its job come in one transaction, at any moment."""
    from modelharbor.catalog.models import Copy, CopyState

    art = _artifact(world.roots, on="flash")
    slow = _tier_id(world.client, "slow")
    real = dispatch.local_can

    def begin(*args):
        if not begun:
            begun.append(1)
            with new_session() as other:
                other.add(Copy(artifact_id=art, tier_id=slow, path="hf/org/m",
                               state=CopyState.transferring))
                other.add(TransferJob(op="download", artifact_id=art, tier_id=slow,
                                      rule="manual", reason="", bytes_total=1))
                other.commit()
        return real(*args)
    begun: list[int] = []
    with new_session() as session:
        session.add(StagingCleanup(tier_id=slow, folder=".modelharbor-staging/job9"))
        session.add(Copy(artifact_id=art, tier_id=_tier_id(world.client, "cold"),
                         path="hf/org/m", state=CopyState.transferring))   # nothing behind it
        session.commit()
    monkeypatch.setattr(dispatch, "local_can", begin)
    with new_session() as session:
        world.worker.agent.sweep(session)
    assert _copies(world.client) == {"flash": "verified", "slow": "transferring"}


# ------------------------------------------------------------------ all of it together
def test_many_jobs_end_once_with_everything_running_at_the_same_time(running, monkeypatch):
    """The three threads and the requests write to one database; every job runs once."""
    ran: list[int] = []
    real = executor.run

    def run(spec, *args, **kwargs):
        ran.append(spec.job)
        return real(spec, *args, **kwargs)
    monkeypatch.setattr(executor, "run", run)
    running.worker.agent.access_s = 0.0
    arts = {f"m{i}": _artifact(running.roots, on="flash", alias=f"m{i}") for i in range(8)}
    for art in arts.values():
        _assign(running.client, art, "slow")
        running.worker.wake()
    _until(lambda: all(_copies(running.client, a).get("slow") == "verified" for a in arts),
           "all copies", 60)
    for art in arts.values():   # the slow copy stays, the cold one is made
        _assign(running.client, art, "cold")
        running.worker.wake()
    _until(lambda: all(_copies(running.client, a) == {"cold": "verified"} for a in arts),
           "all copies on cold, the hotter ones removed", 60)
    jobs = running.client.get("/api/jobs", params={"limit": 200}).json()["jobs"]
    # A job may have been withdrawn before it began, while a copy of its model ran.
    assert {(j["state"], j["attempts"]) for j in jobs} <= {("done", 1), ("cancelled", 0)}
    done = [j for j in jobs if j["state"] == "done"]
    assert sorted(ran) == sorted(j["id"] for j in done)
    assert sorted((j["op"], j["artifact"], j["tier"]) for j in done) == sorted(
        (op, a, tier) for a in arts for op, tier in (
            ("copy", "slow"), ("remove", "flash"), ("copy", "cold"), ("remove", "slow")))


STUCK = """
import sys, threading, time
from modelharbor.agent import local
from modelharbor.agent.local import Worker
from modelharbor.catalog import found
from modelharbor.catalog.models import Tier
from modelharbor.config import Settings, TierConfig
from modelharbor.db import init_db, new_session
from modelharbor.tiers.store import seed_from_config

s = Settings(database_url=sys.argv[1], tiers=[TierConfig(
    name="flash", level=1, role="serving", host="local", root=sys.argv[2], budget_gb=1,
    local_agent=True)])
init_db(s.database_url)
with new_session() as session:
    seed_from_config(session, s)
    found.queue_scan(session, session.query(Tier).one())
    session.commit()
hangs = threading.Event()
local.scan_tier = lambda *_a: (hangs.set(), time.sleep(600))
worker = Worker(s)
worker.start()
assert hangs.wait(30)
worker.stop()
print("stopped", flush=True)
"""


def test_the_process_ends_while_a_call_is_blocked(tmp_path):
    (tmp_path / "flash").mkdir()
    done = subprocess.run(
        [sys.executable, "-c", STUCK, database_url(tmp_path, "stuck"), str(tmp_path / "flash")],
        capture_output=True, text=True, timeout=90, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, "stopped"), done.stderr
