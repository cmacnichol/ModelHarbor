"""Drive space per tier (issue 137): the summary rules and the local agent's reading."""

from __future__ import annotations

import datetime as dt
import threading
import time

import pytest
from test_downloads import _make, _tiers

from modelharbor.catalog.models import Agent
from modelharbor.db import get_session
from modelharbor.tiers import space
from modelharbor.tiers.space import Space

NOW = dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.UTC)
GB = 10**9


def test_the_summary_is_the_volume_with_the_least_free_space():
    got = space.summary([Space(50 * GB, 100 * GB), Space(5 * GB, 20 * GB), Space(None)])
    assert (got.free, got.total, got.stale) == (5 * GB, 20 * GB, False)


def test_a_stale_report_loses_to_a_current_one_but_shows_when_it_is_all_there_is():
    old = Space(1 * GB, 10 * GB, stale=True)
    fresh = Space(40 * GB, 100 * GB)
    assert space.summary([old, fresh]).free == 40 * GB
    got = space.summary([old])
    assert (got.free, got.stale) == (1 * GB, True)


def test_no_report_gives_an_empty_summary():
    assert not space.summary([Space(None), Space()]).known


def test_a_report_is_old_after_three_missed_reports():
    fresh = (NOW - dt.timedelta(seconds=space.STALE_AFTER_S - 1)).isoformat()
    old = (NOW - dt.timedelta(seconds=space.STALE_AFTER_S + 1)).isoformat()
    assert not space.from_report({"free": 1, "total": 2, "reported": fresh}, NOW).stale
    assert space.from_report({"free": 1, "total": 2, "reported": old}, NOW).stale
    # No timestamp (an agent from before it was stamped): not called old; no free: not stale.
    assert not space.from_report({"free": 1, "total": 2}, NOW).stale
    assert not space.from_report({"free": None, "reported": old}, NOW).stale


def test_a_missing_free_is_not_reported_not_zero():
    got = space.from_report({"free": None, "total": None}, NOW)
    assert got.free is None and not got.known


def test_warning_needs_a_current_report_past_the_high_water_mark():
    assert "95% full" in space.warning("nas-flash", Space(5 * GB, 100 * GB), 0.9)
    assert space.warning("nas-flash", Space(50 * GB, 100 * GB), 0.9) is None
    assert space.warning("nas-flash", Space(5 * GB, 100 * GB, stale=True), 0.9) is None
    assert space.warning("nas-flash", Space(None), 0.9) is None


def test_the_local_agent_reads_its_folder_and_nothing_when_it_is_not_there(tmp_path):
    space._local_cache.clear()
    got = space.local_usage(str(tmp_path), NOW)
    assert got.known and got.total and got.reported == NOW
    assert not space.local_usage(str(tmp_path / "missing"), NOW).known
    assert not space.local_usage(None, NOW).known


# ------------------------------------------------------------------ through the API
def _tier(client, name):
    return {t["name"]: t for t in client.get("/api/tiers").json()}[name]


def test_the_tiers_page_gets_each_agents_volume_and_a_tier_summary(client):
    session = next(get_session())
    session.add_all([
        Agent(name="alpha", token_sha256="0" * 64, tiers={
            "nas-flash": {"reached": True, "free": 80 * GB, "total": 100 * GB,
                          "reported": dt.datetime.now(dt.UTC).isoformat()}}),
        Agent(name="beta", token_sha256="1" * 64, tiers={
            "nas-flash": {"reached": True, "free": 5 * GB, "total": 100 * GB,
                          "reported": dt.datetime.now(dt.UTC).isoformat()}}),
    ])
    session.commit()
    t = _tier(client, "nas-flash")
    rows = {r["name"]: r for r in t["agents"]}
    assert (rows["alpha"]["space_free"], rows["beta"]["space_free"]) == (80 * GB, 5 * GB)
    assert (t["reported_free"], t["reported_total"], t["space_stale"]) == (5 * GB, 100 * GB, False)
    assert "95% full" in t["space_warning"]


def test_an_old_report_is_marked_and_does_not_warn(client):
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=space.STALE_AFTER_S + 60)).isoformat()
    session = next(get_session())
    session.add(Agent(name="alpha", token_sha256="0" * 64, tiers={
        "nas-flash": {"reached": True, "free": 1 * GB, "total": 100 * GB, "reported": old}}))
    session.commit()
    t = _tier(client, "nas-flash")
    assert t["agents"][0]["space_stale"] is True
    assert (t["reported_free"], t["space_stale"], t["space_warning"]) == (1 * GB, True, None)


def test_a_tier_nobody_reports_for_has_no_space_not_zero(client):
    t = _tier(client, "nas-flash")
    assert (t["reported_free"], t["reported_total"], t["space_warning"]) == (None, None, None)


# ------------------------------------------------------------------ a folder that hangs
def _within(seconds, call):
    """What `call` gives, or a failure when it takes longer: a hung call is left behind."""
    out: list = []
    thread = threading.Thread(target=lambda: out.append(call()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert out, f"no answer in {seconds} s"
    return out[0]


@pytest.fixture
def hangs(monkeypatch):
    """Whoever looks at a volume waits, as on a dead share, until the test ends. Gives the
    folders asked for."""
    asked: list[str] = []
    gone = threading.Event()

    def usage(path):
        asked.append(str(path))
        gone.wait(30)
        raise OSError("the share is gone")

    space._local_cache.clear()
    monkeypatch.setattr(space, "LOCAL_WAIT_S", 0.2)
    monkeypatch.setattr(space.shutil, "disk_usage", usage)
    yield asked
    gone.set()


def test_the_tiers_answer_while_a_local_folder_hangs(tmp_path, hangs):
    client, _, _, _ = _make(tmp_path, _tiers(tmp_path))
    for name in ("ssd", "flash", "archive"):
        (tmp_path / name).mkdir(exist_ok=True)
    for _ in range(3):   # every page asks again, and no reading is added to the one that hangs
        rows = _within(10, lambda: client.get("/api/tiers").json())
        assert [(t["name"], t["reported_free"], t["space_warning"]) for t in rows] == [
            ("ssd", None, None), ("flash", None, None), ("archive", None, None)]
    assert len(hangs) == len(set(hangs)) == 3


def test_a_folder_that_hangs_keeps_its_last_reading_with_its_age(tmp_path, hangs):
    path = str(tmp_path)
    ago = space.LOCAL_CACHE_S + 60
    space._local_cache[path] = (time.monotonic() - ago, (5 * GB, 100 * GB))
    got = _within(10, lambda: space.local_usage(path, NOW))
    assert (got.free, got.total, got.stale) == (5 * GB, 100 * GB, False)
    assert abs((NOW - got.reported).total_seconds() - ago) < 5
    # In the end it is as old as a host agent's report that stopped coming, and warns no more.
    space._local_cache[path] = (time.monotonic() - space.STALE_AFTER_S - 60, (5 * GB, 100 * GB))
    old = _within(10, lambda: space.local_usage(path, NOW))
    assert old.stale and space.warning("flash", old, 0.9) is None


def test_a_folder_that_answers_again_is_read_again(tmp_path, monkeypatch):
    space._local_cache.clear()
    monkeypatch.setattr(space, "LOCAL_WAIT_S", 0.2)
    back = threading.Event()
    real = space.shutil.disk_usage

    def usage(path):
        back.wait(30)
        return real(path)

    monkeypatch.setattr(space.shutil, "disk_usage", usage)
    assert not _within(10, lambda: space.local_usage(str(tmp_path), NOW)).known
    back.set()
    for _ in range(100):
        if space.local_usage(str(tmp_path), NOW).known:
            break
        time.sleep(0.05)
    assert space.local_usage(str(tmp_path), NOW).known
    assert str(tmp_path) not in space._local_reads
