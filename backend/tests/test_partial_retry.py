"""A copy to a ready or the serving tier that stopped part way (issue 350; docs/tiering.md,
"A partial copy on another tier"): Retry finishes it, nothing repeats it, and its files are
counted once. The archive tier's side is test_archive_retry.py."""

from __future__ import annotations

import datetime as dt
import shutil
from collections import namedtuple

import pytest
from test_archive_retry import _breaks
from test_jobs import _add, _copies, _jobs, _tier_id, local  # noqa: F401

from modelharbor.catalog.models import Artifact, CopyState, TransferJob
from modelharbor.db import new_session
from modelharbor.tiers.policy import ArtifactView, Move, TierSpec, Trigger, evaluate

GB = 1_000_000_000
NOW = dt.datetime(2026, 12, 25, tzinfo=dt.UTC)
SERVING = TierSpec("mac-ssd", 1, 100 * GB, 0.90, 0.75, "serving")
READY = TierSpec("nas-flash", 2, 100 * GB, 0.90, 0.80)
ARCHIVE = TierSpec("nas-archive", 3, None, role="archive")
TIERS = [SERVING, READY, ARCHIVE]


def art(alias, gb, copies, policy="cached", **kw):
    return ArtifactView(alias, int(gb * GB), policy, dict(copies), **kw)


def ops(p):
    return [(a.op, a.alias, a.tier) for a in p.actions]


def blocked(p):
    return {(b.op, b.alias, b.tier): b.reason for b in p.blocked}


# ------------------------------------------------------------------ pure engine
OLD = NOW - dt.timedelta(days=60)
AUTO = frozenset({"demand", "idle", "pressure", "archive"})


@pytest.mark.parametrize(("rule", "tier", "kw", "trigger"), [
    ("pinned", "mac-ssd", {"policy": "pinned"}, Trigger("assignment")),
    ("demand", "mac-ssd", {}, Trigger("automation", ("m",), rules=AUTO)),
    ("manual", "mac-ssd", {}, Trigger("manual", ("m",), "promote")),
    ("request", "mac-ssd", {}, Trigger("automation", moves=(Move("m", "mac-ssd"),))),
    ("request", "nas-flash", {}, Trigger("automation", moves=(Move("m", "nas-flash"),))),
    ("assigned", "nas-flash", {"policy": "nas-only", "home": "nas-flash"}, Trigger("assignment")),
    ("idle", "nas-flash", {"last_used": OLD}, Trigger("idle")),
    ("update-copy", "mac-ssd", {"update_approved": True, "older_on": ["mac-ssd"]},
     Trigger("automation")),
    ("update-copy", "nas-flash", {"update_approved": True, "older_on": ["nas-flash"]},
     Trigger("automation")),
])
def test_every_rule_that_makes_a_copy_makes_a_partial_one_again(rule, tier, kw, trigger):
    """60 of 100 GB, so the room of one copy: the partial one's files are counted already.
    The archive tier's rules are in test_policy.py."""
    source = "nas-flash" if tier == "mac-ssd" else "mac-ssd"
    m = art("m", 60, {tier: "partial", source: "verified", "nas-archive": "verified"}, **kw)
    p = evaluate(TIERS, [m], trigger, NOW)
    assert [(a.op, a.tier, a.rule, a.source_tier) for a in p.actions] == [
        ("copy", tier, rule, source)]
    # The whole model is staged beside the files that are there: the job asks for all of it.
    assert p.actions[0].bytes == 60 * GB
    assert p.usage_before[tier] == p.usage_after[tier] == 60 * GB
    m.copies[tier] = "transferring"
    assert ("copy", "m", tier) not in ops(evaluate(TIERS, [m], trigger, NOW))


def test_an_assigned_ready_copy_keeps_the_hotter_copy_until_it_is_verified():
    m = art("m", 5, {"mac-ssd": "verified", "nas-flash": "partial"}, "nas-only", home="nas-flash")
    p = evaluate(TIERS, [m], Trigger("assignment"), NOW)
    assert ops(p) == [("copy", "m", "nas-flash")]
    m.copies["nas-flash"] = "verified"
    assert ops(evaluate(TIERS, [m], Trigger("assignment"), NOW)) == [("remove", "m", "mac-ssd")]


def test_a_failed_download_to_an_assigned_ready_tier_asks_for_no_copy():
    """No copy is verified anywhere: the download's own Retry finishes it. A copy that is
    queued already keeps waiting for a source (issue 191)."""
    m = art("m", 5, {"nas-flash": "partial"}, "nas-only", home="nas-flash")
    p = evaluate(TIERS, [m], Trigger("assignment"), NOW)
    assert (p.actions, p.blocked) == ([], [])
    m.pending_copies = {"nas-flash"}
    p = evaluate(TIERS, [m], Trigger("assignment"), NOW)
    assert (ops(p), blocked(p)) == ([], {("copy", "m", "nas-flash"): "no verified source"})


BOTH = {"mac-ssd": "verified", "nas-flash": "verified"}
PARTIAL = {"mac-ssd": "partial", "nas-flash": "verified"}


def test_finishing_a_partial_serving_copy_pushes_no_other_model_out():
    arts = [art("m", 40, PARTIAL), art("other", 45, BOTH, last_used=OLD)]   # 85 of 90 GB
    p = evaluate(TIERS, arts, Trigger("demand", ("m",)), NOW)
    assert ops(p) == [("copy", "m", "mac-ssd")]
    assert p.usage_after["mac-ssd"] == 85 * GB


def test_a_partial_serving_copy_still_makes_the_room_the_tier_lacks():
    arts = [art("m", 50, PARTIAL), art("other", 25, BOTH, last_used=OLD),   # 95 of 90 GB
            art("newer", 20, BOTH, last_used=NOW)]
    p = evaluate(TIERS, arts, Trigger("demand", ("m",)), NOW)
    assert ops(p) == [("remove", "other", "mac-ssd"), ("copy", "m", "mac-ssd")]


def test_a_blocked_partial_serving_copy_adds_no_pressure_of_its_own():
    """95 of 90 GB and nothing a promotion may push out: pressure needs 20 GB to get below
    low water, not the partial model's 35 GB a second time."""
    hot = {"mac-ssd": "verified", "nas-archive": "verified"}   # no ready copy to leave to
    arts = [art("m", 35, PARTIAL), art("busy", 35, BOTH, in_use=True),
            art("older", 20, hot, last_used=NOW - dt.timedelta(days=2)),
            art("newer", 5, hot, last_used=NOW)]
    roomy = [SERVING, TierSpec("nas-flash", 2, 800 * GB, 0.90, 0.80), ARCHIVE]
    p = evaluate(roomy, arts, Trigger("demand", ("m",)), NOW)
    assert ops(p) == [("copy", "older", "nas-flash")]
    assert ("copy", "m", "mac-ssd") in blocked(p)


def test_a_partial_serving_copy_with_no_room_beside_newer_models_says_so():
    """Without the reason its queued copy would be withdrawn, not wait."""
    arts = [art("new", 60, {"nas-flash": "verified"}, last_used=NOW),
            art("m", 35, {"nas-archive": "verified"}, last_used=OLD),   # not pushed out: no
            art("busy", 20, BOTH, in_use=True)]                         # ready copy to leave to
    for state in ("missing", "partial"):
        arts[1].copies["mac-ssd"] = state
        p = evaluate(TIERS, arts, Trigger("demand", ("new", "m")), NOW)
        assert blocked(p)[("copy", "m", "mac-ssd")].endswith(
            "beside the models used more recently: new"), state


@pytest.mark.parametrize("elsewhere", ["partial", "transferring"])
def test_a_partial_serving_copy_that_cannot_be_finished_holds_no_room(elsewhere):
    """No verified source, or a transfer under way: the next model gets the room, as when
    nothing of the first were on the tier."""
    arts = [art("m", 50, {"mac-ssd": "partial", "nas-flash": elsewhere}, last_used=NOW),
            art("next", 50, {"nas-flash": "verified"}, last_used=OLD)]
    big = TierSpec("nas-flash", 2, 800 * GB, 0.90, 0.80)
    p = evaluate([SERVING, big, ARCHIVE], arts, Trigger("demand", ("m", "next")), NOW)
    waits = blocked(p)
    assert waits[("copy", "m", "mac-ssd")] in (
        "no verified source copy on a colder tier", "a copy is transferring")
    # Not "beside the models used more recently: m", which cannot come.
    assert "used more recently" not in waits[("copy", "next", "mac-ssd")]


# ------------------------------------------------------------------ with the local agent
@pytest.mark.parametrize(("source", "tier", "rule"), [("ssd", "flash", "assigned"),
                                                      ("flash", "ssd", "pinned")])
def test_retry_of_a_failed_copy_to_an_assigned_tier_ends_verified(
        local, monkeypatch, source, tier, rule):  # noqa: F811
    client, worker, root = local
    m = _add("m", on=source)
    # Room for one copy of its 2050 bytes under the high-water mark, not for two.
    r = client.patch(f"/api/tiers/{_tier_id(client, tier)}", json={"budget_gb": 0.000003})
    assert r.status_code == 200, r.text
    r = client.patch(f"/api/catalog/artifacts/{m}",
                     json={"assigned_tier_id": _tier_id(client, tier)})
    assert r.status_code == 200, r.text
    with monkeypatch.context() as broken:
        _breaks(broken, tier)
        worker.tick()
    # It waits for the user, though the disk is back, and the source copy stays.
    for _ in range(3):
        worker.tick()
    job, = client.get("/api/jobs").json()["jobs"]
    assert (job["rule"], job["state"], job["attempts"]) == (rule, "failed", 1)
    assert _copies(client, "m") == {source: "verified", tier: "partial"}

    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    worker.tick()
    done = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job["id"])
    assert (done["state"], done["attempts"]) == ("done", 2)
    assert (root / tier / "hf/org/m/model.safetensors").read_bytes() == b"w" * 2048
    # Assigned colder, the hotter copy goes once the new one is verified; hotter, it stays.
    assert _copies(client, "m") == ({"flash": "verified"} if tier == "flash" else
                                    {"flash": "verified", "ssd": "verified"})


def test_the_drive_must_still_have_room_for_the_whole_copy(local, monkeypatch):  # noqa: F811
    """The budget counts the partial copy once; the disk holds the staged copy beside it."""
    client, worker, _ = local
    m = _add("m")
    client.patch(f"/api/catalog/artifacts/{m}",
                 json={"assigned_tier_id": _tier_id(client, "ssd")})
    with monkeypatch.context() as broken:
        _breaks(broken, "ssd")
        worker.tick()
    job, = client.get("/api/jobs").json()["jobs"]
    assert _copies(client, "m") == {"flash": "verified", "ssd": "partial"}
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(100_000, 98_000, 2_000))
    client.post(f"/api/jobs/{job['id']}/retry").raise_for_status()
    worker.tick()
    job, = client.get("/api/jobs").json()["jobs"]
    assert job["state"] == "queued" and " free and this needs " in job["detail"]


def test_a_failed_download_to_an_assigned_ready_tier_waits_for_its_own_retry(local):  # noqa: F811
    client, worker, _ = local
    m = _add("m")
    with new_session() as session:
        a = session.get(Artifact, m)
        flash = a.copies[0].tier
        a.assigned_tier = flash
        a.copies[0].state = CopyState.partial
        session.add(TransferJob(op="download", artifact=a, tier=flash, rule="download",
                                state="failed", reason="Download", detail="no network"))
        session.commit()
    worker.tick()
    out = client.get("/api/jobs").json()
    assert [(j["op"], j["state"]) for j in out["jobs"]] == [("download", "failed")]
    assert out["waiting"] == []
