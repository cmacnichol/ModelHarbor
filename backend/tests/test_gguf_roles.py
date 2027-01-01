"""Which file of a GGUF artifact the front door is given as the model (issue 466), by name
alone and through the service. The listings are real ones, read 2027-01-01."""

from __future__ import annotations

import pytest
from test_ready import (  # noqa: F401  (fixtures)
    _add,
    _assign_to,
    _files,
    _front_door,
    _inventory,
    _link,
    _moves,
    _prepare,
    _shown,
    draft_pair,
    env,
)

from modelharbor.agent import scan
from modelharbor.catalog.engine_support import is_model_path
from modelharbor.catalog.models import Artifact, ArtifactFile, DependencyKind
from modelharbor.sources.gguf_roles import Role, assign, role_of
from modelharbor.sources.variants import RepoFile, group_variants

# cstr/chatterbox-turbo-GGUF, b544cf8b
CHATTERBOX = [f"chatterbox-turbo-{p}.gguf" for p in (
    "s3gen-f16-regen", "s3gen-f16", "s3gen-q4_k", "s3gen-q8_0", "t3-f16", "t3-q4_k", "t3-q8_0")]
# cstr/cosyvoice3-0.5b-2512-GGUF, aa0ea5eb
COSYVOICE = [f"cosyvoice3-{p}.gguf" for p in (
    "campplus-f16", "flow-f16", "flow-q8_0", "hift-f16", "llm-f16", "llm-q4_k", "llm-rl-f16",
    "llm-rl-q4_k", "s3tok-f16", "s3tok-q4_k", "voices")]
# cstr/snac-24khz-GGUF, 23441bac
SNAC = ["diff-harness-ref/orpheus-snac-ref.gguf", "snac-24khz.gguf"]
# WarCollarIndustries/Qwen4-35B-A3B-Chiseled-Split-GGUF, 5177991f: one build and a table
SPLIT = ["Qwen4-35B-A3B-Chiseled-Q8_0-main.gguf",
         "engram/Qwen4-35B-A3B-Chiseled-engram-Q8_0.gguf"]


def _variant(key: str, listing: list[str]) -> list[str]:
    found = {v.key: v for v in group_variants("org/m-GGUF", [RepoFile(p, 1) for p in listing])}
    return [f.path for f in found[key].files]


# ------------------------------------------------------------------ by name
@pytest.mark.parametrize("path, role", [
    ("m-Q4_K_M.gguf", Role.model),
    ("Q8_0/m-Q8_0-00002-of-00002.gguf", Role.model),
    ("config.json", None),
    ("mmproj-F16.gguf", Role.projector),
    ("engram/m-engram-Q8_0.gguf", Role.table),
    ("M-PLE-FP8.gguf", Role.table),
    ("MTP/mtp-m-Q8_0.gguf", Role.draft),
    ("dspark-m-BF16.gguf", Role.draft),
    ("m-Q8_0-mtp.gguf", Role.model),                       # a whole model with its draft inside
    ("qwen3-tts-tokenizer-12hz.gguf", Role.codec),
    ("qwen-tokenizer-12hz-Q8_0.gguf", Role.codec),
    ("codec-q4_k_m.gguf", Role.codec),
    ("dac-44khz-f16.gguf", Role.codec),
    ("snac_24khz_f16.gguf", Role.codec),
    ("cosyvoice3-voices.gguf", Role.voice),
    ("kokoro-voice-af_heart.gguf", Role.voice),
    ("abliteration-lora.gguf", Role.adapter),
    ("m-imatrix.gguf", Role.calibration),
    ("imatrix_unsloth.gguf", Role.calibration),
    ("diff-harness-ref/m-Q8_0.gguf", Role.test_dump),
    # Models whose names carry one of these words.
    ("snac-gemma-tts.Q4_K_M.gguf", Role.model),
    ("cohere-transcribe-arabic-q4_k-imatrix.gguf", Role.model),
    ("Model-RCO-Imatrix-4.5bpw.gguf", Role.model),
    ("m-lora-Q4_K_M.gguf", Role.model),
    ("qwen3-tts-12hz-1.7b-customvoice-q8_0.gguf", Role.model),
    ("voice-isolator-q8_0.gguf", Role.model),
    ("flow-7b-Q4_K_M.gguf", Role.model),
])
def test_a_name_says_what_a_file_is(path, role):
    assert role_of(path) is role


@pytest.mark.parametrize("paths, main", [
    (["m-Q8_0.gguf"], "m-Q8_0.gguf"),
    (["Q8_0/m-Q8_0-00002-of-00002.gguf", "Q8_0/m-Q8_0-00001-of-00002.gguf"],
     "Q8_0/m-Q8_0-00001-of-00002.gguf"),
    (["m-Q8_0.gguf", "a-mmproj.gguf", "config.json"], "m-Q8_0.gguf"),
    (["dflash-m-Q8_0.gguf", "m-Q8_0.gguf"], "m-Q8_0.gguf"),
    (["m-imatrix.gguf", "m-nvfp4.gguf"], "m-nvfp4.gguf"),
    (SPLIT, SPLIT[0]),
    # Nothing else there: a model can be called so, and a draft is an artifact of its own.
    (["mtp-m-Q8_0.gguf"], "mtp-m-Q8_0.gguf"),
    (["m-adapter-Q8_0.gguf"], "m-adapter-Q8_0.gguf"),
    # Never guessed.
    (["m-Q4_K_M.gguf", "m-UD-Q4_K_M.gguf"], None),
    (["m-Q8_0-00001-of-00002.gguf", "m-Q8_0-00002-of-00002.gguf", "m-Q8_0.gguf"], None),
    (["mtp-m-Q8_0.gguf", "dflash-m-Q8_0.gguf"], None),
    (["mmproj-F16.gguf"], None),
])
def test_one_file_or_numbered_set_is_the_model(paths, main):
    assert assign(paths).main == main
    assert (assign(paths).problem is None) == (main is not None)


def test_an_artifact_used_by_another_is_loaded_by_what_it_holds():
    """What a draft's or a codec's own artifact is asked for (issue 471)."""
    both = ["dflash-m-Q8_0.gguf", "m-Q8_0.gguf"]
    assert assign(both, Role.draft, dependency=True).main == both[0]
    assert assign(["small-Q8_0.gguf"], Role.draft, dependency=True).main == "small-Q8_0.gguf"
    codec = "qwen3-tts-tokenizer-12hz.gguf"
    assert assign([codec]).main is None
    assert assign([codec], dependency=True).main == codec


def test_a_test_dump_is_in_no_variant_and_no_found_model():
    variants = group_variants("cstr/snac-24khz-GGUF", [RepoFile(p, 1) for p in SNAC])
    assert [[f.path for f in v.files] for v in variants] == [["snac-24khz.gguf"]]
    found = scan.recognise([(f"hf/cstr/snac-24khz-GGUF/{p}", 1) for p in SNAC])
    assert [[f.path for f in m.files] for m in found] == [["snac-24khz.gguf"]]
    assert group_variants("org/m", [RepoFile(SNAC[0], 1)]) == []


def test_only_the_model_itself_counts_as_the_model_seen_loaded():
    art = Artifact(alias="m", repo="org/m", format="gguf")
    art.files = [ArtifactFile(path=p) for p in _variant("Q8_0", CHATTERBOX)]
    seen = [is_model_path(art, "hf/org/m", f"hf/org/m/{f.path}") for f in art.files]
    assert dict(zip((f.path for f in art.files), seen, strict=True)) == {
        CHATTERBOX[3]: False, CHATTERBOX[6]: True}


# ------------------------------------------------------------------ the front door
@pytest.mark.parametrize("files, model, mmproj", [
    (["m-Q4_K_M.gguf"], "m-Q4_K_M.gguf", None),
    (["m-Q8_0-00001-of-00002.gguf", "m-Q8_0-00002-of-00002.gguf"],
     "m-Q8_0-00001-of-00002.gguf", None),
    (["a-mmproj-F16.gguf", "m-Q4_K_M.gguf"], "m-Q4_K_M.gguf", "a-mmproj-F16.gguf"),
    (["m-Q8_0.gguf", "mtp-m-Q8_0.gguf"], "m-Q8_0.gguf", None),
    # Was the codec, which sorts first. T3 is the model.
    (_variant("Q8_0", CHATTERBOX), "chatterbox-turbo-t3-q8_0.gguf", None),
    (_variant("F16", CHATTERBOX), "chatterbox-turbo-t3-f16.gguf", None),
])
def test_a_model_known_by_its_files_is_offered(env, files, model, mmproj):  # noqa: F811
    client, _, token, sc = env
    _front_door(client, token)
    _files(_add("m", on=("ssd",)), *files, format="gguf")
    paths = {"model": f"ssd/hf/org/m/{model}"} | (
        {"mmproj": f"ssd/hf/org/m/{mmproj}"} if mmproj else {})
    listed = _inventory(sc)["m"]
    assert listed["files"] == paths and listed["drafts"] == []
    assert listed["bytes"] == (2048 if mmproj is None else 2048 - 10)
    assert _prepare(client, token, "m").json()["files"] == paths
    assert _shown(client)["m"] is None


@pytest.mark.parametrize("files, reason", [
    (_variant("F16", COSYVOICE), "m has 2 separate model files (cosyvoice3-llm-f16.gguf, "
     "cosyvoice3-llm-rl-f16.gguf), and nothing says which one is the model"),
    (_variant("Q8_0", COSYVOICE), "m has no GGUF target in its lock, only other files "
     "(codec: cosyvoice3-flow-q8_0.gguf)"),
    (_variant("unknown", COSYVOICE), "m has no GGUF target in its lock, only other files "
     "(voice file: cosyvoice3-voices.gguf)"),
    (SNAC, "m has no GGUF target in its lock, only other files "    # an entry made before
     "(test dump: diff-harness-ref/orpheus-snac-ref.gguf; codec: snac-24khz.gguf)"),
    (_variant("unknown", SNAC), "m has no GGUF target in its lock, only other files "
     "(codec: snac-24khz.gguf)"),
    (SPLIT, "m is served with the companion table engram/Qwen4-35B-A3B-Chiseled-engram-"
     "Q8_0.gguf, and the front door has not said that it knows the role ple"),
    ([f"{x}-Q8_0.gguf" for x in "abcde"], "m has 5 separate model files (a-Q8_0.gguf, "
     "b-Q8_0.gguf, c-Q8_0.gguf and 2 more), and nothing says which one is the model"),
])
def test_a_model_its_files_do_not_settle_is_not_offered_and_says_why(
        env, files, reason):  # noqa: F811
    client, _, token, sc = env
    _front_door(client, token)
    model = _add("m", on=("ssd",))
    _files(model, *files, format="gguf")
    assert _inventory(sc) == {}
    refused = _prepare(client, token, "m")
    assert refused.status_code == 409 and refused.json()["reason"] == reason
    assert _moves() == [] and _shown(client)["m"] == reason
    lock = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == "m")
    assert sorted(f["path"] for f in lock["files"]) == sorted(files)   # it keeps its files

    # Assigned elsewhere, the Library and the preview of Automatic name it too.
    _assign_to("flash", model)
    assert _shown(client)["m"].endswith(f"once this is solved too: {reason}")
    preview = client.get("/api/catalog/automatic", params={"ids": [model]}).json()
    assert preview["warnings"] == [
        f"Automatic alone does not offer m to the front door: {reason}"]


def test_the_preview_says_nothing_of_a_front_door_there_is_not(env):  # noqa: F811
    client, _, _, _ = env
    model = _add("m")
    _files(model, "a-Q8_0.gguf", "b-Q8_0.gguf", format="gguf")
    _assign_to("flash", model)
    url = "/api/catalog/automatic"
    assert client.get(url, params={"ids": [model]}).json()["warnings"] == []


def test_a_linked_draft_with_several_files_is_left_out_and_says_why(
        env, draft_pair):  # noqa: F811
    client, _, token, sc = env
    _front_door(client, token)
    model, draft = draft_pair
    _files(model, "target-Q8_0.gguf", format="gguf")
    _files(draft, "mtp-a-Q8_0.gguf", "mtp-b-Q8_0.gguf", format="gguf")
    why = ("matching-draft has 2 separate model files (mtp-a-Q8_0.gguf, mtp-b-Q8_0.gguf), and "
           "nothing says which one is the model")
    assert _inventory(sc)["target"]["drafts"] == []
    assert _shown(client) == {"target": None, "matching-draft": why}
    refused = _prepare(client, token, "target", "matching-draft")
    assert refused.status_code == 409 and why in refused.json()["reason"]
    assert _prepare(client, token, "target").status_code == 202   # the model itself is served

    _files(draft, "mtp-a-Q8_0.gguf", format="gguf")
    assert [d["alias"] for d in _inventory(sc)["target"]["drafts"]] == ["matching-draft"]


def test_a_required_part_with_several_files_is_not_guessed(env):  # noqa: F811
    client, _, token, sc = env
    model, part = _add("m", on=("ssd",)), _add("part", on=("ssd",))
    _link(model, part, DependencyKind.other)
    _files(model, "m-Q8_0.gguf", format="gguf")
    _files(part, "qwen3-tts-tokenizer-12hz.gguf", format="gguf")
    assert _inventory(sc)["m"]["files"]["other"] == (
        "ssd/hf/org/part/qwen3-tts-tokenizer-12hz.gguf")
    _files(part, "a.gguf", "b.gguf", format="gguf")
    assert _inventory(sc) == {}
    assert "part has 2 separate model files" in _prepare(client, token, "m").json()["reason"]
