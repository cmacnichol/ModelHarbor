"""How fast a tier's drive reads (issue 366): the test itself, on systems that can keep the file
cache out of it, and with a stand-in for it both agents, the service's answer and the report.
The figure a real drive gives is not judged here."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_host_agent import _add_agent, _artifact, _assign, _auth, _host, _markers, world

from modelharbor.agent import engines as engine_io
from modelharbor.agent import executor, mounts, read_speed
from modelharbor.agent.client import Refused, Unreachable
from modelharbor.agent.local import LocalAgent
from modelharbor.agent.scan import scan_tier
from modelharbor.app import create_app
from modelharbor.catalog.models import Scan, ScanState, Tier, TransferJob, utcnow
from modelharbor.config import EngineConfig, Settings, TierConfig
from modelharbor.db import new_session

__all__ = ["world"]   # the fixture

GB = 1_000_000_000


def _files(folder: Path) -> set[str]:
    return {p.name for p in folder.iterdir() if "speed" in p.name}


# ------------------------------------------------------------------ the test itself
@pytest.fixture
def drive(tmp_path, monkeypatch):
    """A folder that can really be tested, with a small test file."""
    if why := read_speed.cannot(tmp_path):
        pytest.skip(why)
    monkeypatch.setattr(read_speed, "SIZE", 32 * 1024**2)
    monkeypatch.setattr(read_speed, "LOOK_S", 0.01)
    return tmp_path


def test_a_drive_is_measured_and_only_the_figure_stays(drive):
    found = read_speed.measure(drive, "ai 01", lambda: None)
    assert found["read_speed"] > 0 and found["read_speed_why"] is None
    assert _files(drive) == {".modelharbor-speed-ai_01"}
    assert read_speed.known(drive, "ai 01") == found
    assert read_speed.known(drive, "other") is None
    assert scan_tier(drive, set(), lambda: None) == []


def test_a_leftover_is_removed_and_what_a_link_points_to_is_not_touched(drive):
    target = drive / "model"
    target.write_bytes(b"weights")
    (drive / ".modelharbor-speedtest-a").symlink_to(target)
    read_speed.measure(drive, "a", lambda: None)
    assert target.read_bytes() == b"weights"
    assert _files(drive) == {".modelharbor-speed-a"}


def test_a_test_gives_way_and_leaves_nothing(drive, monkeypatch):
    monkeypatch.setattr(read_speed, "SIZE", 512 * 1024**2)
    asked = []

    def hold():
        asked.append(1)
        if len(asked) == 2:   # it runs
            assert _files(drive) <= {".modelharbor-speedtest-a"}
            return "a job waits"
        return None

    with pytest.raises(read_speed.Held, match="a job waits"):
        read_speed.measure(drive, "a", hold)
    assert _files(drive) == set()


def test_a_test_that_fails_leaves_nothing(drive, monkeypatch):
    def broken(fd, halt):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(read_speed, "_read", broken)
    with pytest.raises(OSError, match="Input/output"):
        read_speed.measure(drive, "a", lambda: None)
    assert _files(drive) == set()


def test_a_file_in_the_cache_gives_no_figure(drive, monkeypatch):
    """What the check of the cache is there for: a system that keeps the file in it after all."""
    monkeypatch.setattr(read_speed, "_open_uncached", lambda path, flags: os.open(path, flags))
    with pytest.raises(read_speed.NotMeasured, match="100% of the test file was in the file"):
        read_speed.measure(drive, "a", lambda: None)
    assert _files(drive) == set()


# ------------------------------------------------------------------ what cannot be measured
def test_where_the_cache_cannot_be_kept_out_there_is_no_test(tmp_path, monkeypatch):
    monkeypatch.setattr(read_speed, "on_share", lambda folder: True)
    assert read_speed.cannot(tmp_path) == "it is a network share"
    monkeypatch.setattr(read_speed, "on_share", lambda folder: False)
    monkeypatch.setattr(read_speed, "mount_info", lambda folder: (False, None))
    monkeypatch.setattr(read_speed, "sys", SimpleNamespace(platform="win32"))
    assert "on this system" in read_speed.cannot(tmp_path)
    monkeypatch.setattr(read_speed, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(os, "preadv", None, raising=False)
    for kind, said in (("ext4", None), ("tmpfs", "on tmpfs"), ("zfs", "on zfs"),
                       (None, "on its file system")):
        monkeypatch.setattr(read_speed, "filesystem", lambda folder, kind=kind: kind)
        why = read_speed.cannot(tmp_path)
        assert why is None if said is None else said in why


@pytest.mark.skipif(sys.platform != "win32", reason="Windows roots")
def test_a_windows_share_is_named_as_one(monkeypatch):
    assert read_speed.cannot(Path("//nas.example.lan/models/x")) == "it is a network share"


def test_the_type_of_file_system_is_read_from_the_mount_table():
    linux = "/dev/sda1 / ext4 rw 0 0\nnas.example.lan:/m /mnt/my\\040nas nfs4 rw 0 0\n"
    assert mounts.parse_proc_types(linux) == {"/": "ext4", "/mnt/my nas": "nfs4"}
    macos = ("/dev/disk3s1 on /System/Volumes/Data (apfs, local, journaled)\n"
             "//u@nas.example.lan/m on /Volumes/m (smbfs, nodev)\n")
    assert mounts.parse_mount_types(macos) == {"/System/Volumes/Data": "apfs",
                                               "/Volumes/m": "smbfs"}


def test_a_nearly_full_drive_has_no_room(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage",
                        lambda p: SimpleNamespace(total=100 * GB, used=0, free=14 * GB))
    assert read_speed.no_room(tmp_path, 0.95) is None   # 86 + 4.3 of 100 GB
    assert "nearly full" in read_speed.no_room(tmp_path, 0.90)


def _engine(models=(), busy=True, reachable=True) -> list[dict]:
    return [{"name": "llama", "reachable": reachable, "models": list(models),
             "capabilities": {"version": 1, "can": {"busy": busy}}}]


@pytest.mark.parametrize("reports, said", [
    ([], None),
    (_engine(), None),
    (_engine([{"loaded": True, "busy": False}]), None),   # a model that is only loaded
    (_engine([{"loaded": True, "busy": True}]), "llama is answering"),
    (_engine([{"loaded": True, "busy": False, "loading": True}]), "llama is loading a model"),
    (_engine([{"loaded": True, "busy": False}], busy=False), "cannot tell whether llama is ans"),
    (_engine([{"loaded": False, "busy": False}], busy=False), None),
    (_engine(reachable=False), "cannot tell whether llama is in use"),
])
def test_engines_in_use_hold_a_test_back(reports, said):
    why = read_speed.engines_hold(reports)
    assert why is None if said is None else why.startswith(said)


@pytest.mark.parametrize("change", [
    {"total": 1}, {"bytes_per_s": 0}, {"bytes_per_s": "fast"}, {"bytes_per_s": True},
    {"measured": "yesterday"}, None])
def test_a_kept_figure_that_does_not_hold_is_none(tmp_path, change):
    good = {"bytes_per_s": 7 * GB, "measured": "2026-12-27T10:00:00+00:00",
            "total": shutil.disk_usage(tmp_path).total}
    path = tmp_path / ".modelharbor-speed-a"
    path.write_text(json.dumps(good), encoding="utf-8")
    assert read_speed.known(tmp_path, "a")["read_speed"] == 7 * GB
    path.write_text("{" if change is None else json.dumps(good | change), encoding="utf-8")
    assert read_speed.known(tmp_path, "a") is None


# ------------------------------------------------------------------ the agents
class Drive:
    """Stands in for the test: keeps a figure as it does, and asks `hold` as it does."""

    def __init__(self, monkeypatch):
        self.tests: list[str] = []
        self.during = lambda: None   # what happens while a test runs
        monkeypatch.setattr(read_speed, "cannot", lambda folder: None)
        monkeypatch.setattr(read_speed, "no_room", lambda folder, high_water: None)
        monkeypatch.setattr(read_speed, "measure", self.measure)

    def measure(self, folder, agent, hold):
        for step in (lambda: None, self.during):
            step()
            if why := hold():
                raise read_speed.Held(why)
        self.tests.append(folder.parent.name)
        kept = {"bytes_per_s": 7 * GB, "measured": "2026-12-27T10:00:00+00:00",
                "total": shutil.disk_usage(folder).total}
        (folder / f".modelharbor-speed-{agent}").write_text(json.dumps(kept), encoding="utf-8")
        return read_speed.known(folder, agent)


@pytest.fixture
def drives(monkeypatch):
    return Drive(monkeypatch)


def _speeds(client) -> dict:
    [agent] = client.get("/api/agents").json()["agents"]
    return {t["tier"]: (t["read_speed"], t["read_speed_at"], t["read_speed_why"])
            for t in agent["tiers"]}


MEASURED = (7 * GB, "2026-12-27T10:00:00+00:00", None)


def test_an_idle_agent_measures_each_tier_once_and_reports_it(world, drives):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    assert _speeds(client) == dict.fromkeys(("ssd", "flash"), (None, None, read_speed.NOT_YET))
    for _ in range(4):
        assert not agent.once()
    assert drives.tests == ["ssd", "flash"]
    assert _speeds(client) == {"ssd": MEASURED, "flash": MEASURED}
    again = _host(client, token, roots)   # a restart
    again.hello()
    again.once()
    assert len(drives.tests) == 2 and _speeds(client)["ssd"] == MEASURED


def test_a_job_goes_before_a_test_and_ends_one(world, drives):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    art = _artifact(roots)
    drives.during = lambda: _assign(client, art, "ssd")
    assert not agent.once()   # it measures, and a job comes
    assert drives.tests == []
    assert _speeds(client)["ssd"][2] == "not measured yet: a job waits for this agent"
    drives.during = lambda: None
    assert agent.once()       # the job
    agent._speed_next.clear()
    agent.once()
    assert drives.tests == ["ssd"]


def test_a_tier_that_had_to_wait_is_not_tried_at_every_pass(world, drives):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, {"ssd": roots["ssd"]})
    agent.hello()
    agent.cfg.engines = [{"name": "llama", "type": "llama-server", "url": "http://127.0.0.1:1"}]
    asked = []
    agent.client.read_test = lambda tier: asked.append(tier) or {"hold": None, "high_water": 1}
    agent.once()
    agent.once()
    assert asked == ["ssd"] and drives.tests == []
    assert "cannot tell whether llama is in use" in _speeds(client)["ssd"][2]


@pytest.mark.parametrize("how", ["read only", "dry run", "share", "full"])
def test_what_is_not_measured_says_why(world, drives, monkeypatch, how):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    if how == "share":
        monkeypatch.setattr(read_speed, "cannot", lambda folder: "it is a network share")
    if how == "full":
        monkeypatch.setattr(read_speed, "no_room", lambda folder, high_water:
                            "no room" if high_water == 0.9 else None)
    agent = _host(client, token, {"ssd": roots["ssd"]}, execute=how != "dry run",
                  read_only=("ssd",) if how == "read only" else ())
    agent.hello()
    agent.once()
    assert drives.tests == [] and _files(roots["ssd"]) == set()
    assert _speeds(client)["ssd"][2] == {
        "read only": "not measured: read-only for this agent",
        "dry run": "not measured: a dry run writes no file",
        "share": "not measured: it is a network share", "full": "not measured: no room"}[how]


def test_what_a_killed_agent_left_is_deleted_before_the_room_is_judged(world, drives,
                                                                       monkeypatch):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    left = roots["ssd"] / ".modelharbor-speedtest-ai-01"
    left.write_bytes(b"x")
    monkeypatch.setattr(read_speed, "no_room", lambda folder, high_water:
                        "no room" if left.exists() else None)
    agent = _host(client, token, {"ssd": roots["ssd"]})
    agent.hello()
    agent.once()
    assert drives.tests == ["ssd"] and not left.exists()


@pytest.mark.parametrize("error, said", [(OSError(5, "Input/output error"), "Input/output error"),
                                         (ValueError("odd"), "ValueError")])
def test_a_test_that_breaks_does_not_stop_the_agent(world, drives, error, said):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, {"ssd": roots["ssd"]})
    agent.hello()

    def broken():
        raise error
    drives.during = broken
    assert not agent.once()
    assert _speeds(client)["ssd"][2] == f"not measured: {said}"


def test_an_older_service_is_asked_once_and_nothing_is_measured(world, drives):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    asked = []

    def unknown(tier):
        asked.append(tier)
        raise Refused(404, "Not Found")

    agent.client.read_test = unknown
    agent.once()
    agent.once()
    assert asked == ["ssd"] and drives.tests == []


def test_a_service_that_stops_answering_ends_a_test(world, drives):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()

    def gone(tier):
        raise Unreachable("no answer")

    def go():
        agent.client.read_test = gone
    drives.during = go
    agent.once()
    assert drives.tests == []
    assert _speeds(client)["ssd"][2] == "not measured yet: the service does not answer"


def test_the_report_of_an_older_agent_has_no_figure(world):
    client, _, _ = world
    _, token = _add_agent(client)
    r = client.post("/api/agent/hello", headers=_auth(token), json={
        "protocol": 5, "tiers": {"ssd": {"present": True}}})
    assert r.status_code == 200
    assert _speeds(client)["ssd"] == (None, None, None)


# ------------------------------------------------------------------ what the service says
def test_the_service_holds_a_test_back_for_file_work(world):
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    _host(client, token, roots).hello()

    def ask(tier="ssd"):
        r = client.get("/api/agent/read-test", params={"tier": tier}, headers=_auth(token))
        assert r.status_code == 200
        return r.json()

    assert ask() == {"hold": None, "high_water": 0.9}
    assert "no tier" in ask("other")["hold"]
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        scan = Scan(tier_id=tier.id, state=ScanState.running.value)
        session.add(scan)
        session.commit()
        assert ask()["hold"] == "a scan runs on the tier"
        scan.state = ScanState.queued.value
        session.commit()
        assert ask()["hold"] == "a scan waits for this agent"
        session.delete(scan)
        session.commit()
    _assign(client, _artifact(roots), "ssd")
    assert ask()["hold"] == "a job waits for this agent"
    r = client.post("/api/agent/jobs/claim", json={}, headers=_auth(token))
    assert r.status_code == 200
    assert ask()["hold"] == ask("flash")["hold"] == "a job runs on the tier"
    with new_session() as session:
        assert session.scalars(select(TransferJob)).one().state.value != "queued"


# ------------------------------------------------------------------ the local agent
def test_the_local_agent_measures_the_tiers_it_works(tmp_path, drives):
    settings = Settings(database_url=database_url(tmp_path), tiers=[
        TierConfig(name="ssd", level=1, role="serving", host="here",
                   root=str(tmp_path / "ssd" / "models"), budget_gb=1)])
    (tmp_path / "ssd" / "models").mkdir(parents=True)
    client = TestClient(create_app(settings))

    def shown():
        [t] = client.get("/api/agents").json()["local"]["tiers"]
        return t["read_speed"], t["read_speed_at"], t["read_speed_why"]

    agent = LocalAgent(settings=settings)
    with new_session() as session:
        tier = session.scalars(select(Tier)).one()
        tier.local_agent = True
        session.commit()
        agent.check_access(session)
        agent.measure_speed(session)
        assert drives.tests == []   # its marker is not written, so it may be another folder
        executor.write_marker(tmp_path / "ssd" / "models", tier.marker_id, "ssd")
        tier.marker_written = utcnow()
        session.commit()
        agent.check_access(session, force=True)
        settings.engines = [EngineConfig(name="llama", type="llama-server",
                                         url="http://127.0.0.1:1")]
        agent.measure_speed(session)
        assert drives.tests == [] and "whether llama is in use" in shown()[2]
        settings.engines = []
        agent.measure_speed(session)   # too soon after the last try
        assert drives.tests == []
        agent._speed_next.clear()
        agent.measure_speed(session)
        agent.measure_speed(session)
        assert drives.tests == ["ssd"] and shown() == MEASURED


# ------------------------------------------------------------------ engine reads
def test_a_read_for_a_test_does_not_undo_the_counters_of_another(monkeypatch):
    """Both agents read the engines on another thread at the same time."""
    from modelharbor.agent.engines import adapters
    inside = []

    def slow(engine, roots, http):
        inside.append(engine.name)
        assert engine_io._READING.locked()
        return {"models": [], "capabilities": {"loaded": True}}

    engine_io._load_adapters()
    monkeypatch.setitem(engine_io.ADAPTERS, "llama-server", slow)
    adapters.reset_counters()
    config = [{"name": "llama", "type": "llama-server", "url": "http://127.0.0.1:1"}]
    assert engine_io.read_all(config, {}, counters=False)[0]["reachable"]
    assert engine_io.read_all(config, {})[0]["reachable"]
    assert inside == ["llama", "llama"] and not engine_io._READING.locked()
