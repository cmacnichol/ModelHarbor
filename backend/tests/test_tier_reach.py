"""A tier whose share goes away while an agent runs (issue 117), and the free space in an
agent's tier report (issue 125). Over the test client, with the real agent loop, as in
test_host_agent.py."""

from __future__ import annotations

import datetime as dt
import errno
import os
import shutil
import threading
import time
from concurrent import futures
from pathlib import Path

import pytest
from sqlalchemy import select
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _artifact,
    _assign,
    _auth,
    _copies,
    _host,
    _jobs,
    _markers,
    _reported,
    _scan,
    _scan_now,
    _tier_id,
    _tiers,
    _wait,
    world,
)

from modelharbor.agent import executor, mounts, runner, transfer
from modelharbor.agent.spec import MARKER_FILE, JobSpec, Place
from modelharbor.catalog.models import TransferJob, utcnow
from modelharbor.db import new_session

# How long one step may take on a busy machine. A test that passes never waits for it.
SLOW_S = 30.0


@pytest.fixture(autouse=True)
def steady_space(monkeypatch):
    """Free space stays what it was at the first look. The agent also sends a report when
    1 GB comes or goes (test_space_recheck.py), and the tests of other workers share the
    disk: they moved it by 0.8 GB during one of these tests."""
    real, first = shutil.disk_usage, []

    def disk_usage(path):
        first.append(real(path))   # still raises for a folder that is not there
        return first[0]
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)


def _until(done, what: str) -> None:
    deadline = time.monotonic() + SLOW_S
    while not done():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def _counted(agent) -> list[dict]:
    """The tier reports the agent sends with POST /api/agent/access, as they go."""
    sent: list[dict] = []
    real = agent.client.access

    def access(tiers):
        sent.append(tiers)
        return real(tiers)
    agent.client.access = access
    return sent


def _no_back_off() -> None:
    with new_session() as session:
        for job in session.scalars(select(TransferJob)):
            job.not_before = utcnow() - dt.timedelta(seconds=1)
        session.commit()


# ------------------------------------------------------------------ issue 117, host agent
def test_a_job_released_because_the_folder_went_reports_the_tier_once(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    sent = _counted(agent)
    _assign(client, _artifact(roots), "ssd")

    gone = roots["ssd"].with_name("unmounted")
    roots["ssd"].rename(gone)  # the share went away while the agent runs
    assert agent.once() is True
    assert _jobs(client) == [("copy", "ssd", "queued", None)]
    assert len(sent) == 1 and sent[0]["ssd"]["present"] is False
    t = _reported(client)
    assert t["ssd"]["reached"] is False and "is not there under the root" in t["ssd"]["why"]
    assert t["flash"]["reached"] is True
    tiers = _tiers(client)
    assert tiers["ssd"]["agent_warning"].startswith("ai-01 does not reach ssd: the folder")
    # The job waits with the reason, and is not handed to the agent meanwhile.
    assert "ai-01 does not reach ssd (the folder 'models' is not there" in _wait(client)
    _no_back_off()
    assert agent.once() is False

    # Nothing changed: no more reports, however often the agent looks.
    agent.recheck(["ssd", "flash"])
    assert agent.access_pass() is False and agent.access_pass() is False
    assert len(sent) == 1

    gone.rename(roots["ssd"])  # back: the next look reports it, and the job runs
    assert agent.access_pass() is True and len(sent) == 2
    assert _reported(client)["ssd"]["reached"] is True
    assert _tiers(client)["ssd"]["agent_warning"] is None
    assert _wait(client) is None
    assert agent.access_pass() is False and len(sent) == 2
    assert agent.once() is True
    assert _jobs(client) == [("copy", "ssd", "done", "ai-01")]
    assert _copies(client) == {"flash": "verified", "ssd": "verified"}


def test_timed_out_staging_write_releases_copy_for_automatic_retry(world, monkeypatch):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    _assign(client, _artifact(roots), "ssd")
    original = Path.mkdir

    def unavailable(path, *args, **kwargs):
        if ".modelharbor-staging" in path.parts:
            raise TimeoutError(errno.ETIMEDOUT, "Operation timed out", str(path))
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", unavailable)
        assert agent.once()
    assert _jobs(client) == [("copy", "ssd", "queued", None)]
    assert "timed out" in client.get("/api/jobs").json()["jobs"][0]["detail"]
    assert _copies(client) == {"flash": "verified"}
    _no_back_off()
    assert agent.once()
    assert _copies(client) == {"flash": "verified", "ssd": "verified"}


class _Broken:
    """An open file whose reads and writes fail as the system reports it: with no name."""

    def __init__(self, file, code: int):
        self.file, self.code = file, code

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.file.close()

    def _fail(self, *_):
        raise OSError(self.code, os.strerror(self.code))

    read = write = _fail


def _break(patch, side: str, code: int) -> None:
    """Fail the copy's reads of its source ("flash") or its writes to staging ("ssd")."""
    if side == "flash":
        opened = Path.open

        def broken(self, mode="r", *args, **kwargs):
            file = opened(self, mode, *args, **kwargs)
            return _Broken(file, code) if mode == "rb" and "hf" in self.parts else file

        patch.setattr(Path, "open", broken)
    else:
        fdopen = os.fdopen
        patch.setattr(os, "fdopen", lambda fd, *a, **kw: _Broken(fdopen(fd, *a, **kw), code))


def _copy_that_breaks(world, monkeypatch, side: str, code: int, shares: set[str]):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    _assign(client, _artifact(roots), "ssd")
    with monkeypatch.context() as patch:
        patch.setattr(executor.mounts, "on_share", lambda root: any(
            Path(root).samefile(roots[name]) for name in shares))
        _break(patch, side, code)
        assert agent.once()
    return client, agent


@pytest.mark.parametrize("side", ["flash", "ssd"])
@pytest.mark.parametrize("code", ["EIO", "ESTALE", "EHOSTDOWN", "EHOSTUNREACH", "ENETUNREACH"])
def test_a_share_lost_during_a_copy_releases_it_to_run_again(
        world, monkeypatch, side, code):  # noqa: F811
    """A soft NFS mount on Linux ends a call with EIO, not with a timeout (issue 304)."""
    client, agent = _copy_that_breaks(world, monkeypatch, side, getattr(errno, code), {side})
    assert _jobs(client) == [("copy", "ssd", "queued", None)]
    detail = client.get("/api/jobs").json()["jobs"][0]["detail"]
    assert detail.startswith("waiting: ") and side in detail   # says which file, so where
    assert _copies(client) == {"flash": "verified"}
    _no_back_off()
    assert agent.once()
    assert _copies(client) == {"flash": "verified", "ssd": "verified"}


@pytest.mark.parametrize(("side", "shares"), [
    ("ssd", set()), ("flash", set()), ("ssd", {"flash"}), ("flash", {"ssd"})])
def test_a_disk_error_of_the_machine_itself_fails_the_copy(
        world, monkeypatch, side, shares):  # noqa: F811
    """The same code from a disk that is failing: running it again and again helps nobody."""
    client, _ = _copy_that_breaks(world, monkeypatch, side, errno.EIO, shares)
    assert [j[:3] for j in _jobs(client)] == [("copy", "ssd", "failed")]
    assert _copies(client) == {"flash": "verified"}


def test_a_share_lost_while_files_are_placed_still_fails_the_copy(world, monkeypatch):  # noqa: F811
    """Some files may be in place by then, so the user looks first."""
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    _assign(client, _artifact(roots), "ssd")

    def place(_staging, dst_dir, _rels):
        raise OSError(errno.EIO, os.strerror(errno.EIO), str(dst_dir))

    monkeypatch.setattr(executor.mounts, "on_share", lambda root: True)
    monkeypatch.setattr(transfer, "place", place)
    assert agent.once()
    assert [j[:3] for j in _jobs(client)] == [("copy", "ssd", "failed")]


def test_a_source_file_on_a_share_that_does_not_answer_is_not_missing(tmp_path, monkeypatch):
    src, spec = tmp_path / "a.gguf", transfer.FileSpec("a.gguf", 1)
    src.write_bytes(b"x")
    real = os.stat

    def gone(path, *a, **kw):
        if str(path) == str(src):
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        return real(path, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", gone)
        with pytest.raises(OSError) as e:
            transfer._copy_one(src, tmp_path / "out/a.gguf", spec, lambda n: None)
    assert e.value.errno == errno.EIO
    src.unlink()
    with pytest.raises(transfer.TransferError, match="source file is missing"):
        transfer._copy_one(src, tmp_path / "out/a.gguf", spec, lambda n: None)


def test_which_mounts_are_shares():
    table = {"/": "/dev/sda1", "/mnt/flash": "nas.example.lan:/volume1/models-flash",
             "/mnt/smb": "//user@nas.example.lan/models", "/mnt/disk": "tank/models",
             "/mnt/flash/local": "/dev/sdb1", "/net": "map -hosts"}
    said = {p: mounts.remote_source(p, table) for p in (
        "/mnt/flash", "/mnt/flash/models", "/mnt/smb/a", "/mnt/flash2", "/mnt/disk/a",
        "/mnt/flash/local/a", "/net/a", "/opt/models")}
    assert [p for p, share in said.items() if share] == [
        "/mnt/flash", "/mnt/flash/models", "/mnt/smb/a"]
    assert mounts.remote_source("/mnt/flash", {}) is False


def test_stalled_share_does_not_hide_other_tier_changes(world, monkeypatch):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    agent.probe_timeout_s = 1.5   # what the stalled share really costs the first pass
    original = os.scandir
    release = threading.Event()
    done = threading.Event()
    calls = []

    def stalled(path):
        if path == roots["ssd"]:
            calls.append(path)
            release.wait(3 * SLOW_S)
            done.set()
        return original(path)

    marker = roots["flash"] / MARKER_FILE
    kept = marker.read_bytes()
    marker.unlink()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", stalled)
            assert agent.access_pass()
            assert not done.is_set()
            tiers = _reported(client)
            assert not tiers["ssd"]["reached"] and "timed out" in tiers["ssd"]["why"]
            assert not tiers["flash"]["reached"]
            marker.write_bytes(kept)
            # No look waits for the blocked share any more, so this is time for flash alone.
            agent.probe_timeout_s = SLOW_S
            _until(lambda: agent.access_pass() and _reported(client)["flash"]["reached"],
                   "flash is reached")
            _until(lambda: calls, "the share is listed")
            assert len(calls) == 1 and not done.is_set()  # never stack probes on a blocked share
    finally:
        release.set()
    assert done.wait(SLOW_S)
    # The old probe may still be unwinding. Only a new probe can restore reach.
    _until(lambda: agent.access_pass() and _reported(client)["ssd"]["reached"],
           "ssd is reached again")


def test_directory_timeout_and_recovery_with_marker_still_visible(world, monkeypatch):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    original = os.scandir

    def unavailable(path):
        if path == roots["ssd"]:
            raise TimeoutError(errno.ETIMEDOUT, "Operation timed out")
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", unavailable)
        assert agent.access_pass()
        tiers = _reported(client)
        assert not tiers["ssd"]["reached"] and "timed out" in tiers["ssd"]["why"]
        assert tiers["flash"]["reached"]
        assert not agent.access_pass()
    assert agent.access_pass()
    assert _reported(client)["ssd"]["reached"]


# ------------------------------------------------------------------ issue 303, during a job
class Stalled:
    """A share that stops answering: listing `root` blocks until `answer`, as a call on a
    hung mount does. Counts the listings that blocked.

    The deadline of a look passes for the blocked listing alone, as soon as the other tiers
    have answered: no test waits for it, and no slow disk makes a healthy tier miss it.
    test_stalled_share_does_not_hide_other_tier_changes has a real deadline."""

    def __init__(self, monkeypatch, agent, tier: str, root: Path):
        self.gone, self.back = threading.Event(), threading.Event()
        self.listing = threading.Event()
        self.blocked = 0
        real = os.scandir

        def scandir(path="."):
            if self.gone.is_set() and Path(path) == root:
                self.blocked += 1
                self.listing.set()
                self.back.wait(3 * SLOW_S)
            return real(path)

        def wait(calls, timeout):
            stuck = agent._probes._calls.get(tier)
            if not self.gone.is_set() or stuck not in calls:
                return futures.wait(calls, timeout)
            assert self.listing.wait(SLOW_S)
            futures.wait([c for c in calls if c is not stuck], timeout)
            return futures.wait(calls, 0)
        monkeypatch.setattr(os, "scandir", scandir)
        monkeypatch.setattr("modelharbor.agent.probes.wait", wait)

    def stop(self) -> None:
        self.back.clear()
        self.gone.set()

    def answer(self) -> None:
        self.gone.clear()
        self.back.set()


@pytest.fixture
def busy(world, monkeypatch):  # noqa: F811
    """An agent that said hello, the tier reports and the write probes it makes after that,
    and its flash tier's share."""
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    agent.probe_timeout_s = SLOW_S
    probes: list[str] = []
    real = runner.write_probe

    def write_probe(root, name):
        probes.append(Path(root).parent.name)
        real(root, name)
    monkeypatch.setattr(runner, "write_probe", write_probe)
    share = Stalled(monkeypatch, agent, "flash", roots["flash"])
    yield client, agent, roots, _counted(agent), probes, share
    share.answer()


def _job(op="copy", dest="ssd", source="flash") -> JobSpec:
    return JobSpec(job=1, claim="c", op=op, dest=Place(dest, "hf/o/m"), files=[],
                   source=Place(source, "hf/o/m") if source else None)


WORK = {
    "copy from it": lambda a: setattr(a, "job", _job(dest="ssd", source="flash")),
    "copy to it": lambda a: setattr(a, "job", _job(dest="flash", source="ssd")),
    "download to it": lambda a: setattr(a, "job", _job("download", "flash", None)),
    "scan of it": lambda a: setattr(a, "scan", {"scan": 1, "claim": "c", "tier": "flash"}),
}


@pytest.mark.parametrize("start", WORK.values(), ids=WORK.keys())
def test_a_share_that_stalls_under_running_work_is_reported(busy, start):
    client, agent, _, sent, probes, share = busy
    start(agent)
    share.stop()
    assert agent.access_pass() is True
    t = _reported(client)["flash"]
    assert t["reached"] is False and "timed out" in t["why"]
    assert _tiers(client)["flash"]["agent_warning"].startswith("ai-01 does not reach flash")
    assert _reported(client)["ssd"]["reached"] is True
    # Later looks add no report and stack no probe on the blocked one.
    assert not agent.access_pass() and not agent.access_pass()
    assert len(sent) == 1 and share.blocked == 1 and probes == []


def test_a_share_that_answers_again_under_a_running_job_is_reported(busy):
    client, agent, _, sent, probes, share = busy
    agent.job = _job()
    share.stop()
    assert agent.access_pass()
    share.answer()
    _until(agent.access_pass, "the tier is reached again")
    t = _reported(client)["flash"]
    # The write result is the last one a full check gave, not a failure of the look.
    assert (t["reached"], t["read"], t["write"], t["write_why"]) == (True, True, True, None)
    assert t["error"] is None
    assert len(sent) == 2 and probes == []
    agent.job = None   # the full check the outage called for was held back until now
    assert agent.access_pass() and probes == ["flash"]
    assert agent.access_pass() is False and len(sent) == 3


def test_a_share_that_answers_again_after_the_job_is_checked_in_full(busy):
    client, agent, _, _, probes, share = busy
    agent.job = _job()
    share.stop()
    assert agent.access_pass()
    agent.job = None
    share.answer()
    _until(lambda: agent.access_pass() and _reported(client)["flash"]["reached"],
           "the tier is reached again")
    assert probes == ["flash"] and _reported(client)["flash"]["write"] is True


def test_a_marker_that_goes_during_a_job_writes_no_probe(busy):
    client, agent, roots, sent, probes, _ = busy
    agent.job = _job()
    marker = roots["flash"] / MARKER_FILE
    kept = marker.read_bytes()
    marker.unlink()
    assert agent.access_pass() and _reported(client)["flash"]["reached"] is False
    marker.write_bytes(kept)
    assert agent.access_pass() and _reported(client)["flash"]["reached"] is True
    assert len(sent) == 2 and probes == []


def test_a_healthy_tier_under_a_running_job_sends_nothing_and_its_due_check_waits(busy):
    client, agent, _, sent, probes, _ = busy
    agent.job = _job()
    for _ in range(3):
        assert agent.access_pass() is False
    agent.access_s = 0   # the 30-minute check falls due during the job
    assert agent.access_pass() is False
    assert sent == [] and probes == [] and _reported(client)["flash"]["reached"] is True
    agent.job = None
    assert agent.access_pass() is True and sorted(probes) == ["flash", "ssd"]


def test_a_failed_write_check_is_still_shown_during_a_job(busy, monkeypatch):
    client, agent, _, _, _, share = busy

    def denied(_root, _name):
        raise PermissionError(errno.EACCES, "Permission denied")
    with monkeypatch.context() as patch:
        patch.setattr(runner, "write_probe", denied)
        agent.run_checks(force=True)
        agent._resend = True
        assert agent.access_pass()
    assert _reported(client)["flash"]["write"] is False
    agent.job = _job()
    share.stop()
    assert agent.access_pass() and _reported(client)["flash"]["reached"] is False
    share.answer()
    _until(agent.access_pass, "the tier is reached again")
    t = _reported(client)["flash"]
    assert (t["reached"], t["write"], t["write_why"]) == (True, False, "Permission denied")


def test_the_pages_show_the_stalled_share_while_its_copy_still_runs(busy, monkeypatch):
    """A real copy, blocked reading the share as in the Linux run, and the agent's own
    access loop: the tier turns not reached, the job runs on, and it ends well once the
    share answers, with no restart."""
    client, agent, roots, _, _, share = busy
    copying = threading.Event()
    real = transfer._copy_one

    def copy_one(*args):
        copying.set()
        share.back.wait(3 * SLOW_S)
        return real(*args)
    monkeypatch.setattr(transfer, "_copy_one", copy_one)
    _assign(client, _artifact(roots), "ssd")
    share.stop()
    agent.reach_s = 0.05
    work = threading.Thread(target=agent.once)
    loop = threading.Thread(target=agent._access_loop)
    work.start()
    try:
        assert copying.wait(SLOW_S)
        loop.start()
        _until(lambda: not _reported(client)["flash"]["reached"], "the tier is not reached")
        assert _jobs(client) == [("copy", "ssd", "running", "ai-01")] and work.is_alive()
        assert share.blocked == 1
        share.answer()
        work.join(SLOW_S)
        assert not work.is_alive()
        _until(lambda: _reported(client)["flash"]["reached"], "the tier is reached again")
        assert _jobs(client) == [("copy", "ssd", "done", "ai-01")]
        assert _copies(client) == {"flash": "verified", "ssd": "verified"}
    finally:
        share.answer()
        agent.stop.set()
        agent.access_wake.set()
        work.join(SLOW_S)
        if loop.ident is not None:
            loop.join(SLOW_S)


def test_a_removed_marker_is_reported_after_a_look_with_no_job(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    sent = _counted(agent)
    assert agent.access_pass() is False and sent == []

    marker = roots["flash"] / MARKER_FILE
    kept = marker.read_bytes()
    marker.unlink()
    assert agent.access_pass() is True and len(sent) == 1
    t = _reported(client)
    assert t["flash"]["reached"] is False
    assert t["flash"]["why"].startswith("the tier marker is missing in ")
    assert "the share may not be mounted there" in t["flash"]["why"]
    assert _tiers(client)["flash"]["agent_warning"].startswith("ai-01 does not reach flash")
    assert agent.access_pass() is False and len(sent) == 1

    marker.write_bytes(kept)
    assert agent.access_pass() is True and len(sent) == 2
    assert _reported(client)["flash"]["reached"] is True
    assert _tiers(client)["flash"]["agent_warning"] is None


def test_a_job_released_for_a_missing_marker_reports_the_tier(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    sent = _counted(agent)
    _assign(client, _artifact(roots), "ssd")
    (roots["ssd"] / MARKER_FILE).unlink()
    assert agent.once() is True
    job = client.get("/api/jobs").json()["jobs"][0]
    assert job["state"] == "queued" and "tier marker of ssd is missing" in job["detail"]
    assert len(sent) == 1
    assert _reported(client)["ssd"]["reached"] is False
    assert "ai-01 does not reach ssd (the tier marker is missing" in _wait(client)


def test_a_scan_failed_because_the_folder_went_reports_the_tier(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    sent = _counted(agent)
    scan = _scan(client, "flash")
    roots["flash"].rename(roots["flash"].with_name("unmounted"))
    assert agent.once() is True
    assert _scan_now(client, scan["id"])["state"] == "failed"
    assert len(sent) == 1 and _reported(client)["flash"]["reached"] is False


def test_lost_answer_and_recovery_before_next_pass(world):  # noqa: F811
    from modelharbor.agent.client import Unreachable

    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    real = agent.client.access

    def lose_answer(tiers):
        real(tiers)
        raise Unreachable("answer lost")

    agent.client.access = lose_answer
    marker = roots["ssd"] / MARKER_FILE
    kept = marker.read_bytes()
    marker.unlink()
    agent.recheck(["ssd"])
    assert not _reported(client)["ssd"]["reached"]
    agent.client.access = real
    marker.write_bytes(kept)
    assert agent.access_pass()
    assert _reported(client)["ssd"]["reached"]


def test_a_report_the_service_did_not_take_is_sent_at_the_next_look(world):  # noqa: F811
    from modelharbor.agent.client import Unreachable

    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    real = agent.client.access

    def down(_tiers):
        raise Unreachable("the service does not answer")
    agent.client.access = down
    (roots["ssd"] / MARKER_FILE).unlink()
    agent.recheck(["ssd"])  # not sent, and not taken as sent
    assert _reported(client)["ssd"]["reached"] is True
    agent.client.access = real
    assert agent.access_pass() is True
    assert _reported(client)["ssd"]["reached"] is False


# ------------------------------------------------------------------ issue 117, local agent
def _local_world(client, settings, tmp_path):
    from modelharbor.agent.local import LocalAgent

    local = {"ssd": tmp_path / "svc" / "ssd" / "models",
             "flash": tmp_path / "svc" / "flash" / "models"}
    for name, root in local.items():
        root.mkdir(parents=True)
        settings.local_roots[name] = str(root.parent)
        r = client.patch(f"/api/tiers/{_tier_id(client, name)}", json={"local_agent": True})
        assert r.status_code == 200, r.text
    return local, LocalAgent(settings=settings, access_s=1800, reach_s=1800)


def _local_pass(agent) -> bool:
    with new_session() as session:
        claimed = agent.next_job(session)
        if claimed is None:
            return False
        agent.run_claimed(session, *claimed)
        return True


def _local_rows(client) -> dict[str, dict]:
    return {t["tier"]: t for t in client.get("/api/agents").json()["local"]["tiers"]}


def _local_access_text(client, tier) -> str:
    row = next(t for t in client.get("/api/tiers").json() if t["name"] == tier)
    return next(a for a in row["agents"] if a["agent_id"] is None)["access"]


def test_local_agent_rechecks_timed_out_directory_on_short_interval(
        world, tmp_path, monkeypatch):  # noqa: F811
    client, settings, _ = world
    local, agent = _local_world(client, settings, tmp_path)
    agent.reach_s = 0
    original = os.scandir

    def unavailable(path):
        if path == local["flash"]:
            raise TimeoutError(errno.ETIMEDOUT, "Share timed out")
        return original(path)

    with new_session() as session:
        agent.check_access(session)
        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", unavailable)
            assert agent.check_access(session) == ["flash"]
            assert not _local_rows(client)["flash"]["reached"]
        assert agent.check_access(session) == ["flash"]
        assert _local_rows(client)["flash"]["reached"]


def test_the_local_agent_records_a_tier_it_no_longer_reaches(world, tmp_path):  # noqa: F811
    client, settings, _ = world
    local, agent = _local_world(client, settings, tmp_path)
    _assign(client, _artifact({"flash": local["flash"]}), "ssd")
    assert _local_pass(agent) is True  # writes both markers, then copies
    assert _copies(client) == {"flash": "verified", "ssd": "verified"}
    with new_session() as session:
        agent.check_access(session, force=True)
    assert _local_rows(client)["ssd"]["reached"] is True

    marker = local["ssd"] / MARKER_FILE
    kept = marker.read_bytes()
    marker.unlink()  # the share went: an empty folder is where it was mounted
    _assign(client, _artifact({"flash": local["flash"]}, alias="n"), "ssd")
    assert _local_pass(agent) is True
    job = next(j for j in client.get("/api/jobs").json()["jobs"] if j["artifact"] == "n")
    assert job["state"] == "queued" and "tier marker of ssd is missing" in job["detail"]
    row = _local_rows(client)["ssd"]
    assert row["reached"] is False and "tier marker of ssd is missing" in row["why"]
    assert _tiers(client)["ssd"]["access_error"].startswith(
        "local agent: does not reach ssd (the tier marker of ssd is missing")
    assert _local_access_text(client, "ssd").startswith("does not reach ssd")
    assert not marker.exists()  # the local agent never rewrites a marker it wrote before

    agent.reach_s = 0  # the short look is due
    with new_session() as session:
        assert agent.check_access(session) == []  # nothing changed: no check runs
    marker.write_bytes(kept)
    with new_session() as session:
        assert agent.check_access(session) == ["ssd"]
    assert _local_rows(client)["ssd"]["reached"] is True
    assert _tiers(client)["ssd"]["access_error"] is None
    _no_back_off()
    assert _local_pass(agent) is True
    assert _copies(client, "n") == {"flash": "verified", "ssd": "verified"}


def test_the_local_agent_sees_a_folder_go_and_return_with_no_job(world, tmp_path):  # noqa: F811
    client, settings, _ = world
    local, agent = _local_world(client, settings, tmp_path)
    with new_session() as session:
        agent.check_access(session)
    assert _local_rows(client)["flash"]["reached"] is True
    agent.reach_s = 0
    gone = local["flash"].with_name("unmounted")
    local["flash"].rename(gone)
    with new_session() as session:
        assert agent.check_access(session) == ["flash"]
    row = _local_rows(client)["flash"]
    assert row["reached"] is False and row["why"].startswith("the folder of flash is not there")
    assert _tiers(client)["flash"]["access_error"].startswith(
        "local agent: does not reach flash (the folder of flash is not there")
    with new_session() as session:
        assert agent.check_access(session) == []
    gone.rename(local["flash"])
    with new_session() as session:
        assert agent.check_access(session) == ["flash"]
    assert _local_rows(client)["flash"]["reached"] is True


# ------------------------------------------------------------------ issue 125
def test_free_space_is_reported_for_a_read_only_tier_and_a_writable_one(world):  # noqa: F811
    """The macOS run (7.4) saw free space for one of an agent's two tiers, the other
    `read_only: true` in its agent.yml. Not reproduced: both are reported, in hello and in
    the scheduled report, and with the Tiers page's read-only setting too."""
    client, _, roots = world
    agent_id, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots, read_only=("ssd",))
    agent.hello()
    for name, t in _reported(client).items():
        assert t["reached"] is True, name
        assert t["free"] is not None and t["free"] > 0, name
        assert t["total"] is not None and t["total"] >= t["free"], name
    assert _reported(client)["ssd"]["read_only"] is True

    # Set read-only for it on the Tiers page as well, then the scheduled report.
    r = client.patch(f"/api/tiers/{_tier_id(client, 'flash')}",
                     json={"read_only_agents": [agent_id]})
    assert r.status_code == 200, r.text
    agent.fetch_tiers()
    agent.access_s = 0
    assert agent.report_access() is True
    for name, t in _reported(client).items():
        assert t["free"] is not None and t["total"] is not None, name
    assert _reported(client)["flash"]["read_only_set"] is True


def test_free_space_follows_a_folder_that_was_not_there(world):  # noqa: F811
    """A tier whose folder was not there at a report has no free space in it (the Agents
    page shows a dash, beside "not reached" and why); the next report after it is back has
    it again."""
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    gone = roots["ssd"].with_name("unmounted")
    roots["ssd"].rename(gone)
    agent = _host(client, token, roots, read_only=("ssd",))
    agent.hello()
    t = _reported(client)
    assert (t["ssd"]["free"], t["ssd"]["total"], t["ssd"]["reached"]) == (None, None, False)
    assert t["flash"]["free"] is not None
    gone.rename(roots["ssd"])
    assert agent.access_pass() is True
    t = _reported(client)["ssd"]
    assert t["reached"] is True and t["free"] is not None and t["total"] is not None


def test_zero_free_space_is_kept_as_zero(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    tiers = {n: {**i, "free": 0} for n, i in _reported_body(agent).items()}
    r = client.post("/api/agent/access", json={"tiers": tiers}, headers=_auth(token))
    assert r.status_code == 200
    assert {n: t["free"] for n, t in _reported(client).items()} == {"flash": 0, "ssd": 0}


def _reported_body(agent) -> dict[str, dict]:
    from modelharbor.agent.runner import tier_report

    return tier_report(agent.cfg, agent.folders, agent.access)


def test_marker_helpers_agree_with_the_service(world):  # noqa: F811
    """`reached` on the agent judges a report as the service does, for the log."""
    from modelharbor.agent.runner import reached

    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    body = _reported_body(agent)
    service = _reported(client)
    for name, info in body.items():
        assert reached(info, agent.markers.get(name)) is service[name]["reached"], name
    executor.write_marker(roots["ssd"], "not-the-id", "ssd")
    info = _reported_body(agent)["ssd"]
    assert reached(info, agent.markers["ssd"]) is False


def test_an_access_report_from_an_agent_below_protocol_5_is_refused(world):  # noqa: F811
    client, _, _ = world
    _, token = _add_agent(client)
    r = client.post("/api/agent/hello", json={"protocol": 4}, headers=_auth(token))
    assert r.status_code == 426
    tiers = {"ssd": {"present": True, "marker": "x", "free": 1, "total": 2}}
    r = client.post("/api/agent/access", json={"tiers": tiers}, headers=_auth(token))
    assert r.status_code == 426 and r.json()["min_protocol"] == 5
    assert client.get("/api/agents").json()["agents"][0]["tiers"] == []