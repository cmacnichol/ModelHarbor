"""A job or scan of the local agent whose state cannot be saved, and one the service stopped
in (issue 312): it ends without a restart and with its true outcome, and no copy whose files a
removal deleted stays `verified`. Real temporary folders. Saves fail as they do while another
connection holds SQLite's write lock."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
import test_import
import test_projectors
from databases import on_postgresql
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_automation import _add, _assign, _copies, _move
from test_automation import env as env  # noqa: PLC0414  (a fixture)
from test_downloads import FOLDER, REV2, _make, _start, _tiers

from modelharbor import db
from modelharbor.agent import executor, local, transfer
from modelharbor.agent.local import Worker
from modelharbor.agent.transfer import TransferError
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    Scan,
    StagingCleanup,
    Tier,
    TransferJob,
)
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers import jobs as jobq

FILES = {"config.json": b"{}" * 10, "model.safetensors": b"w" * 2048}


class Stopped(BaseException):
    """The service stopped here: nothing after this ran, and nothing was saved."""


class Saves:
    """Commits of this thread, the one the worker runs on, that fail. Requests commit on
    another one."""

    def __init__(self, monkeypatch) -> None:
        self.fail = 0          # how many of the next commits fail
        self.failed = 0
        mine, real = threading.get_ident(), Session.commit

        def commit(session: Session) -> None:
            if self.fail and threading.get_ident() == mine:
                self.fail, self.failed = self.fail - 1, self.failed + 1
                raise OperationalError("COMMIT", {}, sqlite3.OperationalError(
                    "database is locked"))
            real(session)
        monkeypatch.setattr(Session, "commit", commit)

    def fail_in(self, monkeypatch, owner, name: str, times: int = 1) -> None:
        """The next `times` saves fail from the first call of `owner.name` on."""
        real, armed = getattr(owner, name), [True]

        def call(*args, **kwargs):
            if armed:
                armed.clear()
                self.fail = times
            return real(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)


@pytest.fixture
def saves(monkeypatch) -> Saves:
    return Saves(monkeypatch)


@pytest.fixture
def ran(monkeypatch) -> list[str]:
    """The op of each job whose file work was run."""
    ops: list[str] = []
    real = executor.run

    def run(spec, *args, **kwargs):
        ops.append(spec.op)
        return real(spec, *args, **kwargs)
    monkeypatch.setattr(executor, "run", run)
    return ops


def _job(client, op: str | None = None) -> dict:
    return next(j for j in client.get("/api/jobs").json()["jobs"] if op in (None, j["op"]))


def _state(client, op: str | None = None) -> tuple[str, int]:
    job = _job(client, op)
    return job["state"], job["attempts"]


def _again() -> None:
    """End the back-off of every released job."""
    with new_session() as session:
        for job in session.scalars(select(TransferJob)):
            job.not_before = None
        session.commit()


def _two_files(root: Path, alias: str = "m", on: tuple[str, ...] = ("ssd", "flash"),
               files: dict[str, bytes] | None = None, revision: str = "a" * 40) -> int:
    """An artifact with two files and a verified copy on each tier in `on`."""
    import hashlib

    files = files or FILES
    with new_session() as session:
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision=revision,
                       total_bytes=sum(map(len, files.values())))
        for path, data in files.items():
            art.files.append(ArtifactFile(path=path, size=len(data),
                                          sha256=hashlib.sha256(data).hexdigest()))
        for name in on:
            for path, data in files.items():
                target = root / name / "hf" / "org" / alias / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            session.add(Copy(artifact=art, tier=tier, path=f"hf/org/{alias}",
                             state=CopyState.verified))
        session.commit()
        return art.id


# ------------------------------------------------------------------ one job of each kind
class Case:
    """A queued job, and what is true once it is done."""

    def __init__(self, client, worker, op: str, done: Callable[[], bool]):
        self.client, self.worker, self.op, self.done = client, worker, op, done


def _copy_case(tmp_path: Path, env) -> Case:
    client, worker, root = env
    art = _two_files(root, on=("flash",))
    _assign(client, art, "ssd")
    return Case(client, worker, "copy", lambda: (
        _copies(client, "m") == {"ssd": "verified", "flash": "verified"}
        and (root / "ssd/hf/org/m/model.safetensors").is_file()))


def _remove_case(tmp_path: Path, env) -> Case:
    client, worker, root = env
    _two_files(root)
    _move(client, "m", "flash")
    return Case(client, worker, "remove", lambda: (
        _copies(client, "m") == {"flash": "verified"}
        and not (root / "ssd/hf/org/m").exists()))


def _download_case(tmp_path: Path, env) -> Case:
    client, worker, hub, root = _make(tmp_path / "d", _tiers(tmp_path / "d"))
    assert _start(client).status_code == 201
    return Case(client, worker, "download", lambda: (
        _copies(client, "m-gguf-q4")["flash"] == "verified"
        and root.joinpath("flash", *FOLDER, "m-Q4.gguf").is_file()
        and len(hub.fetched) == len(set(hub.fetched))))   # nothing was fetched twice


def _import_case(tmp_path: Path, env) -> Case:
    client, worker, hub, root = test_import._make(tmp_path / "i")
    test_import._put(root, "flash", "mine/m-GGUF", test_import.Q4)
    hub.results = [test_import.REPO]
    f = test_import._one(client, worker)
    assert test_import._import(client, f["id"]).status_code == 201
    return Case(client, worker, "import", lambda: (
        _copies(client, "m-gguf-q4")["flash"] == "verified"
        and root.joinpath("flash", *FOLDER, "m-Q4.gguf").is_file()
        and test_import._state(client, f["id"]) == "imported"))


def _trim_case(tmp_path: Path, projectors) -> Case:
    client, worker, _, root = projectors
    p16, p8 = test_projectors.P16, test_projectors.P8
    files = {test_projectors.Q4: test_projectors.DATA[test_projectors.Q4],
             p16: test_projectors.DATA[p16]}
    art = _two_files(root, "eye", on=("flash",), files=files)
    extra = root / "flash/hf/org/eye" / p8
    extra.write_bytes(test_projectors.DATA[p8])
    with new_session() as session:   # as a choice of one projector leaves it
        flash = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        row = session.scalars(select(Copy).where(Copy.artifact_id == art)).one()
        row.extra_files = [{"path": p8, "size": 120}]
        session.add(TransferJob(op=jobq.TRIM, artifact_id=art, tier=flash, rule="projector",
                                reason="the lock lists one projector", bytes_total=120))
        session.commit()

    def done() -> bool:
        with new_session() as session:
            row = session.scalars(select(Copy).where(Copy.artifact_id == art,
                                                     Copy.tier_id == flash.id)).one()
            return row.state == CopyState.verified and not row.extra_files and not extra.exists()
    return Case(client, worker, "trim", done)


CASES = {"copy": _copy_case, "remove": _remove_case, "download": _download_case,
         "import": _import_case}


@pytest.fixture(params=[*CASES, "trim"])
def case(request, tmp_path, env) -> Case:
    if request.param == "trim":
        (tmp_path / "t").mkdir()
        return _trim_case(tmp_path, test_projectors.env.__wrapped__(tmp_path / "t"))
    return CASES[request.param](tmp_path, env)


# ------------------------------------------------------------------ progress
@pytest.mark.parametrize("where", ["start", "middle"])
def test_a_progress_save_that_fails_does_not_end_the_job(env, saves, ran, monkeypatch, where):
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")
    owner = (local.LocalReport, "status") if where == "start" else (transfer, "_copy_one")
    saves.fail_in(monkeypatch, *owner)
    worker.tick()
    assert saves.failed == 1 and ran == ["copy"]
    assert _state(client) == ("done", 1)
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}


def test_what_a_failed_progress_save_held_is_in_the_next_one(env, saves, monkeypatch):
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")
    real, seen = transfer._copy_one, []
    reports: list[local.LocalReport] = []
    made = local.LocalReport.__init__

    def init(self, *args, **kwargs):
        made(self, *args, **kwargs)
        reports.append(self)

    def copy_one(*args):
        real(*args)
        seen.append(_job(client)["detail"])
        if len(seen) == 1:
            saves.fail = 1   # the line of the next file is not saved
        else:
            reports[0].checkpoint()
            seen.append(_job(client)["detail"])
    monkeypatch.setattr(local.LocalReport, "__init__", init)
    monkeypatch.setattr(transfer, "_copy_one", copy_one)
    worker.tick()
    assert saves.failed == 1
    assert [s.split(":")[0] for s in seen] == ["copying and verifying file 1 of 2"] * 2 + [
        "copying and verifying file 2 of 2"]
    assert _state(client) == ("done", 1)


def test_a_cancel_is_seen_while_saves_fail(env, saves, monkeypatch):
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")
    real = transfer._copy_one

    def copy_one(*args):
        saves.fail = 100
        client.post(f"/api/jobs/{_job(client)['id']}/cancel")
        real(*args)
    monkeypatch.setattr(transfer, "_copy_one", copy_one)
    worker.tick()
    # It stopped at the first look after the cancel. How it ended could not be saved yet.
    assert _state(client) == ("cancelling", 1)
    assert not (root / "ssd/.modelharbor-staging").exists()
    monkeypatch.setattr(transfer, "_copy_one", real)
    saves.fail = 0
    assert _settle(worker) is True
    assert _state(client) == ("cancelled", 1)
    assert _copies(client, "m") == {"flash": "verified"}


# ------------------------------------------------------------------ the final save
@pytest.mark.parametrize("times", [1, 3])
def test_a_result_that_is_not_saved_is_saved_at_a_later_pass(case, saves, ran, monkeypatch,
                                                             times):
    saves.fail_in(monkeypatch, dispatch, "apply", times)
    ran.clear()
    with new_session() as session:
        _run_next(case, session)
    assert _state(case.client, case.op) == ("running", 1)
    for _ in range(times - 1):
        assert _settle(case.worker) is False
        assert _state(case.client, case.op) == ("running", 1)
    assert saves.failed == times and saves.fail == 0
    assert _settle(case.worker) is True
    assert _state(case.client, case.op) == ("done", 1) and case.done()
    assert ran == ["remove" if case.op == "trim" else case.op]   # its files were worked once


def _settle(worker: Worker) -> bool:
    """What a pass does first."""
    with new_session() as session:
        return worker.agent.settle(session)


def _run_next(case: Case, session: Session) -> None:
    jobq.reconcile(session)
    claimed = case.worker.agent.next_job(session)
    assert claimed is not None
    case.worker.agent.run_claimed(session, *claimed)


def test_a_whole_pass_saves_the_kept_result_before_new_work(case, saves, ran, monkeypatch):
    saves.fail_in(monkeypatch, dispatch, "apply")
    ran.clear()
    case.worker.tick()
    assert saves.failed == 1 and _state(case.client, case.op) == ("running", 1)
    first = list(ran)
    case.worker.tick()
    assert _state(case.client, case.op) == ("done", 1) and case.done()
    assert first == ran[:1] and case.op not in ran[1:]


def test_no_new_work_starts_while_a_result_is_not_saved(env, saves, ran, monkeypatch):
    client, worker, root = env
    for alias in ("m", "n"):
        _assign(client, _two_files(root, alias, on=("flash",)), "ssd")
    saves.fail_in(monkeypatch, dispatch, "apply")
    worker.tick()
    assert ran == ["copy"]
    assert sorted(j["state"] for j in client.get("/api/jobs").json()["jobs"]) == [
        "queued", "running"]
    worker.tick()
    assert ran == ["copy", "copy"]
    assert {j["state"] for j in client.get("/api/jobs").json()["jobs"]} == {"done"}


def test_a_failed_outcome_is_kept_too(env, saves, monkeypatch):
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")

    def broken(*_args):
        raise TransferError("sha256 mismatch for model.safetensors")
    monkeypatch.setattr(transfer, "_copy_one", broken)
    saves.fail_in(monkeypatch, dispatch, "apply")
    worker.tick()
    assert _state(client) == ("running", 1)
    worker.tick()
    assert _state(client) == ("failed", 1)
    assert "sha256 mismatch" in _job(client)["detail"]
    assert _copies(client, "m") == {"flash": "verified"}


@pytest.mark.skipif(on_postgresql(), reason="SQLite has one write lock")
def test_a_result_waits_for_a_real_write_lock(env, monkeypatch):
    client, worker, root = env
    _two_files(root)
    _move(client, "m", "flash")
    assert db._engine is not None
    event.listen(db._engine, "connect",
                 lambda conn, _: conn.execute("PRAGMA busy_timeout = 50"))
    db._engine.dispose()
    other = sqlite3.connect(db._engine.url.database, isolation_level=None,
                            check_same_thread=False)
    real = dispatch.apply

    def apply(*args, **kwargs):
        if not other.in_transaction:
            other.execute("BEGIN IMMEDIATE")
        real(*args, **kwargs)
    monkeypatch.setattr(dispatch, "apply", apply)
    try:
        worker.tick()
        assert not (root / "ssd/hf/org/m").exists()
        assert _state(client) == ("running", 1)
    finally:
        other.execute("ROLLBACK")
        other.close()
    monkeypatch.setattr(dispatch, "apply", real)
    worker.tick()
    assert _state(client) == ("done", 1) and _copies(client, "m") == {"flash": "verified"}


# ------------------------------------------------------------------ before the first change
def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and ".modelharbor" not in p.as_posix() and p.suffix != ".db"}


def test_nothing_changes_when_the_record_of_it_is_not_saved(case, tmp_path, saves, monkeypatch):
    before = _tree(tmp_path)
    saves.fail_in(monkeypatch, dispatch, "begin_changes")
    with new_session() as session:
        _run_next(case, session)
    assert saves.failed == 1
    assert _tree(tmp_path) == before
    job = _job(case.client, case.op)
    assert job["state"] == "queued" and "could not be saved" in job["detail"]
    _again()
    case.worker.tick()
    assert _state(case.client, case.op) == ("done", 2) and case.done()


def test_nothing_changes_when_the_go_ahead_is_not_saved(env, saves, monkeypatch):
    """A removal from the serving tier, where the record is part of the go-ahead."""
    client, worker, root = env
    _two_files(root)
    _move(client, "m", "flash")
    saves.fail_in(monkeypatch, dispatch, "go_ahead")
    with new_session() as session:
        jobq.reconcile(session)
        worker.agent.run_claimed(session, *worker.agent.next_job(session))
    assert saves.failed == 1 and _state(client) == ("queued", 1)
    assert len(list((root / "ssd/hf/org/m").iterdir())) == 2
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}


def test_a_job_that_cannot_save_before_it_starts_runs_again(env, saves, ran, monkeypatch):
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")
    saves.fail_in(monkeypatch, local.LocalAgent, "prepare_markers")
    worker.tick()
    assert saves.failed == 1 and ran == []
    assert _state(client) == ("queued", 1)
    _again()
    worker.tick()
    assert _state(client) == ("done", 2)


def test_a_claim_whose_second_save_failed_is_ended_at_the_next_pass(env, saves, monkeypatch):
    client, worker, root = env
    _two_files(root)
    _move(client, "m", "flash")
    saves.fail_in(monkeypatch, dispatch, "describe")
    with new_session() as session:
        jobq.reconcile(session)
        with pytest.raises(OperationalError):
            worker.agent.next_job(session)
    assert _state(client) == ("running", 1)
    assert _settle(worker) is True
    job = _job(client)
    assert job["state"] == "failed" and "interrupted" in job["detail"]
    assert "service stopped" not in job["detail"]
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    worker.tick()
    assert _copies(client, "m") == {"flash": "verified"}


# ------------------------------------------------------------------ after a restart
def _restart(worker: Worker) -> None:
    """What the service does with what the last process left, before it starts any work."""
    with new_session() as session:
        jobq.fail_interrupted(session, worker.settings.downloads.staging_dir)


@pytest.mark.parametrize("tier", ["ssd", "flash"])
@pytest.mark.parametrize("deleted", [0, 1, 2])
def test_a_removal_the_service_stopped_in(env, monkeypatch, tier, deleted):
    """On the serving tier and on another one: stopped before the first file, after one of
    two and after both."""
    client, worker, root = env
    art = _two_files(root, on=(tier, "archive"))
    _assign(client, art, "archive")
    gone: list[str] = []
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        real(self, *args, **kwargs)
        if self.name in FILES:
            gone.append(self.name)
            if len(gone) == deleted:
                raise Stopped

    def stop(*_args):
        raise Stopped
    with monkeypatch.context() as patch:
        if deleted:
            patch.setattr(Path, "unlink", unlink)
        else:
            patch.setattr(dispatch, "begin_changes", stop)
        with pytest.raises(Stopped):
            worker.tick()
    assert len(gone) == deleted and _copies(client, "m")[tier] == "verified"
    _restart(worker)
    job = _job(client, "remove")
    assert job["state"] == "failed" and "the service stopped" in job["detail"]
    assert _copies(client, "m")[tier] == ("partial" if deleted else "verified")
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    worker.tick()
    assert _copies(client, "m") == {"archive": "verified"}
    assert not (root / tier / "hf/org/m").exists()


def test_a_removal_whose_result_was_never_saved_leaves_no_verified_copy(env, saves,
                                                                        monkeypatch):
    client, worker, root = env
    _two_files(root)
    _move(client, "m", "flash")
    saves.fail_in(monkeypatch, dispatch, "apply")
    worker.tick()
    assert saves.failed == 1 and not (root / "ssd/hf/org/m").exists()
    _restart(worker)   # the process that kept the result is gone
    assert _copies(client, "m") == {"ssd": "partial", "flash": "verified"}


def _older(tmp_path: Path):
    """A model on flash, and a download of a newer commit that replaces it queued."""
    client, worker, hub, root = _make(tmp_path / "d", _tiers(tmp_path / "d"))
    assert _start(client).status_code == 201
    worker.tick()
    hub.content = hub.content | {"m-Q4.gguf": b"n" * 4096}
    assert _start(client, revision=REV2).status_code == 201
    return client, worker, hub, root


def _old_copy() -> str:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(
            Artifact.superseded_by_id.is_not(None))).one()
        return next(c.state.value for c in art.copies if c.tier.name == "flash")


def test_a_download_the_service_stopped_while_staging_leaves_the_older_copy(tmp_path):
    client, worker, hub, root = _older(tmp_path)

    def stop(_path):
        raise Stopped
    hub.on_fetch = stop
    with pytest.raises(Stopped):
        worker.tick()
    _restart(worker)
    assert _state(client, "download")[0] == "failed" and _old_copy() == "verified"
    hub.on_fetch = None
    job = _job(client, "download")["id"]
    assert client.post(f"/api/jobs/{job}/retry").status_code == 200
    worker.tick()
    assert _state(client, "download") == ("done", 2)


def test_a_download_the_service_stopped_while_placing_spoils_the_older_copy(tmp_path,
                                                                            monkeypatch):
    client, worker, _, root = _older(tmp_path)

    def place(staging, dst_dir, rels):
        transfer.os.replace(staging / rels[0], dst_dir / rels[0])
        raise Stopped
    monkeypatch.setattr(transfer, "place", place)
    with pytest.raises(Stopped):
        worker.tick()
    _restart(worker)
    assert _old_copy() == "partial"
    assert _copies(client, "m-gguf-q4")["flash"] == "partial"


def test_a_copy_the_service_stopped_while_staging_leaves_no_record(env, monkeypatch):
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")

    def stop(*_args):
        raise Stopped
    monkeypatch.setattr(transfer, "_copy_one", stop)
    with pytest.raises(Stopped):
        worker.tick()
    _restart(worker)
    assert _copies(client, "m") == {"flash": "verified"}
    with new_session() as session:
        assert session.scalars(select(StagingCleanup)).one().tier.name == "ssd"


@pytest.mark.parametrize("moved", [False, True])
def test_an_import_the_service_stopped_in(tmp_path, monkeypatch, moved):
    client, worker, hub, root = test_import._make(tmp_path)
    test_import._put(root, "flash", "mine/m-GGUF", test_import.Q4)
    hub.results = [test_import.REPO]
    f = test_import._one(client, worker)
    assert test_import._import(client, f["id"]).status_code == 201
    if moved:
        real = transfer.os.replace

        def replace(src, dst):
            real(src, dst)
            raise Stopped
        monkeypatch.setattr(transfer.os, "replace", replace)
    else:
        def stop(*_args):
            raise Stopped
        monkeypatch.setattr(dispatch, "begin_changes", stop)
    with pytest.raises(Stopped):
        worker.tick()
    monkeypatch.undo()
    _restart(worker)
    assert test_import._state(client, f["id"]) == "new"
    labels = {a["label"]: {c["tier"]: c["state"] for c in a["copies"]}
              for a in client.get("/api/catalog/artifacts").json()}
    assert labels == ({"m-gguf-q4": {"flash": "partial"}} if moved else {})


# ------------------------------------------------------------------ scans
def _scan(client, root: Path, tier: str) -> int:
    (root / tier).mkdir(exist_ok=True)
    tier_id = next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == tier)
    r = client.post("/api/scans", json={"tier_id": tier_id})
    assert r.status_code == 201, r.text
    return tier_id


def _scan_row() -> tuple[str, str | None]:
    with new_session() as session:
        scan = session.scalars(select(Scan).order_by(Scan.id.desc())).first()
        assert scan is not None
        return scan.state, scan.detail


def test_a_scan_whose_result_is_not_saved_ends_without_a_restart(env, saves, monkeypatch):
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")
    _scan(client, root, "flash")
    from modelharbor.catalog import found

    saves.fail_in(monkeypatch, found, "record")
    worker.tick()
    assert saves.failed == 1 and _scan_row()[0] == "running"
    assert _state(client)[0] == "queued"   # the scan still holds its tier
    worker.tick()
    state, detail = _scan_row()
    assert state == "failed" and "nothing was recorded: scan again" in detail
    assert "service stopped" not in detail
    assert _state(client) == ("done", 1)
    _scan(client, root, "flash")
    worker.tick()
    assert _scan_row()[0] == "done"


def test_a_scan_left_running_is_ended_at_the_start(env, monkeypatch):
    client, worker, root = env
    _scan(client, root, "flash")

    def stop(*_args):
        raise Stopped
    monkeypatch.setattr(local, "scan_tier", stop)
    with pytest.raises(Stopped):
        worker.tick()
    assert _scan_row()[0] == "running"
    _restart(worker)
    state, detail = _scan_row()
    assert state == "failed" and "the service stopped" in detail and "scan again" in detail


def test_a_scan_of_a_host_agent_is_left_to_its_lease(env):
    from modelharbor.catalog.models import Agent

    client, worker, root = env
    tier = _scan(client, root, "flash")
    with new_session() as session:
        agent = Agent(name="ai-01", token_sha256="0" * 64)
        session.add(agent)
        session.flush()
        scan = session.scalars(select(Scan).where(Scan.tier_id == tier)).one()
        scan.state, scan.agent_id, scan.claim_id = "running", agent.id, "c1"
        scan.lease_until = jobq.utcnow() + jobq.dt.timedelta(minutes=5)
        session.commit()
    _restart(worker)
    worker.tick()
    assert _scan_row()[0] == "running"


# ------------------------------------------------------------------ never a running one
class Held:
    """`owner.name` waits here on the worker's thread, until `go`."""

    def __init__(self, monkeypatch, owner, name: str, after: bool = False):
        self.here, self.go = threading.Event(), threading.Event()
        real = getattr(owner, name)

        def call(*args, **kwargs):
            out = real(*args, **kwargs) if after else None
            if not self.go.is_set():
                self.here.set()
                assert self.go.wait(20)
            return out if after else real(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)


@pytest.mark.parametrize("kind", ["copy", "remove", "scan"])
def test_work_that_runs_is_never_ended_from_another_thread(env, monkeypatch, kind):
    client, worker, root = env
    if kind == "scan":
        _scan(client, root, "flash")
        held = Held(monkeypatch, local, "scan_tier")
    elif kind == "copy":
        _assign(client, _two_files(root, on=("flash",)), "ssd")
        held = Held(monkeypatch, transfer, "_copy_one")
    else:
        _two_files(root)
        _move(client, "m", "flash")
        held = Held(monkeypatch, executor, "remove_files")
    work = threading.Thread(target=worker.tick)
    work.start()
    try:
        assert held.here.wait(10)
        for _ in range(3):
            with new_session() as session:
                worker.agent.settle(session)
            now = _scan_row()[0] if kind == "scan" else _state(client)[0]
            assert now == "running"
    finally:
        held.go.set()
        work.join(20)
    assert (_scan_row()[0] if kind == "scan" else _state(client)[0]) == "done"


def test_a_claim_just_taken_is_not_ended_from_another_thread(env, monkeypatch):
    """The moment between the save of the claim and the agent knowing which one it has."""
    client, worker, root = env
    _assign(client, _two_files(root, on=("flash",)), "ssd")
    held = Held(monkeypatch, dispatch, "claim", after=True)
    work = threading.Thread(target=worker.tick)
    work.start()
    ended = threading.Event()

    def settle() -> None:
        with new_session() as session:
            worker.agent.settle(session)
        ended.set()
    try:
        assert held.here.wait(10)
        assert _state(client) == ("running", 1)
        other = threading.Thread(target=settle)
        other.start()
        ended.wait(0.3)
        assert _state(client) == ("running", 1)
    finally:
        held.go.set()
        work.join(20)
    other.join(20)
    assert ended.is_set() and _state(client) == ("done", 1)


def test_a_result_of_a_claim_that_ended_is_dropped(env, saves, monkeypatch):
    client, worker, root = env
    _add("n")
    _assign(client, _two_files(root, on=("flash",)), "ssd")
    saves.fail_in(monkeypatch, dispatch, "apply")
    worker.tick()
    with new_session() as session:   # ended by hand meanwhile
        session.scalars(select(TransferJob)).one().state = JobState.failed
        session.commit()
    worker.tick()
    assert _state(client) == ("failed", 1)
    assert _settle(worker) is True   # nothing is kept for ever
