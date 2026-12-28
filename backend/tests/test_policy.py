"""Policy engine: rules and guards (docs/tiering.md; handoff acceptance checks)."""

import datetime as dt

import pytest

from modelharbor.tiers.policy import (
    TRANSFERRING,
    ArtifactView,
    Blocked,
    DependencyWait,
    Move,
    MoveStatus,
    TierSpec,
    Trigger,
    blocked_step,
    evaluate,
    job_step,
    move_status,
)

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
    p = evaluate(TIERS, arts, Trigger("assignment"), NOW)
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
    assert first.actions[0].rule == "retire"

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
    hot = {"mac-ssd": "verified", "nas-flash": "verified", "nas-archive": "verified"}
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


def test_an_archive_copy_is_never_removed_on_request():
    copies = {"nas-flash": "verified", "nas-archive": "verified"}
    arts = [art("finetune", 8, "nas-only", copies=copies, protected=True),
            art("plain", 8, copies=dict(copies))]
    p = evaluate(TIERS, arts, Trigger("manual", ("finetune", "plain"), "demote", "nas-archive"),
                 NOW)
    assert ops(p) == []
    assert blocked(p)[("remove", "plain", "nas-archive")] == \
        "an archive copy is removed only with its model"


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
    hot = {"mac-ssd": "verified", "nas-flash": "verified", "nas-archive": "verified"}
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
    assert p.warnings == ["no archive tier: archived artifacts stay where they are"]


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


# ------------------------------------------------------------------ ADR 0004: the archive
# keeps a copy of every artifact (issue 34)
ARCHIVE_RULE = Trigger("automation", rules=frozenset({"archive"}))
HOT = {"mac-ssd": "verified"}
ARCHIVED = {"nas-flash": "verified", "nas-archive": "verified"}
NO_ARCHIVE = [TierSpec("mac-ssd", 1, 100 * GB, 0.90, 0.75, "serving"),
              TierSpec("nas-flash", 2, 800 * GB, 0.90, 0.80)]


def test_the_archive_rule_copies_the_hardest_to_replace_first():
    arts = [art("big", 30), art("small", 5),
            art("served-big", 20, copies=dict(HOT), hot_since=NOW),
            art("served-small", 10, copies=dict(HOT), hot_since=NOW),
            art("local/conv", 40, local=True),
            art("tuned", 50, protected=True),
            art("draft", 1)]
    p = evaluate(TIERS, arts, ARCHIVE_RULE, NOW)
    assert [(a.alias, a.rule) for a in p.actions] == [
        ("local/conv", "archive"), ("tuned", "archive"),
        ("served-small", "archive"), ("served-big", "archive"),
        ("draft", "archive"), ("small", "archive"), ("big", "archive")]
    assert all(a.tier == "nas-archive" for a in p.actions)
    served = next(a for a in p.actions if a.alias == "served-small")
    assert served.source_tier == "mac-ssd" and served.reason == "its only copy is on mac-ssd"


def test_the_archive_rule_skips_what_it_must_not_or_cannot_copy():
    arts = [art("done", 5, copies=dict(ARCHIVED)),
            art("old@abc12345", 5, superseded=True),
            art("gone", 5, removed=True),
            art("nothing-yet", 5, copies={"nas-flash": "transferring"}),
            art("no-copy", 5, copies={}),
            art("on-its-way", 5, copies={"nas-flash": "verified", "nas-archive": "transferring"}),
            art("wanted", 5)]
    p = evaluate(TIERS, arts, ARCHIVE_RULE, NOW)
    # The removed artifact's copy goes (rule remove-model); nothing copies it to the archive.
    assert ops(p) == [("remove", "gone", "nas-flash"), ("copy", "wanted", "nas-archive")]
    assert p.blocked == []


PARTIAL = {"nas-flash": "verified", "nas-archive": "partial"}


def test_a_partial_archive_copy_is_wanted_again_by_every_rule_that_makes_one():
    """Issue 331: only a verified copy on the archive counts, so a copy that stopped part way
    is made again. A failed one waits for Retry all the same (jobs.reconcile)."""
    for rule, a, trigger in (
            ("archive", art("m", 5, copies=dict(PARTIAL)), ARCHIVE_RULE),
            ("retire", art("m", 5, "archived", copies=dict(PARTIAL)), Trigger("assignment")),
            ("download", art("m", 5, copies=dict(PARTIAL), archive_approved=True),
             Trigger("assignment")),
            ("update-copy", _updated(copies=dict(PARTIAL), older_on=["nas-archive"]),
             Trigger("automation"))):
        p = evaluate(TIERS, [a], trigger, NOW)
        # The copy alone: a retired artifact's working copies stay until it is verified.
        assert [(x.op, x.tier, x.rule) for x in p.actions] == [("copy", "nas-archive", rule)]
        assert p.actions[0].source_tier == "nas-flash"
        assert p.blocked == []
        # Nothing to copy it from, or a copy on its way: no action.
        a.copies = {"nas-archive": "partial"}
        assert evaluate(TIERS, [a], trigger, NOW).actions == [], rule
        a.copies = {"nas-flash": "verified", "nas-archive": "transferring"}
        assert evaluate(TIERS, [a], trigger, NOW).actions == [], rule


def test_an_older_or_removed_artifacts_partial_archive_copy_is_left_alone():
    """The folder it shares holds the newer revision's files, whole or in part."""
    everything = Trigger("automation", rules=frozenset({"archive"}))
    for policy in ("cached", "archived"):
        for state in ("partial", "missing"):
            old = art("m@abc12345", 5, policy, superseded=True,
                      copies={"nas-flash": "verified", "nas-archive": state})
            p = evaluate(TIERS, [old], everything, NOW)
            assert (p.actions, p.blocked) == ([], []), (policy, state)
        gone = art("gone", 5, policy, copies=dict(PARTIAL), removed=True)
        p = evaluate(TIERS, [gone], everything, NOW)
        assert ops(p) == [("remove", "gone", "nas-flash")]


def test_a_partial_archive_copy_does_not_take_its_room_twice():
    """Its files are counted already, and the new copy replaces them (60 of 100 GB used)."""
    small = [*TIERS[:2], TierSpec("nas-archive", 3, 100 * GB, role="archive")]
    p = evaluate(small, [art("m", 60, copies=dict(PARTIAL))], ARCHIVE_RULE, NOW)
    assert ops(p) == [("copy", "m", "nas-archive")]
    assert p.usage_after["nas-archive"] == 60 * GB
    # On the disk the new files are staged beside the old ones, so the free space an agent
    # reports has to take all of them.
    full = [*TIERS[:2], TierSpec("nas-archive", 3, 100 * GB, role="archive",
                                 free_bytes=40 * GB, total_bytes=1000 * GB)]
    p = evaluate(full, [art("m", 60, copies=dict(PARTIAL))], ARCHIVE_RULE, NOW)
    assert ops(p) == []
    assert "an agent reports 40.0 GB free" in blocked(p)[("copy", "m", "nas-archive")]


def test_a_partial_ready_copy_is_made_again_to_take_a_model_off_the_serving_tier():
    a = art("m", 60, copies={"mac-ssd": "verified", "nas-flash": "partial",
                             "nas-archive": "verified"}, last_used=NOW - dt.timedelta(days=30))
    tiers = [TIERS[0], TierSpec("nas-flash", 2, 100 * GB, 0.90, 0.80), TIERS[2]]
    p = evaluate(tiers, [a], Trigger("idle"), NOW)
    assert ops(p) == [("copy", "m", "nas-flash")]


def test_the_archive_rule_is_off_unless_switched_on():
    p = evaluate(TIERS, [art("m", 5)], Trigger("automation"), NOW)
    assert ops(p) == []
    assert ops(evaluate(TIERS, [art("m", 5)], Trigger("assignment"), NOW)) == []


def test_a_downloaded_artifact_gets_its_archive_copy_without_the_archive_rule():
    a = art("m", 5, archive_approved=True)
    for kind in ("assignment", "automation", "schedule"):
        p = evaluate(TIERS, [a], Trigger(kind), NOW)
        assert [(x.op, x.tier, x.rule) for x in p.actions] == \
            [("copy", "nas-archive", "download")], kind
    # Not before the download verifies, and not again once the copy is there.
    downloading = art("m", 5, copies={"nas-flash": "transferring"}, archive_approved=True)
    assert evaluate(TIERS, [downloading], Trigger("assignment"), NOW).actions == []
    assert evaluate(TIERS, [downloading], Trigger("assignment"), NOW).blocked == []
    done = art("m", 5, copies=dict(ARCHIVED), archive_approved=True)
    assert evaluate(TIERS, [done], Trigger("assignment"), NOW).actions == []


def test_retire_removes_working_copies_once_the_archive_copy_exists():
    copies = {"mac-ssd": "verified", "nas-flash": "verified", "nas-archive": "verified"}
    p = evaluate(TIERS, [art("old", 10, "archived", copies=copies)], Trigger("assignment"), NOW)
    assert sorted(ops(p)) == [("remove", "old", "mac-ssd"), ("remove", "old", "nas-flash")]
    assert {a.rule for a in p.actions} == {"retire", "policy"}


def test_retire_makes_the_archive_copy_first_when_it_is_missing():
    p = evaluate(TIERS, [art("old", 10, "archived")], Trigger("assignment"), NOW)
    assert [(a.op, a.tier, a.rule) for a in p.actions] == [("copy", "nas-archive", "retire")]


def test_idle_removes_the_serving_copy_when_a_ready_tier_has_one():
    a = art("m", 10, copies={"mac-ssd": "verified", "nas-flash": "verified"},
            last_used=NOW - dt.timedelta(days=30))
    p = evaluate(TIERS, [a], Trigger("idle"), NOW)
    assert ops(p) == [("remove", "m", "mac-ssd")]


def test_idle_copies_to_a_ready_tier_before_removing_the_serving_copy():
    # On the serving and archive tiers only: never left on the archive alone.
    a = art("m", 10, copies={"mac-ssd": "verified", "nas-archive": "verified"},
            last_used=NOW - dt.timedelta(days=30))
    p = evaluate(TIERS, [a], Trigger("idle"), NOW)
    assert [(x.op, x.tier, x.rule) for x in p.actions] == [("copy", "nas-flash", "idle")]
    assert p.actions[0].reason == "to take it off mac-ssd: unused for 30 days"
    a.copies["nas-flash"] = "verified"   # a later pass, once that copy is verified
    assert ops(evaluate(TIERS, [a], Trigger("idle"), NOW)) == [("remove", "m", "mac-ssd")]


def test_idle_takes_off_to_the_hottest_ready_tier_with_room():
    tiers = [TIERS[0], TierSpec("fast", 2, 10 * GB, 0.90, 0.80),
             TierSpec("slow", 3, 800 * GB, 0.90, 0.80), TierSpec("cold", 4, None, role="archive")]
    a = art("m", 10, copies={"mac-ssd": "verified"}, last_used=NOW - dt.timedelta(days=30))
    p = evaluate(tiers, [a], Trigger("idle"), NOW)
    assert ops(p) == [("copy", "m", "slow")]   # fast holds 9 GB under high water


def test_idle_waits_when_no_ready_tier_has_room():
    tiers = [TIERS[0], TierSpec("nas-flash", 2, 10 * GB, 0.90, 0.80), TIERS[2]]
    a = art("m", 20, copies={"mac-ssd": "verified", "nas-archive": "verified"},
            last_used=NOW - dt.timedelta(days=30))
    p = evaluate(tiers, [a], Trigger("idle"), NOW)
    assert ops(p) == []
    assert blocked(p)[("remove", "m", "mac-ssd")] == \
        "waiting: no room on a ready tier to take it off mac-ssd"


def test_idle_never_takes_off_pinned_or_in_use():
    copies = {"mac-ssd": "verified"}
    arts = [art("used", 10, copies=dict(copies), in_use=True),
            art("pin", 10, "pinned", copies=dict(copies))]
    p = evaluate(TIERS, arts, Trigger("idle"), NOW)
    assert ops(p) == []
    assert blocked(p)[("remove", "used", "mac-ssd")] == "in use"


def test_pressure_takes_lru_off_to_a_ready_tier_first():
    # 100 GB on the serving tier (high 90, low 75): two LRU models leave.
    arts = [art(f"m{i}", 20, copies={"mac-ssd": "verified"},
                last_used=NOW - dt.timedelta(days=i)) for i in range(5)]
    arts[3].copies["nas-flash"] = "verified"
    p = evaluate(TIERS, arts, Trigger("watermark"), NOW)
    assert [(a.op, a.alias, a.tier) for a in p.actions] == [
        ("copy", "m4", "nas-flash"), ("remove", "m3", "mac-ssd")]
    assert all(a.rule == "pressure" for a in p.actions)
    assert "mac-ssd stays above its low-water mark" not in p.warnings


def test_pressure_waits_when_the_ready_tier_is_full():
    tiers = [TIERS[0], TierSpec("nas-flash", 2, 10 * GB, 0.90, 0.80), TIERS[2]]
    arts = [art(f"m{i}", 20, copies={"mac-ssd": "verified"},
                last_used=NOW - dt.timedelta(days=i)) for i in range(5)]
    p = evaluate(tiers, arts, Trigger("watermark"), NOW)
    assert ops(p) == []
    assert blocked(p)[("remove", "m4", "mac-ssd")].startswith("waiting: no room on a ready tier")
    assert "mac-ssd stays above its low-water mark" in p.warnings


def test_pressure_counts_the_promotions_planned_in_the_same_evaluation():
    # 70 GB served (high 90): a pinned 30 GB model cannot fit without taking 10 GB off.
    hot = [art(f"m{i}", 10, copies={"mac-ssd": "verified"},
               last_used=NOW - dt.timedelta(days=i)) for i in range(7)]
    pin = art("pin", 30, "pinned")
    trig = Trigger("automation", rules=frozenset({"pressure"}), evict=False)
    p = evaluate(TIERS, [*hot, pin], trig, NOW)
    assert "not enough room" in blocked(p)[("copy", "pin", "mac-ssd")]
    # 100 GB wanted: down to 75 means three models leave, least recently used first.
    assert ops(p) == [("copy", "m6", "nas-flash"), ("copy", "m5", "nas-flash"),
                      ("copy", "m4", "nas-flash")]
    # With no archive tier the serving tier is not over its mark, so pressure does nothing.
    p = evaluate(NO_ARCHIVE, [*hot, pin], trig, NOW)
    assert ops(p) == []


def test_a_promotion_evicts_only_models_with_a_ready_copy():
    arts = [art("only-hot", 40, copies={"mac-ssd": "verified", "nas-archive": "verified"},
                last_used=NOW - dt.timedelta(days=9)),
            art("ready", 40, copies={"mac-ssd": "verified", "nas-flash": "verified"},
                last_used=NOW - dt.timedelta(days=1)),
            art("big", 30)]
    p = evaluate(TIERS, arts, Trigger("demand", ("big",)), NOW)
    assert ("remove", "ready", "mac-ssd") in ops(p)
    assert ("remove", "only-hot", "mac-ssd") not in ops(p)


def test_a_superseded_artifact_is_not_archived_and_leaves_as_before():
    old = art("m@abc12345", 10, copies={"mac-ssd": "verified", "nas-archive": "verified"},
              superseded=True, last_used=NOW - dt.timedelta(days=30))
    p = evaluate(TIERS, [old], Trigger("schedule"), NOW)
    assert ops(p) == [("remove", "m@abc12345", "mac-ssd")]


def test_the_archive_copy_survives_every_assignment_and_rule():
    full = {"mac-ssd": "verified", "nas-flash": "verified", "nas-archive": "verified"}
    long_ago = NOW - dt.timedelta(days=90)
    arts = [art("pin", 10, "pinned", copies=dict(full), last_used=long_ago),
            art("auto", 10, copies=dict(full), last_used=long_ago),
            art("ready", 10, "nas-only", copies=dict(full), home="nas-flash"),
            art("retired", 10, "archived", copies=dict(full)),
            art("tuned", 10, copies=dict(full), protected=True, last_used=long_ago),
            art("old@abc12345", 10, copies=dict(full), superseded=True, last_used=long_ago),
            art("filler", 80, copies={"mac-ssd": "verified", "nas-flash": "verified"})]
    names = tuple(a.alias for a in arts)
    triggers = [Trigger("assignment"), Trigger("schedule"), Trigger("watermark"),
                Trigger("idle"), Trigger("demand", names),
                Trigger("manual", names, "demote", "nas-archive"),
                Trigger("manual", names, "demote"),
                Trigger("automation", aliases=names,
                        rules=frozenset({"demand", "idle", "pressure", "archive"}))]
    for trig in triggers:
        p = evaluate(TIERS, arts, trig, NOW, idle_days=1)
        assert not [a for a in p.actions if a.op == "remove" and a.tier == "nas-archive"], trig


def test_with_no_archive_tier_nothing_changes():
    long_ago = NOW - dt.timedelta(days=30)
    arts = [art("only", 10, copies={"mac-ssd": "verified"}, last_used=long_ago),
            art("both", 10, copies={"mac-ssd": "verified", "nas-flash": "verified"},
                last_used=long_ago),
            art("tuned", 5, protected=True, archive_approved=True),
            art("conv", 5, local=True)]
    for kind in ("schedule", "automation"):
        trig = Trigger(kind, rules=frozenset({"idle", "pressure", "archive"}))
        p = evaluate(NO_ARCHIVE, arts, trig, NOW)
        assert ops(p) == [("remove", "both", "mac-ssd")], kind
        assert blocked(p) == {("remove", "only", "mac-ssd"):
                              "no other verified copy on a colder tier"}, kind
        assert p.warnings == [], kind


def test_an_archive_copy_that_does_not_fit_waits():
    tiers = [*TIERS[:2], TierSpec("nas-archive", 3, 100 * GB, 0.80, role="archive")]
    arts = [art("a", 70, copies=dict(ARCHIVED)), art("b", 40), art("c", 20)]
    p = evaluate(tiers, arts, ARCHIVE_RULE, NOW)
    assert ops(p) == [("copy", "c", "nas-archive")]
    assert blocked(p)[("copy", "b", "nas-archive")] == ("waiting: does not fit on nas-archive, "
                                                         "10.0 GB left in its budget and "
                                                         "40.0 GB needed")
    # Past its 80 GB high-water mark: warned, and nothing is removed from it.
    trig = Trigger("automation", rules=frozenset({"archive", "pressure"}))
    p = evaluate(tiers, arts, trig, NOW)
    assert any(w.startswith("nas-archive is past its high-water mark") for w in p.warnings)
    assert not [a for a in p.actions if a.op == "remove"]


def test_the_archive_takes_the_free_space_an_agent_reports_into_account():
    tiers = [*TIERS[:2], TierSpec("nas-archive", 3, None, 0.90, role="archive",
                                  free_bytes=30 * GB, total_bytes=1000 * GB)]
    p = evaluate(tiers, [art("b", 20), art("c", 15)], ARCHIVE_RULE, NOW)
    assert ops(p) == [("copy", "c", "nas-archive")]
    assert "an agent reports 15.0 GB free" in blocked(p)[("copy", "b", "nas-archive")]
    full = [*TIERS[:2], TierSpec("nas-archive", 3, None, 0.90, role="archive",
                                 free_bytes=50 * GB, total_bytes=1000 * GB)]
    p = evaluate(full, [], Trigger("watermark"), NOW)
    assert p.warnings == ["nas-archive is past its high-water mark: its disk is 95% full, as "
                          "an agent reports; nothing is removed from the archive to make room"]


# ------------------------------------------------------------------ demand with pressure
MB = 1_000_000
# Issue 158: a 1 GB serving tier, high water 90 %, low water 80 %.
SMALL_HOT = [TierSpec("mac-ssd", 1, 1 * GB, 0.90, 0.80, "serving"),
             TierSpec("nas-flash", 2, 800 * GB, 0.90, 0.80),
             TierSpec("nas-archive", 3, None, role="archive")]
BOTH = Trigger("automation", ("big", "fourth", "small-a", "small-b"),
               rules=frozenset({"demand", "pressure"}))


def _issue_158(tiers):
    """Three cached artifacts on the serving tier (800 MB and two of 40 MB), then a fourth
    of 150 MB on a ready tier, each used once, in that order."""
    on_hot = {t.name: "verified" for t in tiers}
    ready = {t.name: "verified" for t in tiers if t.role != "serving"}
    day = dt.timedelta(days=1)
    return [art("big", 0.8, copies=dict(on_hot), hot_since=NOW - 3 * day,
                last_used=NOW - 2 * day),
            art("small-a", 0.04, copies=dict(on_hot), hot_since=NOW - 3 * day,
                last_used=NOW - 2 * day + dt.timedelta(hours=1)),
            art("small-b", 0.04, copies=dict(on_hot), hot_since=NOW - 3 * day,
                last_used=NOW - 2 * day + dt.timedelta(hours=2)),
            art("fourth", 0.15, copies=dict(ready), last_used=NOW - day)]


def _settle(tiers, arts, trigger, passes=6):
    """Evaluate, run every action of the proposal, and evaluate again, as consecutive
    worker passes with both rules automatic do. Returns every action run and the proposal
    of the last pass."""
    hot = next(t.name for t in tiers if t.role == "serving")
    by_alias = {a.alias: a for a in arts}
    ran = []
    for _ in range(passes):
        p = evaluate(tiers, arts, trigger, NOW)
        if not p.actions:
            return ran, p
        for a in p.actions:
            ran.append((a.op, a.alias, a.tier))
            target = by_alias[a.alias]
            if a.op == "copy":
                target.copies[a.tier] = "verified"
                if a.tier == hot:
                    target.hot_since = NOW
            else:
                target.copies.pop(a.tier)
                if a.tier == hot:
                    target.hot_since = None
    raise AssertionError(f"no fixed point after {passes} passes: {ran}")


def test_demand_and_pressure_settle_on_the_most_recently_used_set():
    for tiers in (SMALL_HOT, SMALL_HOT[:2]):   # with and without an archive tier
        arts = _issue_158(tiers)
        ran, last = _settle(tiers, arts, BOTH)
        # The fourth artifact arrives; the big one, used least recently, makes room for it
        # and is not promoted again while nothing uses it.
        assert ran == [("remove", "big", "mac-ssd"), ("copy", "fourth", "mac-ssd")], tiers
        assert len(ran) == len(set(ran))
        assert "not enough room on mac-ssd" in blocked(last)[("copy", "big", "mac-ssd")]
        assert "fourth, small-b, small-a" in blocked(last)[("copy", "big", "mac-ssd")]
        on_hot = sorted(a.alias for a in arts if "mac-ssd" in a.copies)
        assert on_hot == ["fourth", "small-a", "small-b"]


def test_a_model_used_again_takes_the_room_back_and_the_tier_settles_again():
    arts = _issue_158(SMALL_HOT)
    _settle(SMALL_HOT, arts, BOTH)
    next(a for a in arts if a.alias == "big").last_used = NOW
    ran, _ = _settle(SMALL_HOT, arts, BOTH)
    # big (800) and fourth (150) do not fit together under 900 MB; the small ones still do.
    assert ran == [("remove", "fourth", "mac-ssd"), ("copy", "big", "mac-ssd")]
    assert sorted(a.alias for a in arts if "mac-ssd" in a.copies) == [
        "big", "small-a", "small-b"]


def test_a_model_whose_dependency_cannot_come_takes_no_room():
    # 90 bytes below high water: the newer 60-byte model needs a 10-byte draft that has no
    # verified copy anywhere, so it cannot be promoted, and the 40-byte one gets the room.
    tiers = [TierSpec("mac-ssd", 1, 100, 0.90, 0.80, "serving"),
             TierSpec("nas-flash", 2, 1000, 0.90, 0.80)]
    flash = {"nas-flash": "verified"}
    arts = [ArtifactView("newer", 60, copies=dict(flash), deps=["draft"], last_used=NOW),
            ArtifactView("draft", 10, copies={}),
            ArtifactView("older", 40, copies=dict(flash),
                         last_used=NOW - dt.timedelta(days=1))]
    trig = Trigger("automation", ("newer", "older"), rules=frozenset({"demand", "pressure"}))
    p = evaluate(tiers, arts, trig, NOW)
    assert ops(p) == [("copy", "older", "mac-ssd")]
    assert "dependency draft cannot be promoted" in blocked(p)[("copy", "newer", "mac-ssd")]


def test_pressure_makes_no_room_for_a_promotion_demand_does_not_plan():
    # small-a has no ready-tier copy, so a promotion cannot push it out: pressure would copy
    # it to a ready tier first. It does so only for a promotion that fits beside the models
    # used more recently, never for one that waits for room.
    arts = _issue_158(SMALL_HOT)
    arts[1].copies.pop("nas-flash")
    arts[0].last_used = NOW   # big is the most recent: fourth does not fit beside it
    p = evaluate(SMALL_HOT, arts, BOTH, NOW)
    assert ops(p) == []
    assert "not enough room on mac-ssd" in blocked(p)[("copy", "fourth", "mac-ssd")]


# ------------------------------------------------------------------ move state
def test_a_promotion_with_no_room_says_what_holds_the_tier():
    hot = {"mac-ssd": "verified", "nas-flash": "verified"}
    arts = [art("serving", 45, copies=hot, in_use=True),
            art("pin", 40, "pinned", copies=hot), art("big", 30)]
    p = evaluate(TIERS, arts, Trigger("demand", ("big",)), NOW)
    assert blocked(p)[("copy", "big", "mac-ssd")] == (
        "not enough room on mac-ssd below the high-water mark; nothing more can be removed: "
        "pin (pinned), serving (in use)")
    p = evaluate(TIERS, arts, Trigger("automation", ("big",), rules=frozenset({"demand"}),
                                      evict=False), NOW)
    assert "pressure rule is automatic" in blocked(p)[("copy", "big", "mac-ssd")]


# ------------------------------------------------------------------ dependencies of a moved model
ON_BOTH = {"mac-ssd": "verified", "nas-flash": "verified"}


def moved_off(arts, *moves, **kw):
    moves = moves or (Move("big", "nas-flash", True, "api", off_serving=True),)
    return evaluate(TIERS, arts, Trigger("automation", moves=moves), NOW, **kw)


def test_dependencies_leave_the_serving_tier_after_the_model_a_move_took_off():
    """Issue 329: the model first, then what it needs once its own copy there is gone, then
    the dependencies of that. The archive copies stay."""
    all_three = ON_BOTH | {"nas-archive": "verified"}
    draft = art("draft", 1, copies=dict(all_three), deps=["tokenizer"])
    tokenizer = art("tokenizer", 1, copies=all_three)
    move = Move("big", "nas-flash", True, "api", off_serving=False)
    p = moved_off([art("big", 30, copies=ON_BOTH, deps=["draft"]), draft, tokenizer], move)
    assert ops(p) == [("remove", "big", "mac-ssd")]

    big = art("big", 30, deps=["draft"])
    p = moved_off([big, draft, tokenizer], move)
    assert [(a.op, a.alias, a.tier, a.rule) for a in p.actions] == [
        ("remove", "draft", "mac-ssd", "request")]
    del draft.copies["mac-ssd"]
    p = moved_off([big, draft, tokenizer], move)
    assert ops(p) == [("remove", "tokenizer", "mac-ssd")] and p.blocked == []


def test_only_a_move_that_took_the_model_off_the_serving_tier_takes_its_dependencies():
    arts = [art("big", 30, deps=["draft"]), art("draft", 1, copies=ON_BOTH)]
    assert ops(moved_off(arts, Move("big", "nas-flash", True, "api"))) == []


def test_a_dependency_with_an_assigned_tier_stays():
    arts = [art("big", 30, deps=["draft"]), art("draft", 1, "pinned", copies=ON_BOTH)]
    p = moved_off(arts)
    assert ops(p) == [] and p.blocked == []   # not waited for either


def test_a_dependency_another_model_on_the_serving_tier_needs_stays():
    """A linked draft counts, though the serving tier's dependency guard leaves it free."""
    arts = [art("big", 30, deps=["draft"]), art("draft", 1, copies=ON_BOTH, deps=["tokenizer"]),
            art("tokenizer", 1, copies=ON_BOTH),
            art("other", 20, copies=ON_BOTH, deps=["draft"], required_deps=[])]
    p = moved_off(arts)
    assert ops(p) == [] and p.blocked == []


def test_a_dependency_stays_for_a_model_an_approved_request_brings_to_the_serving_tier():
    arts = [art("big", 30, deps=["draft"]), art("draft", 1, copies=ON_BOTH),
            art("other", 20, deps=["draft"], required_deps=[])]
    p = moved_off(arts, Move("big", "nas-flash", True, "api", off_serving=True),
                  Move("other", "mac-ssd"))
    assert ops(p) == [("copy", "other", "mac-ssd")] and p.blocked == []


def test_a_dependency_without_a_verified_copy_on_a_ready_tier_stays():
    for copies in ({"nas-archive": "verified"}, {"nas-flash": "partial"}):
        arts = [art("big", 30, deps=["draft"]),
                art("draft", 1, copies={"mac-ssd": "verified"} | copies)]
        p = moved_off(arts)
        assert ops(p) == [] and p.blocked == []


def test_the_guards_hold_a_dependency_that_should_leave():
    big, key = art("big", 30, deps=["draft"]), ("remove", "draft", "mac-ssd")
    p = moved_off([big, art("draft", 1, copies=ON_BOTH, in_use=True)])
    assert ops(p) == [] and blocked(p)[key] == "in use"
    p = moved_off([big, art("draft", 1, copies=ON_BOTH | {"mac-ssd": "transferring"})])
    assert ops(p) == [] and blocked(p)[key] == TRANSFERRING


def test_a_model_that_came_back_is_not_taken_off_again():
    arts = [art("big", 30, copies=ON_BOTH, deps=["draft"]), art("draft", 1, copies=ON_BOTH)]
    p = moved_off(arts)
    assert ops(p) == [] and p.blocked == []


def test_a_move_shows_the_step_that_most_needs_attention():
    room = MoveStatus("waiting_room", "waiting: making room on mac-ssd")
    agent = MoveStatus("waiting_agent", "waiting: no agent works on mac-ssd")
    stop = MoveStatus("blocked", "in use")
    assert move_status([room, agent]) == agent
    assert move_status([room, MoveStatus("running", None, 0.5)]) == room
    assert move_status([room, stop, MoveStatus("failed", "x")]).phase == "failed"
    assert move_status([]).phase == "queued"


def test_a_step_only_the_in_use_guard_blocks_never_hides_one_that_needs_somebody():
    """The front door waits for a move whose shown step passes, so any other block, a failure
    and an approval come first (issue 334). The kind decides, never the wording."""
    text = "waiting: the older revision on mac-ssd is in use"
    held = job_step("queued", ("in_use", text), "no agent", None, "r")
    assert held == MoveStatus("blocked", text, passes=True)
    for wait in (("guard", text), ("room", text), ("turn", text), None):
        assert not job_step("queued", wait, None, None, "r").passes
    guarded = blocked_step(Blocked("copy", "m", "mac-ssd", "request", text))
    for step in (guarded, MoveStatus("failed", "x"), MoveStatus("pending", "x")):
        assert move_status([held, step]) == step == move_status([step, held])
    for step in (MoveStatus("running"), MoveStatus("waiting_room"), MoveStatus("queued")):
        assert move_status([step, held]) == held


def test_only_queued_removals_make_a_wait_for_room():
    def phase(reason):
        return blocked_step(Blocked("copy", "m", "mac-ssd", "request", reason)).phase

    assert phase(TRANSFERRING) == "queued"   # an open transfer ends it
    assert phase("not enough room on mac-ssd") == "blocked"
    guard = ("guard", "waiting: the older revision on mac-ssd is in use")
    room = ("room", "waiting: making room on mac-ssd")
    assert job_step("queued", guard, "no agent", None, "r") == MoveStatus("blocked", guard[1])
    assert job_step("queued", room, "no agent", None, "r").phase == "waiting_agent"
    assert job_step("queued", room, None, None, "r") == MoveStatus("waiting_room", room[1])
    assert job_step("queued", ("turn", "released"), None, None, "r").phase == "queued"
    assert job_step("queued", None, None, None, "r") == MoveStatus("queued")
    assert job_step("proposed", None, None, None, "download instead").phase == "pending"
    assert job_step("running", None, None, "copying", "r", 3, 4).progress == 0.75
    assert job_step("running", None, None, None, "r", 3, 0).progress is None


# ------------------------------------------------------------------ a dependency's transfer (351)
@pytest.mark.parametrize("order", [["draft", "eyes"], ["eyes", "draft"]])
def test_a_model_waits_for_another_transfer_of_a_dependency(order):
    """The wait is a kind of its own, and nobody has to act: the model and that dependency
    are not planned until the transfer has ended."""
    def parts(archive):
        return [art("m", 10, deps=order), art("eyes", 1),
                art("draft", 1, copies={"nas-flash": "verified", "nas-archive": archive})]
    move = Trigger("automation", moves=(Move("m", "mac-ssd"),))
    p = evaluate(TIERS, parts("transferring"), move, NOW)
    wait = next(b for b in p.blocked if b.alias == "m")
    assert isinstance(wait, DependencyWait) and "transfer of draft" in wait.reason
    assert blocked_step(wait) == MoveStatus("queued", wait.reason)
    assert not {("copy", "m", "mac-ssd"), ("copy", "draft", "mac-ssd")} & set(ops(p))
    p = evaluate(TIERS, parts("verified"), move, NOW)
    assert not p.blocked and len(ops(p)) == 3


def test_a_dependencys_transfer_hides_nothing_that_needs_somebody():
    busy = {"nas-flash": "verified", "nas-archive": "transferring"}
    move = Trigger("automation", moves=(Move("m", "mac-ssd"),))
    for m, eyes, why in (
            ({"nas-flash": "verified"}, {}, "dependency eyes cannot be promoted"),
            ({}, {"nas-flash": "verified"}, "no verified source copy on a colder tier")):
        for order in (["draft", "eyes"], ["eyes", "draft"]):
            p = evaluate(TIERS, [art("m", 10, copies=m, deps=order), art("draft", 1, copies=busy),
                                 art("eyes", 1, copies=eyes)], move, NOW)
            assert blocked(p)[("copy", "m", "mac-ssd")] == why, (order, why)


# ------------------------------------------------------------------ rule 12: update copies
def _updated(**kw):
    """The new revision of `m`, verified on nas-flash; an older revision of its alias has
    verified copies on mac-ssd and nas-archive."""
    kw.setdefault("older_on", ["mac-ssd", "nas-archive"])
    return art("m", 10, copies=kw.pop("copies", {"nas-flash": "verified"}),
               update_approved=kw.pop("update_approved", True), **kw)


def test_an_approved_update_is_copied_to_every_tier_with_the_older_revision():
    for trigger in (Trigger("automation"), Trigger("schedule")):
        p = evaluate(TIERS, [_updated()], trigger, NOW)
        assert ops(p) == [("copy", "m", "mac-ssd"), ("copy", "m", "nas-archive")]
        assert {a.rule for a in p.actions} == {"update-copy"}
        assert all(a.source_tier == "nas-flash" for a in p.actions)


def test_update_copies_need_the_approval_and_a_verified_copy():
    assert ops(evaluate(TIERS, [_updated(update_approved=False)],
                        Trigger("automation"), NOW)) == []
    assert ops(evaluate(TIERS, [_updated(copies={"nas-flash": "transferring"})],
                        Trigger("automation"), NOW)) == []
    for kw in ({"removed": True}, {"superseded": True}, {"policy": "archived"}):
        p = evaluate(TIERS, [_updated(**kw)], Trigger("automation"), NOW)
        assert [a for a in p.actions if a.rule == "update-copy"] == [], kw


def test_update_copies_skip_tiers_that_have_a_copy_or_one_on_its_way():
    p = evaluate(TIERS, [_updated(copies={"nas-flash": "verified",
                                          "nas-archive": "transferring"})],
                 Trigger("automation"), NOW)
    assert ops(p) == []   # the transfer to the archive must end first
    p = evaluate(TIERS, [_updated(copies={"nas-flash": "verified", "mac-ssd": "verified"})],
                 Trigger("automation"), NOW)
    assert ops(p) == [("copy", "m", "nas-archive")]


def test_an_update_copy_waits_for_room_like_any_copy():
    p = evaluate(TIERS, [_updated(), art("big", 85, copies={"mac-ssd": "verified"})],
                 Trigger("automation"), NOW)
    assert ("copy", "m", "mac-ssd") not in ops(p)
    assert "high-water" in blocked(p)[("copy", "m", "mac-ssd")]


def test_an_update_assigned_to_a_ready_tier_is_not_copied_hotter():
    p = evaluate(TIERS, [_updated(policy="nas-only", home="nas-flash")],
                 Trigger("automation"), NOW)
    assert ops(p) == [("copy", "m", "nas-archive")]


# ------------------------------------------------------------------ rule `projector`
ON_ARCHIVE = {"mac-ssd": "verified", "nas-archive": "verified"}


def test_projector_files_the_user_gave_up_go_from_every_copy_and_the_copies_stay():
    a = art("eye", 10, copies=ON_ARCHIVE, extras={"mac-ssd": GB, "nas-archive": GB})
    for trigger in (Trigger("assignment"), Trigger("automation"), Trigger("manual")):
        p = evaluate(TIERS, [a], trigger, NOW)
        assert [(x.op, x.tier, x.bytes) for x in p.actions if x.rule == "projector"] == [
            ("trim", "mac-ssd", GB), ("trim", "nas-archive", GB)]
    assert evaluate(TIERS, [art("eye", 10, copies=ON_ARCHIVE)], Trigger("assignment"),
                    NOW).actions == []


def test_projector_files_wait_for_a_model_in_use_on_the_serving_tier_only():
    a = art("eye", 10, copies=ON_ARCHIVE, extras={"mac-ssd": GB, "nas-archive": GB}, in_use=True)
    p = evaluate(TIERS, [a], Trigger("assignment"), NOW)
    assert ops(p) == [("trim", "eye", "nas-archive")]
    assert blocked(p)[("trim", "eye", "mac-ssd")] == "in use"


def test_projector_files_stay_while_protected_or_transferring():
    a = art("eye", 10, copies=ON_ARCHIVE, extras={"mac-ssd": GB}, protected=True)
    p = evaluate(TIERS, [a], Trigger("assignment"), NOW)
    assert ops(p) == [] and "Protected" in blocked(p)[("trim", "eye", "mac-ssd")]
    a = art("eye", 10, copies=ON_ARCHIVE | {"mac-ssd": "transferring"}, extras={"mac-ssd": GB})
    p = evaluate(TIERS, [a], Trigger("assignment"), NOW)
    assert blocked(p)[("trim", "eye", "mac-ssd")] == TRANSFERRING


def test_projector_files_count_towards_the_tier_until_they_are_gone():
    a = art("eye", 10, copies=ON_ARCHIVE, extras={"mac-ssd": GB})
    assert evaluate(TIERS, [a], Trigger("assignment"), NOW).usage_before["mac-ssd"] == 11 * GB


def _leftover(newer=None, older=None, copies=None, gb=10):
    """An older revision whose only copy is on the ready tier, and the newer one (issue 353)."""
    newer = {"policy": "archived", "copies": {"nas-archive": "verified"}} | (newer or {})
    copies = copies or {"nas-flash": "verified"}
    old = art("m@abc12345", gb, copies=copies, superseded=True,
              **{"replaced_by": "m", "displaced": set(copies)} | (older or {}))
    return [art("m", gb, **newer), old]


@pytest.mark.parametrize("kind", ["assignment", "automation"])
def test_a_retired_newer_revisions_archive_copy_frees_the_older_ones_last_copy(kind):
    p = evaluate(TIERS, _leftover(), Trigger(kind), now=NOW)
    assert ops(p) == [("remove", "m@abc12345", "nas-flash")]
    assert p.actions[0].rule == "retire"


@pytest.mark.parametrize("change", [
    {"older": {"held": True}},
    {"older": {"protected": True}},
    # Imported or copied there after the newer revision took over.
    {"older": {"displaced": set()}},
    {"newer": {"copies": {"nas-archive": "partial"}}},
    {"newer": {"copies": {}}},
    # Not retired: rule 12 replaces the older copy in place.
    {"newer": {"policy": "cached"}},
    # A copy of the newer revision is on its way to that tier and replaces it there.
    {"newer": {"pending_copies": {"nas-flash"}}},
])
def test_the_older_revisions_last_copy_stays_otherwise(change):
    p = evaluate(TIERS, _leftover(**change), Trigger("automation"), now=NOW)
    assert ("remove", "m@abc12345", "nas-flash") not in ops(p)


def test_a_newer_revision_assigned_to_a_colder_tier_frees_the_hotter_older_copy():
    arts = _leftover(newer={"policy": "nas-only", "home": "nas-flash", "copies": {
        "nas-flash": "verified", "nas-archive": "verified"}}, copies={"mac-ssd": "verified"})
    p = evaluate(TIERS, arts, Trigger("automation"), now=NOW)
    assert ops(p) == [("remove", "m@abc12345", "mac-ssd")]
    assert p.actions[0].rule == "assigned"
