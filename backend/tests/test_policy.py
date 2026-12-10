"""Policy engine: rules and guards (docs/tiering.md; handoff acceptance checks)."""

import datetime as dt

from modelharbor.tiers.policy import ArtifactView, TierSpec, Trigger, evaluate

GB = 1_000_000_000
NOW = dt.datetime(2026, 12, 10, tzinfo=dt.UTC)
TIERS = [
    TierSpec("mac-ssd", 0, 100 * GB, 0.90, 0.75),
    TierSpec("nas-flash", 1, 800 * GB, 0.90, 0.80),
    TierSpec("nas-archive", 2, None),
]


def art(alias, gb, policy="cached", copies=None, **kw):
    if copies is None:
        copies = {"nas-flash": "verified"}
    return ArtifactView(alias, int(gb * GB), policy, copies, **kw)


def ops(p):
    return [(a.op, a.alias, a.tier) for a in p.actions]


def blocked(p):
    return {(b.op, b.alias, b.tier): b.reason for b in p.blocked}


def test_pinned_missing_is_promoted_with_its_draft():
    arts = [art("chat-large", 32, "pinned", deps=["chat-large-draft"]),
            art("chat-large-draft", 1, "pinned")]
    p = evaluate(TIERS, arts, Trigger("schedule"), NOW)
    assert ops(p) == [("copy", "chat-large-draft", "mac-ssd"), ("copy", "chat-large", "mac-ssd")]
    assert p.actions[1].source_tier == "nas-flash"


def test_demand_promotes_and_evicts_lru_cached_to_make_room():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [
        art("old", 40, copies=hot, last_used=NOW - dt.timedelta(days=5)),
        art("recent", 40, copies=hot, last_used=NOW - dt.timedelta(days=1)),
        art("big", 30),
    ]
    p = evaluate(TIERS, arts, Trigger("demand", ("big",)), NOW)
    assert ("remove", "old", "mac-ssd") in ops(p)
    assert ("remove", "recent", "mac-ssd") not in ops(p)
    assert ops(p)[-1] == ("copy", "big", "mac-ssd")
    assert p.usage_after["mac-ssd"] == 70 * GB


def test_loaded_and_pinned_copies_are_never_evicted():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [
        art("loaded", 45, copies=hot, loaded=True),
        art("pinned", 40, "pinned", copies=hot),
        art("big", 30),
    ]
    p = evaluate(TIERS, arts, Trigger("demand", ("big",)), NOW)
    assert ops(p) == []
    assert "not enough room" in blocked(p)[("copy", "big", "mac-ssd")]


def test_last_verified_copy_is_protected():
    arts = [art("only-local", 10, copies={"mac-ssd": "verified"})]
    p = evaluate(TIERS, arts, Trigger("manual", ("only-local",), "demote"), NOW)
    assert ops(p) == []
    assert blocked(p)[("remove", "only-local", "mac-ssd")].startswith("no other verified copy")


def test_partial_colder_copy_does_not_count():
    arts = [art("x", 10, copies={"mac-ssd": "verified", "nas-flash": "partial"})]
    p = evaluate(TIERS, arts, Trigger("manual", ("x",), "demote"), NOW)
    assert ops(p) == []


def test_transferring_blocks_everything():
    arts = [art("x", 10, copies={"mac-ssd": "transferring", "nas-flash": "verified"})]
    p = evaluate(TIERS, arts, Trigger("manual", ("x",), "demote"), NOW)
    assert blocked(p)[("remove", "x", "mac-ssd")] == "a copy is transferring"


def test_draft_cannot_be_removed_while_target_stays():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [art("target", 30, "pinned", copies=hot, deps=["draft"]),
            art("draft", 1, copies=hot)]
    p = evaluate(TIERS, arts, Trigger("manual", ("draft",), "demote"), NOW)
    assert "required by target" in blocked(p)[("remove", "draft", "mac-ssd")]


def test_idle_cached_is_demoted_but_recent_is_kept():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [art("stale", 10, copies=hot, last_used=NOW - dt.timedelta(days=30)),
            art("fresh", 10, copies=hot, last_used=NOW - dt.timedelta(days=2))]
    p = evaluate(TIERS, arts, Trigger("idle"), NOW, idle_days=14)
    assert ops(p) == [("remove", "stale", "mac-ssd")]


def test_nas_only_is_not_promoted_on_demand():
    p = evaluate(TIERS, [art("x", 10, "nas-only")], Trigger("demand", ("x",)), NOW)
    assert ops(p) == []
    assert blocked(p)[("copy", "x", "mac-ssd")] == "policy is nas-only"


def test_no_source_copy_blocks_promotion():
    p = evaluate(TIERS, [art("x", 10, copies={})], Trigger("demand", ("x",)), NOW)
    assert "no verified source" in blocked(p)[("copy", "x", "mac-ssd")]


def test_archive_copies_first_then_removes_after_verification():
    first = evaluate(TIERS, [art("old", 50, "archived")], Trigger("schedule"), NOW)
    assert ops(first) == [("copy", "old", "nas-archive")]

    copies = {"nas-flash": "verified", "nas-archive": "verified"}
    second = evaluate(TIERS, [art("old", 50, "archived", copies=copies)], Trigger("schedule"), NOW)
    assert ops(second) == [("remove", "old", "nas-flash")]


def test_pressure_trims_to_low_water():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [art(f"m{i}", 20, copies=hot, last_used=NOW - dt.timedelta(days=i)) for i in range(5)]
    p = evaluate(TIERS, arts, Trigger("watermark"), NOW)  # 100 GB used, high 90, low 75
    assert p.usage_after["mac-ssd"] <= 75 * GB
    assert [a.alias for a in p.actions] == ["m4", "m3"]  # least recently used first


def test_already_present_promotion_is_a_noop():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    p = evaluate(TIERS, [art("x", 10, "pinned", copies=hot)], Trigger("schedule"), NOW)
    assert ops(p) == [] and p.blocked == []
