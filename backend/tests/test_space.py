"""Drive space per tier (issue 137): the summary rules and the local agent's reading."""

from __future__ import annotations

import datetime as dt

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
