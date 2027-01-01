"""Split builds and the front door (issue 378): a model whose companion table is a file of its
own is offered, in the role `ple`, only to a front door that says it knows that role. Through
the service and the agent's listener, in the records only. The listings are real ones, read
2027-01-01."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from test_ready import (  # noqa: F401  (fixtures)
    _add,
    _auth,
    _files,
    _front_door,
    _link,
    _moves,
    _shown,
    draft_pair,
    env,
)

from modelharbor.agent.client import ServiceClient
from modelharbor.agent.listener import ReadyListener
from modelharbor.catalog.models import Agent, DependencyKind
from modelharbor.catalog.serving import BASE_ROLES, ROLES, known_roles
from modelharbor.db import new_session
from modelharbor.sources.variants import RepoFile, group_variants

NEW = "model,mmproj,draft,ple"
# ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF, 5b8788d1
RCO = [*(f"Qwen4-35B-A3B-GSQ-RCO-{q}-00001-of-00002.gguf" for q in (
    "IQ2_S", "IQ3_S", "IQ3_XXS", "Q2_K_XL", "Q3_K", "Q3_K_XL", "Q3_K_XXS", "Q4_K_S")),
    "mmproj-Qwen4-35B-A3B-BF16.gguf",
    "ngram/Qwen4-35B-A3B-ngram-BF16.gguf", "ngram/Qwen4-35B-A3B-ngram-Q8_0.gguf"]
# WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Split-GGUF, 5177991f
CHISELED = [*(f"Qwen4-35B-A3B-Chiseled-{q}-main.gguf" for q in (
    "IQ4_XS", "Q3_K_M", "Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0", "RCO-Imatrix-2.75bpw",
    "RCO-Imatrix-3.0bpw", "RCO-Imatrix-3.5bpw", "RCO-Imatrix-4.0bpw", "RCO-Imatrix-4.5bpw")),
    *(f"engram/Qwen4-35B-A3B-Chiseled-engram-{q}.gguf" for q in (
        "BF16", "IQ4_NL", "Q4_0", "Q5_0", "Q5_1", "Q8_0"))]
# WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Strata, 89e2322c
TRUNK, PLE = "Qwen4-35B-A3B-Chiseled-Q4_K_M-trunk40.gguf", "Qwen4-35B-A3B-Chiseled-PLE-FP8.gguf"

MAIN, TABLE, PROJECTOR = RCO[7], RCO[10], RCO[8]
SPLIT = (MAIN, TABLE, PROJECTOR)


def _ask(client, token, roles=None) -> dict[str, dict]:
    r = client.get("/api/agent/serving/inventory", headers=_auth(token),
                   params=None if roles is None else {"roles": roles})
    assert r.status_code == 200, r.text
    models = r.json()["models"]
    for m in models:   # one role without a path, and Berth drops the whole answer
        if m["on_serving_tier"]:
            assert set(m["files"]) == {"model"} | {d["role"] for d in m["dependencies"]}
            assert all(m["files"].values())
    return {m["alias"]: m for m in models}


def _prepare(client, token, alias, roles=None, draft=None):
    return client.post("/api/agent/serving/prepare", headers=_auth(token),
                       params=None if roles is None else {"roles": roles},
                       json={"alias": alias, "draft": draft, "request_id": "smoke"})


@pytest.mark.parametrize("text, known", [
    (None, BASE_ROLES), ("", BASE_ROLES), (",", BASE_ROLES), ("nope", BASE_ROLES),
    ("PLE", BASE_ROLES), ("model,mmproj,draft", BASE_ROLES),
    (NEW, BASE_ROLES | {"ple"}), ("ple, draft,nope,mmproj,model", BASE_ROLES | {"ple"}),
    (NEW + ",codec,voice", ROLES),
    ("model,ple", {"model", "ple"}),
])
def test_left_out_means_the_first_three_roles_and_unknown_words_are_ignored(text, known):
    assert known_roles(text) == known


@pytest.mark.parametrize("on", [("ssd",), ("flash",)])
@pytest.mark.parametrize("roles", [None, "", "model,mmproj,draft", "model,mmproj,draft,codec",
                                   "model,mmproj,draft,table", "simple,people"])
def test_a_front_door_that_does_not_know_the_role_is_not_offered_a_split_build(
        env, on, roles):  # noqa: F811
    client, _, token, _ = env
    _files(_add("split", on=on), *SPLIT, format="gguf")
    _files(_add("plain", on=on), "m-Q8_0.gguf", format="gguf")
    _ask(client, token, NEW)   # what it said before, or another one does, counts for nothing
    assert set(_ask(client, token, roles)) == {"plain"}
    refused = _prepare(client, token, "split", roles)
    assert refused.status_code == 409
    assert refused.json() == {"state": "refused", "reason": (
        f"split is served with the companion table {TABLE}, and the front door has not said "
        "that it knows the role ple")}
    assert _moves() == []   # before any copy


def test_one_that_knows_it_gets_the_table_with_its_path_and_size(env):  # noqa: F811
    client, _, token, _ = env
    _files(_add("split", on=("ssd",)), *SPLIT, format="gguf")
    listed = _ask(client, token, NEW)["split"]
    revision = f"split@{'a' * 40}"
    files = {"model": f"ssd/hf/org/split/{MAIN}", "mmproj": f"ssd/hf/org/split/{PROJECTOR}",
             "ple": f"ssd/hf/org/split/{TABLE}"}
    assert listed["on_serving_tier"] is True and listed["files"] == files
    assert listed["bytes"] == 2048 - 20      # each file once
    assert listed["dependencies"] == [
        {"alias": "split", "revision": revision, "bytes": 10, "role": "mmproj"},
        {"alias": "split", "revision": revision, "bytes": 10, "role": "ple"}]
    assert "llama-server" in listed["engines"] and listed["drafts"] == []
    ready = _prepare(client, token, "split", NEW)
    assert ready.status_code == 200
    assert ready.json()["files"] == files
    assert ready.json()["revisions"] == dict.fromkeys(files, revision)
    assert _moves() == []


def test_prepare_copies_a_split_build_for_one_that_knows_it(env):  # noqa: F811
    client, _, token, _ = env
    _files(_add("split"), *SPLIT, format="gguf")
    listed = _ask(client, token, NEW)["split"]
    assert listed["on_serving_tier"] is False and "files" not in listed
    assert [d["role"] for d in listed["dependencies"]] == ["mmproj", "ple"]
    assert _prepare(client, token, "split", NEW).status_code == 202
    assert len(_moves()) == 1


@pytest.mark.parametrize("listing, builds, tables", [(RCO, 8, 2), (CHISELED, 11, 6)])
def test_every_split_build_of_the_two_repositories_is_offered(
        env, listing, builds, tables):  # noqa: F811
    client, _, token, _ = env
    variants = group_variants("org/m", [RepoFile(p, 1) for p in listing])
    assert len(variants) == builds and {len(v.tables) for v in variants} == {tables}
    want = {}
    for n, v in enumerate(variants):
        main, table = v.files[0].path, v.tables[n % tables].path
        _files(_add(f"b{n}", on=("ssd",)), main, table, format="gguf")
        want[f"b{n}"] = {"model": f"ssd/hf/org/b{n}/{main}", "ple": f"ssd/hf/org/b{n}/{table}"}
    assert {a: m["files"] for a, m in _ask(client, token, NEW).items()} == want
    assert _ask(client, token) == {}


def test_a_model_named_as_one_without_its_table_is_offered_with_it(env):  # noqa: F811
    client, _, token, _ = env
    _files(_add("m", on=("ssd",)), "no-ple-m-Q8_0.gguf", "ple-m-F16.gguf", format="gguf")
    assert _ask(client, token) == {}
    assert _ask(client, token, NEW)["m"]["files"] == {
        "model": "ssd/hf/org/m/no-ple-m-Q8_0.gguf", "ple": "ssd/hf/org/m/ple-m-F16.gguf"}


@pytest.mark.parametrize("files, reason", [
    ([MAIN, TABLE, RCO[9]], f"m has 2 companion tables ({RCO[9]}, {TABLE}), and a split build "
     "is served with one"),
    ([TRUNK, PLE], f"m has parts of a Strata build ({PLE}, {TRUNK}): the front door cannot be "
     "told about one and its companion table"),
    ([TRUNK], f"m has parts of a Strata build ({TRUNK}): the front door cannot be told about one "
     "and its companion table"),
    # Was offered as if it were complete.
    ([MAIN], "m lacks part 2 of the 2 parts of its model, and its lock has no companion table"),
    (["no-ple-m-Q8_0.gguf"], "m is a model without its companion table, and its lock has none"),
    (["m-Q8_0-00001-of-00003.gguf", "m-Q8_0-00003-of-00003.gguf"],
     "m lacks part 2 of the 3 parts of its model"),
    (["m-Q8_0-00001-of-00003.gguf", "m-engram-Q8_0.gguf"],     # the table is one part, not two
     "m lacks part 2, 3 of the 3 parts of its model"),
    (["m-Q8_0.gguf", "m-engram-Q8_0.gguf"], "m has the companion table m-engram-Q8_0.gguf "
     "beside a complete model, and nothing says that the model needs it"),
    ([TABLE], f"m has no GGUF target in its lock, only other files (companion table: {TABLE})"),
])
def test_what_is_no_split_build_with_one_table_is_refused_whatever_is_known(
        env, files, reason):  # noqa: F811
    client, _, token, _ = env
    _front_door(client, token)
    _files(_add("m", on=("ssd",)), *files, format="gguf")
    for roles in (None, NEW):
        assert _ask(client, token, roles) == {}
        refused = _prepare(client, token, "m", roles)
        assert refused.status_code == 409 and refused.json()["reason"] == reason
        assert _shown(client)["m"] == reason
    assert _moves() == []


def test_a_split_build_or_half_a_set_is_no_draft(env, draft_pair):  # noqa: F811
    client, _, token, _ = env
    model, draft = draft_pair
    _files(model, "target-Q8_0.gguf", format="gguf")
    for files in ((MAIN, TABLE), (MAIN,)):
        _files(draft, *files, format="gguf")
        assert _ask(client, token, NEW)["target"]["drafts"] == []
        refused = _prepare(client, token, "target", NEW, "matching-draft")
        assert refused.status_code == 409 and "matching-draft" in refused.json()["reason"]
    assert _moves() == []


def test_a_projector_needs_its_role_too_and_other_dependencies_stay_listed(env):  # noqa: F811
    client, _, token, _ = env
    _files(_add("sees", on=("ssd",)), "m-Q8_0.gguf", PROJECTOR, format="gguf")
    other = _add("other", on=("ssd",))
    _link(other, _add("tok", on=("ssd",)), DependencyKind.tokenizer)
    # `tokenizer` is no role of the contract: the front door gets to see it, as before.
    assert set(_ask(client, token)) == {"sees", "other"}
    assert set(_ask(client, token, "model,ple")) == {"other"}
    assert "knows the role mmproj" in _prepare(client, token, "sees", "model").json()["reason"]


def test_the_library_says_what_the_front_door_did_not_know_when_it_last_asked(
        env):  # noqa: F811
    client, _, token, _ = env
    model = _add("split", on=("ssd",))
    _files(model, *SPLIT, format="gguf")
    assert _shown(client)["split"] is None    # no front door, so nothing to say
    _front_door(client, token)
    why = (f"split is served with the companion table {TABLE}, and the front door has not said "
           "that it knows the role ple")
    assert _shown(client)["split"] == why     # it has not asked yet
    _ask(client, token, NEW)
    assert _shown(client)["split"] is None
    _prepare(client, token, "split")          # an older one in its place
    assert _shown(client)["split"] == why
    with new_session() as session:
        assert session.scalars(select(Agent.front_door_roles)).one() == sorted(BASE_ROLES)


def test_the_agent_passes_the_roles_on_and_an_older_one_loses_them(
        env, tmp_path):  # noqa: F811
    client, _, token, sc = env
    _files(_add("split", on=("ssd",)), *SPLIT, format="gguf")

    class Older(ServiceClient):
        def serving_inventory(self, roles=None):
            return super().serving_inventory()

        def serving_prepare(self, body, roles=None):
            return super().serving_prepare(body)

    def ask(through, query):
        listener = ReadyListener(("127.0.0.1", 0), through, berth_token="test-hook",
                                 roots={"ssd": tmp_path}).start()
        try:
            base = f"http://127.0.0.1:{listener.port}"
            args = {"headers": _auth("test-hook"), "trust_env": False, "timeout": 30}
            return (httpx.get(f"{base}/v1/inventory{query}", **args),
                    httpx.post(f"{base}/v1/prepare{query}", **args,
                               json={"alias": "split", "draft": None, "request_id": "smoke"}))
        finally:
            listener.stop()

    paths = {role: str(tmp_path / "ssd" / "hf/org/split" / f)
             for role, f in (("model", MAIN), ("mmproj", PROJECTOR), ("ple", TABLE))}
    for query in (f"?roles={NEW}", "?roles=model%2Cmmproj%2Cdraft%2Cple%2Clater"):
        inventory, prepare = ask(sc, query)
        assert inventory.json()["models"][0]["files"] == paths
        assert prepare.status_code == 200 and prepare.json()["files"] == paths
    older = Older("http://testserver", token, http=client)
    for through, query in ((sc, ""), (sc, "?roles="), (sc, "?roles=model,mmproj,draft"),
                           (older, f"?roles={NEW}")):
        inventory, prepare = ask(through, query)
        assert inventory.status_code == 200 and inventory.json()["models"] == []
        assert prepare.status_code == 409 and prepare.json()["state"] == "refused"
