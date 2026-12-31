"""An update transfers only the files whose content changed (issue 320; docs/tiering.md,
"Applying an update"): the files the service lists, the ones the agent keeps, the room both
ask for, and what the job records. Driven through the HTTP API with the local agent on temp
folders, as in test_apply_updates.py; the agent's half also on its own, for each file it must
not keep."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from sqlalchemy import select
from test_apply_updates import (  # noqa: F401  (env is a fixture)
    CONFIG,
    NEW,
    OLD,
    REV,
    REV2,
    _check,
    _copies,
    _install,
    _jobs,
    _run,
    _tier,
    env,
    sha,
)
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _artifact,
    _assign,
    _host,
    _markers,
    world,
)
from test_host_agent import _copies as _copies_of
from test_long_paths import Report

from modelharbor.agent import executor, transfer
from modelharbor.agent.spec import FetchFrom, JobResult, JobSpec, Place, lacked_space
from modelharbor.agent.transfer import FileSpec
from modelharbor.catalog.models import Artifact, ArtifactFile, Copy, CopyState, TransferJob, utcnow
from modelharbor.db import new_session
from modelharbor.tiers import dispatch, jobs, reuse
from modelharbor.tiers.policy import ArtifactView, TierSpec, Trigger, evaluate

CONFIG2 = b'{"a": 2}'            # as long as CONFIG
BIG, SMALL = "m-Q4.gguf", "config.json"
usage = namedtuple("usage", "total used free")


def _folder(root: Path, tier: str) -> Path:
    return root / tier / "hf" / "org" / "m-GGUF"


def _small_change(hub, config: bytes = CONFIG2) -> None:
    hub.commits[REV2] = {BIG: OLD, SMALL: config}


def _update(client, old: int) -> None:
    _check(client)
    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 201, r.text


def _job(op: str = "download", tier: str = "flash") -> TransferJob:
    with new_session() as session:
        job = session.scalars(select(TransferJob).where(
            TransferJob.op == op, TransferJob.tier_id == _tier(session, tier).id)).one()
        session.expunge(job)
        return job


def _new() -> dict[str, str | None]:
    """The new revision's lock: path -> sha256."""
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.revision == REV2)).one()
        return {f.path: f.sha256 for f in art.files}


@pytest.fixture
def moved(env, monkeypatch):  # noqa: F811
    """What the local agent transfers: ("download", path) and ("copy", tier, path)."""
    _, worker, _, root = env
    out: list[tuple] = []
    fetch, copy_one = worker.agent.fetch, transfer._copy_one

    def fetched(repo, revision, path, directory, progress):
        out.append(("download", path))
        fetch(repo, revision, path, directory, progress)

    def copied(src, dst, spec, progress):
        out.append(("copy", transfer.plain_path(dst).relative_to(root).parts[0], spec.path))
        copy_one(src, dst, spec, progress)

    worker.agent.fetch = fetched
    monkeypatch.setattr(transfer, "_copy_one", copied)
    return out


@pytest.fixture
def wire(monkeypatch):
    """Every job goes to the agent and back as a host agent's does, as JSON. The function set
    in `edit` may change the description on the way."""
    run, seen = executor.run, {"specs": [], "edit": lambda d: d}

    def over(spec, *args, **kw):
        data = seen["edit"](json.loads(json.dumps(spec.to_dict())))
        seen["specs"].append(data)
        result = run(JobSpec.from_dict(data), *args, **kw)
        return JobResult.from_dict(json.loads(json.dumps(result.to_dict())))

    monkeypatch.setattr(executor, "run", over)
    return seen


# ------------------------------------------------------------------ the whole update
def test_only_the_changed_file_is_downloaded_and_copied(env, moved, wire):  # noqa: F811
    client, worker, hub, root = env
    tiers = ("ssd", "fast", "flash", "archive")
    old = _install(hub, tiers)
    before = {t: (_folder(root, t) / BIG).stat() for t in tiers}
    _small_change(hub)
    _update(client, old)
    _run(worker, 5)
    # `fast` is the hottest ready tier with the older revision: the download lands there.
    assert moved[0] == ("download", SMALL)
    assert sorted(moved[1:]) == [("copy", t, SMALL) for t in ("archive", "flash", "ssd")]
    assert _copies(client) == {"m": dict.fromkeys(tiers, "verified")}
    for t in tiers:
        folder, was = _folder(root, t), before[t]
        assert (folder / SMALL).read_bytes() == CONFIG2
        now = (folder / BIG).stat()
        assert (now.st_ino, now.st_mtime_ns) == (was.st_ino, was.st_mtime_ns)
        assert not (root / t / ".modelharbor-staging").exists()
    with new_session() as session:
        done = session.scalars(select(TransferJob)).all()
        assert len(done) == 4
        assert {(j.bytes_kept, j.bytes_done, j.bytes_total) for j in done} == {
            (len(OLD), len(OLD) + len(CONFIG2), len(OLD) + len(CONFIG2))}
        assert {c.bytes for c in session.scalars(select(Copy))} == {len(OLD) + len(CONFIG2)}
    # A job that kept files has its size and duration, and no speed.
    stats = client.get("/api/jobs/stats", params={"days": 0}).json()["groups"]
    assert len(stats) == 4
    for g in stats:
        assert g["bytes"] == len(OLD) + len(CONFIG2)
        assert (g["done"], g["timed"], g["median_bytes_per_s"]) == (1, 1, None)
        assert g["median_seconds"] is not None


def test_a_file_without_a_sha256_is_kept_by_its_blob_id(env, moved):  # noqa: F811
    client, worker, hub, root = env
    old = _install(hub, ("flash", "archive"))
    hub.commit(REV2)                     # the weights change; the source hashes no config
    _update(client, old)
    assert _new() == {BIG: sha(NEW), SMALL: None}
    _run(worker)
    assert moved == [("download", BIG), ("copy", "archive", BIG)]
    assert _new() == {BIG: sha(NEW), SMALL: sha(CONFIG)}
    assert (_folder(root, "archive") / SMALL).read_bytes() == CONFIG


@pytest.mark.parametrize("why", ["another blob", "no sha256 in the older lock", "not verified"])
def test_a_file_the_locks_do_not_show_unchanged_is_not_listed(env, moved, why):  # noqa: F811
    client, worker, hub, _ = env
    old = _install(hub, ("flash",))
    hub.commit(REV2)
    if why == "another blob":
        hub.commits[REV2][SMALL] = CONFIG2
    with new_session() as session:
        if why.startswith("no sha256"):
            session.scalars(select(ArtifactFile).where(
                ArtifactFile.path == SMALL)).one().sha256 = None
        session.commit()
    _update(client, old)
    if why == "not verified":
        with new_session() as session:
            session.scalars(select(Copy).where(
                Copy.artifact_id == old)).one().state = CopyState.partial
            session.commit()
    _run(worker, 1)
    assert sorted(m for m in moved if m[0] == "download") == [("download", SMALL),
                                                              ("download", BIG)]
    assert _new()[SMALL] == sha(hub.commits[REV2][SMALL])


def test_a_file_the_older_copy_still_lacks_is_not_listed(env, moved, wire):  # noqa: F811
    """Its lock got the file at its own commit (issue 455), and the copy waits for it."""
    client, worker, hub, root = env
    old = _install(hub, ("flash",))
    hub.commit(REV2)   # only the weights change
    with new_session() as session:
        copy = session.scalars(select(Copy).where(Copy.artifact_id == old)).one()
        copy.missing_files = [{"path": SMALL, "size": len(CONFIG)}]
        session.commit()
    (_folder(root, "flash") / SMALL).unlink()
    _update(client, old)
    _run(worker)
    assert wire["specs"][0]["reuse"] == {}
    assert sorted(m for m in moved if m[0] == "download") == [("download", SMALL),
                                                              ("download", BIG)]
    assert (_folder(root, "flash") / SMALL).read_bytes() == CONFIG
    with new_session() as session:
        new = session.scalars(select(Artifact).where(Artifact.revision == REV2)).one()
        assert [(c.state, c.missing_files) for c in new.copies] == [
            (CopyState.verified, None)] * 2   # and the archive's


def test_a_kept_file_is_no_leftover_of_the_older_revision(env, moved):  # noqa: F811
    client, worker, hub, root = env
    hub.commits[REV]["gone.json"] = b"{}"
    old = _install(hub, ("flash", "archive"))
    _small_change(hub)
    _update(client, old)
    _run(worker)
    for t in ("flash", "archive"):
        assert {p.name: p.read_bytes() for p in _folder(root, t).iterdir()} == {
            BIG: OLD, SMALL: CONFIG2}


def test_an_update_that_only_drops_a_file_transfers_none(env, moved):  # noqa: F811
    client, worker, hub, root = env
    old = _install(hub, ("flash", "archive"))
    with new_session() as session:   # a file of the older lock that the newer has not
        session.add(ArtifactFile(artifact_id=old, path="gone.json", size=2, sha256=sha(b"{}")))
        session.commit()
    for t in ("flash", "archive"):
        (_folder(root, t) / "gone.json").write_bytes(b"{}")
    _small_change(hub, CONFIG)
    _update(client, old)
    _run(worker)
    assert moved == []
    for t in ("flash", "archive"):
        assert sorted(p.name for p in _folder(root, t).iterdir()) == [SMALL, BIG]
    assert _copies(client) == {"m": {"flash": "verified", "archive": "verified"}}


@pytest.mark.parametrize("drop", ["the description", "the agent"])
def test_without_the_list_every_file_is_transferred(env, moved, wire, drop):  # noqa: F811
    """A service that sends no `reuse`, and an agent that does not know it: that one's result
    has no `bytes_kept` either, and both look the same from here."""
    client, worker, hub, root = env
    old = _install(hub, ("flash", "archive"))
    _small_change(hub)
    wire["edit"] = (lambda d: {k: v for k, v in d.items() if k != "reuse"}) \
        if drop == "the description" else (lambda d: d | {"reuse": None})
    _update(client, old)
    _run(worker)
    assert sorted(moved) == [("copy", "archive", SMALL), ("copy", "archive", BIG),
                             ("download", SMALL), ("download", BIG)]
    assert _copies(client) == {"m": {"flash": "verified", "archive": "verified"}}
    assert (_folder(root, "archive") / SMALL).read_bytes() == CONFIG2
    assert _job().bytes_kept is None
    speeds = [g["median_bytes_per_s"] for g in client.get(
        "/api/jobs/stats", params={"days": 0}).json()["groups"]]
    assert all(speeds)


def test_a_host_agent_keeps_the_unchanged_files(world, monkeypatch):  # noqa: F811
    """Through its own calls: the description, its progress reports and its result."""
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    old = _artifact(roots, on="ssd", alias="m", files={"w": OLD, "c": CONFIG})
    with new_session() as session:
        session.get(Artifact, old).alias = "was"   # the alias goes to the newer revision
        session.commit()
    new = _artifact(roots, on="flash", alias="m", files={"w": OLD, "c": CONFIG2})
    with new_session() as session:
        session.get(Artifact, new).revision = REV2
        was = session.get(Artifact, old)
        was.superseded_by_id = new
        session.flush()
        was.alias = "m"
        session.commit()
    _assign(client, new, "ssd")
    copied, copy_one = [], transfer._copy_one
    monkeypatch.setattr(transfer, "_copy_one", lambda src, dst, spec, progress: (
        copied.append(spec.path), copy_one(src, dst, spec, progress)))
    agent = _host(client, token, roots)
    agent.hello()
    assert agent.once() is True
    assert copied == ["c"]
    assert _copies_of(client) == {"flash": "verified", "ssd": "verified"}
    assert (roots["ssd"] / "hf/org/m/c").read_bytes() == CONFIG2
    assert _job("copy", "ssd").bytes_kept == len(OLD)


# ------------------------------------------------------------------ failure, cancel, change
def test_a_failed_download_leaves_the_older_revision_and_retry_finishes(env):  # noqa: F811
    client, worker, hub, root = env
    old = _install(hub, ("flash",))
    _small_change(hub)

    def broken():
        raise transfer.TransferError("the source broke")

    hub.on_fetch = broken
    _update(client, old)
    _run(worker, 1)
    job = _job()
    assert (job.state.value, job.detail) == ("failed", "the source broke")
    assert _copies(client)[f"m@{REV[:8]}"] == {"flash": "verified"}
    assert {p.name: p.read_bytes() for p in _folder(root, "flash").iterdir()} == {
        BIG: OLD, SMALL: CONFIG}
    hub.on_fetch = None
    assert client.post(f"/api/jobs/{job.id}/retry").status_code == 200
    _run(worker, 2)
    assert _copies(client)["m"]["flash"] == "verified"
    assert f"m@{REV[:8]}" not in _copies(client)
    assert (_folder(root, "flash") / SMALL).read_bytes() == CONFIG2
    assert _job().bytes_kept == len(OLD)


def test_a_cancelled_download_leaves_the_older_revision(env):  # noqa: F811
    client, worker, hub, root = env
    old = _install(hub, ("flash",))
    _small_change(hub)
    hub.on_fetch = lambda: client.post(f"/api/jobs/{_job().id}/cancel")
    _update(client, old)
    _run(worker, 1)
    assert _job().state.value == "cancelled"
    assert _copies(client) == {f"m@{REV[:8]}": {"flash": "verified"}}
    assert {p.name: p.read_bytes() for p in _folder(root, "flash").iterdir()} == {
        BIG: OLD, SMALL: CONFIG}


@pytest.mark.parametrize("how", ["written", "same size and content time moved", "linked", "gone"])
def test_a_kept_file_that_changes_during_the_download_fails_the_job(
        env, tmp_path, how):  # noqa: F811
    client, worker, hub, root = env
    old = _install(hub, ("flash",))
    _small_change(hub)
    big = _folder(root, "flash") / BIG

    def change():
        hub.on_fetch = None
        if how == "written":
            big.write_bytes(b"x" * 10)
        elif how == "gone":
            big.unlink()
        elif how == "linked":
            (tmp_path / "elsewhere").write_bytes(OLD)
            big.unlink()
            _link(big, tmp_path / "elsewhere")
        else:
            st = big.stat()
            big.write_bytes(b"x" * len(OLD))
            os.utime(big, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    hub.on_fetch = change
    _update(client, old)
    _run(worker, 1)
    job = _job()
    assert job.state.value == "failed" and f"{BIG} changed on the tier" in job.detail
    assert _copies(client)["m"] == {"flash": "partial"}
    assert (_folder(root, "flash") / SMALL).read_bytes() == CONFIG   # nothing was placed
    assert client.post(f"/api/jobs/{job.id}/retry").status_code == 200
    _run(worker, 1)
    assert _copies(client) == {"m": {"flash": "verified", "archive": "verified"}}
    assert big.read_bytes() == OLD and not big.is_symlink()
    assert (_folder(root, "flash") / SMALL).read_bytes() == CONFIG2


# ------------------------------------------------------------------ room, by the service
def _budget(tier: str, size: int) -> None:
    """Room for `size` bytes on a tier: under its high-water mark, or the archive's budget."""
    with new_session() as session:
        row = _tier(session, tier)
        share = 1.0 if row.role == "archive" else row.high_water
        row.budget_gb = (size + 1) / share / 1e9
        session.commit()


def test_an_update_runs_where_the_model_does_not_fit_twice(env, moved):  # noqa: F811
    client, worker, hub, _ = env
    tiers = ("ssd", "fast", "flash", "archive")
    old = _install(hub, tiers)
    for t in tiers:
        _budget(t, len(OLD) + 100)
    _small_change(hub)
    _update(client, old)
    _run(worker, 5)
    assert _copies(client) == {"m": dict.fromkeys(tiers, "verified")}
    assert {m[-1] for m in moved} == {SMALL}


def test_changed_files_that_do_not_fit_still_wait(env, moved):  # noqa: F811
    client, worker, hub, _ = env
    old = _install(hub, ("flash",))
    _budget("flash", len(OLD) + 100)
    hub.commit(REV2)                     # the weights
    _update(client, old)
    _run(worker, 2)
    assert moved == []
    job = _job()
    assert job.state.value == "queued" and "under its budget and this needs" in job.detail


def test_two_updates_on_a_tier_do_not_keep_each_other_waiting(env):  # noqa: F811
    """Each queued download has a copy on its way there, counted without what it shares."""
    client, worker, hub, _ = env
    first = _install(hub, ("flash",))
    with new_session() as session:
        flash, other = _tier(session, "flash"), {}
        for rev, tail in ((REV, b"1"), (REV2, b"2")):
            other[rev] = Artifact(alias="n", repo="org/n", format="mlx", revision=rev,
                                  total_bytes=3001)
            other[rev].files += [ArtifactFile(path="w", size=3000, sha256="e" * 64),
                                 ArtifactFile(path="c", size=1, sha256=sha(tail))]
        session.add(other[REV2])
        session.flush()
        other[REV].superseded_by_id = other[REV2].id
        session.add(other[REV])
        session.add_all([
            Copy(artifact=other[REV], tier=flash, path=other[REV].library_folder,
                 state=CopyState.verified, verified_at=utcnow()),
            Copy(artifact=other[REV2], tier=flash, path=other[REV2].library_folder,
                 state=CopyState.transferring)])
        session.commit()
    _budget("flash", 2 * 3008 + 100)
    _small_change(hub)
    _update(client, first)
    with new_session() as session:
        job = session.get(TransferJob, _job().id)
        assert jobs.wait(session, job) is None
        assert jobs.free_bytes(session, job.tier, excluding=job.artifact_id) == \
            2 * 3008 + 100 - 3008 - 3001 - 1


def test_a_back_off_for_space_ends_by_what_the_agent_counted(env):  # noqa: F811
    client, worker, hub, _ = env
    old = _install(hub, ("flash",))
    _small_change(hub)
    _update(client, old)
    for kept, room, ends in ((3000, 9, True), (3000, 7, False), (0, 100, False)):
        with new_session() as session:
            job = session.get(TransferJob, _job().id)
            job.not_before, job.releases, job.bytes_kept = utcnow().replace(year=2099), 1, kept
            job.wait_reason = "flash has 0.0 MB free and this needs 0.1 MB"
            assert lacked_space(job.wait_reason)
            dispatch.space_seen(session, worker.agent.settings, None, lambda t, room=room: room)
            assert (job.not_before is None) is ends, (kept, room)


# ------------------------------------------------------------------ the agent's half
WEIGHTS = b"w" * 1000


def _link(link: Path, to: Path, folder: bool = False) -> None:
    try:
        link.symlink_to(to, target_is_directory=folder)
    except OSError:
        pytest.skip("this account cannot make links")


class Rig:
    """One job of an update on temp folders: `sub/w` is listed as unchanged, `c` changed."""

    def __init__(self, tmp_path: Path, op: str):
        self.roots = {"src": tmp_path / "src", "dst": tmp_path / "dst"}
        self.here = self.roots["dst"] / "m"
        self.files = {"sub/w": WEIGHTS, "c": b"new"}
        for path, data in self.files.items():
            for folder, content in ((self.roots["src"] / "m", data),
                                    (self.here, WEIGHTS if path == "sub/w" else b"old")):
                (folder / path).parent.mkdir(parents=True, exist_ok=True)
                (folder / path).write_bytes(content)
        self.moved: list[str] = []
        self.spec = JobSpec(
            job=1, claim="c", op=op, dest=Place("dst", "m"), staging=".staging/job1",
            files=[FileSpec(p, len(d), sha(d)) for p, d in self.files.items()],
            reuse={"sub/w": sha(WEIGHTS)},
            source=Place("src", "m") if op == "copy" else None,
            fetch=FetchFrom("org/m", REV) if op == "download" else None)

    def run(self, monkeypatch, free: int = 10**9, report=None) -> JobResult:
        write = transfer._write_hashed

        def copied(src, dst, progress):
            name = transfer.plain_path(src).relative_to(self.roots["src"] / "m")
            self.moved.append(name.as_posix())
            return write(src, dst, progress)

        def fetch(repo, revision, path, directory, progress):
            self.moved.append(path)
            (directory / path).parent.mkdir(parents=True, exist_ok=True)
            (directory / path).write_bytes(self.files[path])
            progress(len(self.files[path]))

        monkeypatch.setattr(transfer, "_write_hashed", copied)
        monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(10**9, 0, free))
        return executor.run(self.spec, self.roots, report or Report(), fetch)


@pytest.fixture(params=["copy", "download"])
def rig(request, tmp_path):
    return Rig(tmp_path, request.param)


def test_a_listed_file_that_agrees_stays_where_it_is(rig, monkeypatch):
    seen, steps = [], []
    report = Report()
    report.progress, report.status = seen.append, steps.append
    result = rig.run(monkeypatch, report=report)
    assert (result.status, result.bytes_kept, rig.moved) == ("done", 1000, ["c"])
    assert sum(seen) == 1003 == result.bytes_done
    assert steps[0] == "checking file 1 of 2, already in place: w"
    assert (rig.here / "c").read_bytes() == b"new"
    if rig.spec.op == "download":
        assert result.hashes == {"sub/w": sha(WEIGHTS), "c": sha(b"new")}


@pytest.mark.parametrize("what", ["content", "size", "missing", "a link", "a folder",
                                  "through a link out of the root", "another sha256 listed"])
def test_a_listed_file_that_is_not_as_locked_is_transferred(rig, monkeypatch, tmp_path, what):
    big = rig.here / "sub" / "w"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "w").write_bytes(WEIGHTS)
    if what == "content":
        big.write_bytes(b"x" * 1000)
    elif what == "size":
        big.write_bytes(b"x")
    elif what == "missing":
        big.unlink()
    elif what == "a link":
        big.unlink()
        _link(big, outside / "w")
    elif what == "a folder":
        big.unlink()
        big.mkdir()
    elif what == "through a link out of the root":
        shutil.rmtree(big.parent)
        _link(big.parent, outside, folder=True)
    else:
        rig.spec.reuse = {"sub/w": sha(b"other")}
    result = rig.run(monkeypatch)
    assert sorted(rig.moved) == ["c", "sub/w"]
    assert result.bytes_kept == 0
    if what != "a folder":   # as today, a folder in the way of a file fails the job
        assert result.status == "done"
        assert big.read_bytes() == WEIGHTS and not big.is_symlink()


def test_a_link_to_the_tiers_folder_itself_still_keeps_files(rig, monkeypatch, tmp_path):
    """The root may be reached through a link: real places are compared, on both sides."""
    _link(tmp_path / "alias", rig.roots["dst"], folder=True)
    rig.roots["dst"] = tmp_path / "alias"
    assert (rig.run(monkeypatch).status, rig.moved) == ("done", ["c"])


def test_the_space_check_counts_a_listed_file_that_is_transferred(rig, monkeypatch):
    assert rig.run(monkeypatch, free=100).status == "done"   # room for `c` alone
    rig.moved.clear()
    (rig.here / "sub" / "w").write_bytes(b"x" * 1000)
    result = rig.run(monkeypatch, free=100)
    assert (result.status, rig.moved) == ("released", [])
    assert lacked_space(result.reason) and result.bytes_kept == 0 and not result.touched


def test_without_room_for_the_changed_files_nothing_is_hashed(rig, monkeypatch):
    monkeypatch.setattr(executor, "keep_unchanged", lambda *a, **k: pytest.fail("read a file"))
    result = rig.run(monkeypatch, free=1)
    assert (result.status, result.bytes_kept) == ("released", 1000)


def test_a_cancel_does_not_wait_for_the_check_of_a_large_file(rig, monkeypatch):
    monkeypatch.setattr(transfer, "CHUNK", 10)
    calls = []

    class Cancels(Report):
        def progress(self, n):
            calls.append(n)
            if len(calls) == 3:
                raise transfer.Cancelled

    result = rig.run(monkeypatch, report=Cancels())
    assert (result.status, result.touched, rig.moved, calls) == ("cancelled", False, [], [0] * 3)


def test_a_job_that_stops_during_the_check_leaves_the_resumed_staging_known(
        tmp_path, monkeypatch):
    """The earlier attempt's staging takes this claim's name before anything can stop the job:
    the service only knows that name."""
    rig = Rig(tmp_path, "download")
    rig.spec.resume_from = ".staging/job0"
    (rig.roots["dst"] / ".staging" / "job0").mkdir(parents=True)
    assert rig.run(monkeypatch, free=1).status == "released"
    assert [p.name for p in (rig.roots["dst"] / ".staging").iterdir()] == ["job1"]


def test_an_unreadable_listed_file_is_transferred_and_a_lost_share_is_not_read_as_that(
        rig, monkeypatch):
    opened = Path.open
    error = PermissionError(13, "no")

    def refuse(self, *args, **kw):
        if transfer.plain_path(self) == rig.here / "sub" / "w" and args == ("rb",):
            raise error
        return opened(self, *args, **kw)

    monkeypatch.setattr(Path, "open", refuse)
    assert rig.run(monkeypatch).status == "done"
    assert sorted(rig.moved) == ["c", "sub/w"]
    rig.moved.clear()
    error = TimeoutError(110, "the share went away")
    result = rig.run(monkeypatch)
    assert rig.moved == [] and not result.touched
    assert result.status == "released" if rig.spec.op == "copy" else result.temporary


def test_the_new_fields_are_optional():
    spec = JobSpec(job=1, claim="c", op="copy", dest=Place("a", "b"), files=[],
                   reuse={"w": "a" * 64}).to_dict()
    assert JobSpec.from_dict(spec).reuse == {"w": "a" * 64}
    del spec["reuse"]
    assert JobSpec.from_dict(spec).reuse == {}
    assert JobResult.from_dict({"status": "done"}).bytes_kept == 0
    assert JobResult.from_dict({"status": "done", "bytes_kept": -5}).bytes_kept == 0


# ------------------------------------------------------------------ what the locks say
def test_unchanged_files_need_the_same_path_and_size():
    def art(rev, *files):
        a = Artifact(alias="m", repo="org/m", format="mlx", revision=rev)
        a.files = [ArtifactFile(path=p, size=s, sha256=h, blob_id=b) for p, s, h, b in files]
        return a

    h = hashlib.sha256(b"").hexdigest()
    old = art(REV, ("a", 1, h, None), ("B", 1, h, None), ("c", 1, h, "x"), ("d", 1, None, "y"),
              ("e", 1, h, None))
    new = art(REV2, ("a", 1, h.upper(), None), ("b", 1, h, None), ("c", 2, h, "x"),
              ("d", 1, None, "y"), ("e", 1, None, None))
    row = Copy(artifact=old, path=old.library_folder, state=CopyState.verified)
    assert reuse.unchanged_files(new, [row]) == {"a": h}
    assert reuse.unchanged_bytes(new, [row]) == 1
    row.path = "hf/org/other"
    assert reuse.unchanged_files(new, [row]) == {}


# ------------------------------------------------------------------ the planner
HOT, READY, COLD = "mac-ssd", "nas-flash", "nas-archive"
GB = 10**9


def _tiers(hot=None, ready=None, cold=None, free=None):
    return [TierSpec(HOT, 1, hot and hot * GB, 1.0, 0.5, "serving"),
            TierSpec(READY, 2, ready and ready * GB, 1.0, 0.8),
            TierSpec("nas-2", 3),
            TierSpec(COLD, 4, cold and cold * GB, 1.0, 0.8, "archive", free_bytes=free)]


def _pair(on: str, kept: int = 99, **kw) -> list[ArtifactView]:
    """A 100 GB update verified on `nas-2`, with the older revision verified on `on`."""
    new = ArtifactView("m", 100 * GB, copies=kw.pop("copies", {"nas-2": "verified"}),
                       update_approved=True, older_on=[on], kept={on: kept * GB} if kept else {},
                       **kw)
    old = ArtifactView("m@old", 100 * GB, copies={on: "verified"}, superseded=True,
                       replaced_by="m")
    return [new, old]


def _plan(tiers, arts, *rules):
    p = evaluate(tiers, arts, Trigger("automation", rules=frozenset(rules)))
    return [(a.op, a.alias, a.tier) for a in p.actions], p


@pytest.mark.parametrize("on,room", [(HOT, {"hot": 101}), (READY, {"ready": 101}),
                                     (COLD, {"cold": 101}), (COLD, {"free": GB})])
def test_the_planner_asks_for_room_for_the_changed_files_only(on, room):
    actions, p = _plan(_tiers(**room), _pair(on))
    assert actions == [("copy", "m", on)]
    assert p.actions[0].bytes == 100 * GB          # the job's size is the model's
    assert p.usage_after[on] == 101 * GB
    for less in (_pair(on, kept=98), _pair(on, kept=0)):
        actions, p = _plan(_tiers(**room), less)
        assert actions == [] and [b.tier for b in p.blocked] == [on]


def test_an_update_on_its_way_pushes_nothing_off_the_serving_tier():
    """Counted twice, the kept files would take the tier past its high-water mark."""
    other = ArtifactView("other", 10 * GB, copies={HOT: "verified", READY: "verified"})
    for copies in ({"nas-2": "verified"}, {"nas-2": "verified", HOT: "transferring"}):
        actions, p = _plan(_tiers(hot=111), [*_pair(HOT, copies=copies), other], "pressure")
        assert [a for a in actions if a[0] == "remove"] == []
        assert p.usage_after[HOT] == 111 * GB


def test_a_promotion_keeps_the_older_revision_it_takes_files_from():
    other = ArtifactView("other", 10 * GB, copies={HOT: "verified", READY: "verified"},
                         last_used=dt.datetime.now(dt.UTC))   # the older revision goes first
    new, old = _pair(HOT, policy="pinned")
    old.copies["nas-2"] = "verified"     # so it could be taken off
    new.update_approved = False
    p = evaluate(_tiers(hot=110), [new, old, other], Trigger("schedule"))
    assert [(a.op, a.alias) for a in p.actions if a.tier == HOT] == [
        ("remove", "other"), ("copy", "m")]
    # No room beside it whatever goes: then in its place, with every file, as without `kept`.
    new.kept = {HOT: 50 * GB}
    p = evaluate(_tiers(hot=110), [new, old, other], Trigger("schedule"))
    assert [(a.op, a.alias) for a in p.actions if a.tier == HOT] == [
        ("remove", "m@old"), ("copy", "m")]
