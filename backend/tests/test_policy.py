"""Policy engine: rules and guards (docs/tiering.md; handoff acceptance checks)."""

import datetime as dt

from modelharbor.tiers.policy import ArtifactView, TierSpec, Trigger, evaluate

GB = 1_000_000_000
NOW = dt.datetime(2026, 12, 10, tzinfo=dt.UTC)
TIERS = [
    TierSpec("mac-ssd", 1, 100 * GB, 0.90, 0.75, "serving"),
    TierSpec("nas-flash", 2, 800 * GB, 0.90, 0.80),
    TierSpec("nas-archive", 3, None, role="archive"),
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


def test_in_use_and_pinned_copies_are_never_evicted():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [
        art("serving", 45, copies=hot, in_use=True),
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


def test_dependency_of_in_use_artifact_is_in_use():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [art("target", 30, "cached", copies=hot, deps=["draft"], in_use=True),
            art("draft", 1, copies=hot, last_used=NOW - dt.timedelta(days=60))]
    p = evaluate(TIERS, arts, Trigger("idle"), NOW)
    assert ops(p) == []
    assert blocked(p)[("remove", "draft", "mac-ssd")] == "in use as a dependency"
    assert blocked(p)[("remove", "target", "mac-ssd")] == "in use"


def test_in_use_does_not_block_removing_a_colder_copy():
    copies = {"mac-ssd": "verified", "nas-flash": "verified", "nas-archive": "verified"}
    arts = [art("x", 10, copies=copies, in_use=True)]
    p = evaluate(TIERS, arts, Trigger("manual", ("x",), "demote", "nas-flash"), NOW)
    assert ops(p) == [("remove", "x", "nas-flash")]


def test_protected_artifact_gets_an_archive_copy():
    p = evaluate(TIERS, [art("finetune", 8, "nas-only", protected=True)], Trigger("schedule"), NOW)
    assert ops(p) == [("copy", "finetune", "nas-archive")]
    assert p.actions[0].rule == "protected"


def test_protected_archive_copy_is_never_removed():
    copies = {"nas-flash": "verified", "nas-archive": "verified"}
    arts = [art("finetune", 8, "nas-only", copies=copies, protected=True)]
    p = evaluate(TIERS, arts, Trigger("manual", ("finetune",), "demote", "nas-archive"), NOW)
    assert ops(p) == []
    assert blocked(p)[("remove", "finetune", "nas-archive")].startswith("protected")


def test_archived_and_protected_copy_once():
    p = evaluate(TIERS, [art("x", 8, "archived", protected=True)], Trigger("schedule"), NOW)
    assert ops(p) == [("copy", "x", "nas-archive")]


def test_superseded_is_never_promoted():
    p = evaluate(TIERS, [art("m@abc12345", 10, superseded=True)],
                 Trigger("demand", ("m@abc12345",)), NOW)
    assert ops(p) == []
    assert blocked(p)[("copy", "m@abc12345", "mac-ssd")] == "superseded by a newer revision"


def test_superseded_pinned_copy_is_evictable_and_not_repromoted():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    old = art("m@abc12345", 20, "pinned", copies=hot, superseded=True, last_used=NOW)
    p = evaluate(TIERS, [old], Trigger("idle"), NOW, idle_days=14)
    assert ops(p) == []  # recently used: idle keeps it
    p = evaluate(TIERS, [old], Trigger("schedule"), NOW)
    assert ops(p) == []  # the pinned rule ignores superseded artifacts
    p = evaluate(TIERS, [old], Trigger("manual", ("m@abc12345",), "demote"), NOW)
    assert ops(p) == [("remove", "m@abc12345", "mac-ssd")]  # pinned guard does not apply


def test_superseded_in_use_is_kept():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    old = art("m@abc12345", 20, copies=hot, superseded=True, in_use=True)
    p = evaluate(TIERS, [old], Trigger("manual", ("m@abc12345",), "demote"), NOW)
    assert blocked(p)[("remove", "m@abc12345", "mac-ssd")] == "in use"


def test_fresh_promotion_is_not_idle_until_the_grace_period_passes():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    fresh = art("fresh", 10, copies=hot, hot_since=NOW - dt.timedelta(days=2))
    assert ops(evaluate(TIERS, [fresh], Trigger("schedule"), NOW, idle_days=14)) == []
    stale = art("stale", 10, copies=hot, hot_since=NOW - dt.timedelta(days=20))
    p = evaluate(TIERS, [stale], Trigger("schedule"), NOW, idle_days=14)
    assert ops(p) == [("remove", "stale", "mac-ssd")]
    assert p.actions[0].reason == "never used; on mac-ssd for 20 days"


def test_fresh_promotion_is_not_the_first_eviction_choice():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [art("fresh", 40, copies=hot, hot_since=NOW),
            art("old", 40, copies=hot, last_used=NOW - dt.timedelta(days=5)),
            art("big", 30)]
    p = evaluate(TIERS, arts, Trigger("demand", ("big",)), NOW)
    assert ("remove", "old", "mac-ssd") in ops(p) and ("remove", "fresh", "mac-ssd") not in ops(p)


def test_roles_are_explicit_not_positional():
    # Two tiers and no archive: the colder tier is not treated as an archive.
    two = [TierSpec("ssd", 1, 100 * GB, role="serving"), TierSpec("nas", 2, 800 * GB)]
    both = {"ssd": "verified", "nas": "verified"}
    arts = [art("kept", 10, "archived", copies=both, in_use=True),
            art("own", 5, "nas-only", copies={"nas": "verified"}, protected=True)]
    p = evaluate(two, arts, Trigger("schedule"), NOW)
    assert not any(a.tier == "nas" for a in p.actions)
    assert p.warnings == ["no archive tier: archived artifacts stay where they are",
                          "no archive tier: protected artifacts have no archive copy"]


def test_a_serving_tier_is_required():
    import pytest
    with pytest.raises(ValueError, match="serving tier"):
        evaluate([TierSpec("nas", 2, 800 * GB)], [], Trigger("schedule"), NOW)


def test_only_the_removals_a_promotion_itself_needs_are_tied_to_it():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [
        art("a", 30, copies=hot, last_used=NOW - dt.timedelta(days=9)),
        art("b", 30, copies=hot, last_used=NOW - dt.timedelta(days=5)),
        art("c", 35, copies=hot, last_used=NOW - dt.timedelta(days=1)),
        art("big", 40),
    ]   # 95 GB used, high water 90: the tier needs relief whether or not big is promoted
    p = evaluate(TIERS, arts, Trigger("demand", ("big",)), NOW)
    removed = {a.alias: a.enables for a in p.actions if a.op == "remove"}
    assert removed == {"a": None, "b": "big"}
    assert ("copy", "big", "mac-ssd") in ops(p)


def test_assigned_colder_keeps_hotter_copies_until_the_assigned_copy_is_verified():
    # Issue 13: copies on the serving and archive tiers only, then assigned to a ready tier.
    copies = {"mac-ssd": "verified", "nas-archive": "verified"}
    a = art("m", 10, "nas-only", copies=dict(copies), home="nas-flash")
    for kind in ("assignment", "automation", "schedule"):
        p = evaluate(TIERS, [a], Trigger(kind), NOW)
        assert ops(p) == [("copy", "m", "nas-flash")], kind

    a.copies["nas-flash"] = "transferring"
    assert evaluate(TIERS, [a], Trigger("assignment"), NOW).actions == []
    a.copies["nas-flash"] = "verified"
    assert ops(evaluate(TIERS, [a], Trigger("assignment"), NOW)) == [("remove", "m", "mac-ssd")]


def test_retiring_keeps_the_serving_copy_until_the_archive_copy_is_verified():
    copies = {"mac-ssd": "verified", "nas-flash": "verified"}
    p = evaluate(TIERS, [art("old", 10, "archived", copies=copies)], Trigger("assignment"), NOW)
    assert ops(p) == [("copy", "old", "nas-archive")]


def test_a_copy_never_reads_from_a_copy_the_same_proposal_removes():
    # An idle automatic artifact loses its serving copy and, being protected, gains an
    # archive copy in one proposal: the archive copy must come from the copy that stays.
    tiers = [TierSpec("mac-ssd", 1, 100 * GB, role="serving"),
             TierSpec("mid", 3, None), TierSpec("cold", 5, None, role="archive")]
    a = art("own", 10, copies={"mac-ssd": "verified", "mid": "verified"}, protected=True,
            last_used=NOW - dt.timedelta(days=30))
    p = evaluate(tiers, [a], Trigger("schedule"), NOW)
    removed = {(x.alias, x.tier) for x in p.actions if x.op == "remove"}
    assert removed == {("own", "mac-ssd")}
    for x in p.actions:
        assert x.op != "copy" or (x.alias, x.source_tier) not in removed
