"""A note on a Library model: the user's own text, set through the artifact update call."""

from __future__ import annotations

import json

import httpx
from sqlalchemy import select
from test_api import _relock
from test_downloads import REV, REV2, _start, _tiers
from test_downloads import _make as _make_download
from test_import import Q4, REPO, _import, _one, _put, _start_job_id
from test_import import _make as _make_import
from test_llm import client_replying

from modelharbor.catalog.models import NOTE_MAX, Artifact
from modelharbor.db import new_session


def _arts(client) -> dict[str, dict]:
    return {a["label"]: a for a in client.get("/api/catalog/artifacts").json()}


def _patch(client, art: dict, **body):
    return client.patch(f"/api/catalog/artifacts/{art['id']}", json=body)


def test_a_note_is_set_read_changed_and_cleared(client):
    client.post("/api/catalog/import/registry")
    big = _arts(client)["big"]
    assert big["note"] is None

    r = _patch(client, big, note="  Best for long context.\nSlow to load.  ")
    assert r.status_code == 200 and r.json()["note"] == "Best for long context.\nSlow to load."
    assert _arts(client)["big"]["note"] == "Best for long context.\nSlow to load."
    assert _arts(client)["big-draft"]["note"] is None

    assert _patch(client, big, note="Changed.").json()["note"] == "Changed."
    for empty in ("", "  \n\t ", None):
        _patch(client, big, note="again")
        assert _patch(client, big, note=empty).json()["note"] is None
    assert _arts(client)["big"]["note"] is None


def test_a_note_over_the_limit_is_refused_and_the_old_one_kept(client):
    client.post("/api/catalog/import/registry")
    big = _arts(client)["big"]
    assert _patch(client, big, note="x" * NOTE_MAX).status_code == 200
    r = _patch(client, big, note="x" * (NOTE_MAX + 1))
    assert r.status_code == 422
    assert r.json()["detail"] == (
        f"a note is at most {NOTE_MAX} characters; this one has {NOTE_MAX + 1}")
    assert _arts(client)["big"]["note"] == "x" * NOTE_MAX


def test_a_note_changes_no_assignment_and_queues_nothing(client):
    client.post("/api/catalog/import/registry")
    before = _arts(client)["big"]
    jobs = client.get("/api/jobs").json()
    after = _patch(client, before, note="hello").json()
    assert (after["assigned_tier"], after["protected"]) == (
        before["assigned_tier"], before["protected"])
    assert client.get("/api/jobs").json() == jobs
    # ...and an assignment or protected change leaves the note alone.
    assert _patch(client, before, protected=True).json()["note"] == "hello"
    assert _patch(client, before, assigned_tier_id=None).json()["note"] == "hello"


def test_a_note_is_stored_as_the_text_it_is(client):
    client.post("/api/catalog/import/registry")
    text = "<b>bold</b> **stars** [link](http://example.lan) & 'quotes'"
    assert _patch(client, _arts(client)["big"], note=text).json()["note"] == text


def test_a_superseded_artifacts_note_is_read_only(client):
    client.post("/api/catalog/import/registry")
    with new_session() as session:
        from modelharbor.catalog.importer import supersede
        old = session.scalars(select(Artifact).where(Artifact.alias == "big")).one()
        old.user_note = "about the old revision"
        new = supersede(session, old)
        new.revision = "d" * 40
        session.commit()
    old = _arts(client)["big@bbbbbbbb"]
    assert old["note"] == "about the old revision"
    r = _patch(client, old, note="edited")
    assert r.status_code == 409 and "superseded" in r.json()["detail"]
    assert _arts(client)["big@bbbbbbbb"]["note"] == "about the old revision"


# ------------------------------------------------------------------ carried to a newer revision
def _note_follows_the_alias(client, alias: str, old_label: str) -> None:
    """After the alias moved: both revisions show the note, only the current one is
    editable, and editing it leaves the superseded artifact's note as it was."""
    arts = _arts(client)
    assert arts[alias]["note"] == "keep this" and not arts[alias]["superseded"]
    assert arts[old_label]["note"] == "keep this" and arts[old_label]["superseded"]
    assert _patch(client, arts[old_label], note="edited").status_code == 409
    assert _patch(client, arts[alias], note="newer only").json()["note"] == "newer only"
    assert _arts(client)[old_label]["note"] == "keep this"


def test_a_download_of_a_newer_revision_carries_the_note(tmp_path):
    client, worker, hub, _ = _make_download(tmp_path, _tiers(tmp_path))
    _start(client)
    worker.tick()
    _patch(client, _arts(client)["m-gguf-q4"], note="keep this")
    hub.revision = REV2
    assert _start(client).status_code == 201
    _note_follows_the_alias(client, "m-gguf-q4", f"m-gguf-q4@{REV[:8]}")


def test_a_registry_import_that_supersedes_carries_the_note(client, provisioning_repo):
    client.post("/api/catalog/import/registry")
    _patch(client, _arts(client)["big"], note="keep this")
    _relock(provisioning_repo, "big", "d" * 40)
    assert client.post("/api/catalog/import/registry").json()["superseded"] == [
        "big: bbbbbbbb -> dddddddd"]
    _note_follows_the_alias(client, "big", "big@bbbbbbbb")


def test_an_import_of_a_newer_commit_found_on_a_tier_carries_the_note(tmp_path):
    client, worker, hub, root = _make_import(tmp_path)
    _start(client)
    client.post(f"/api/jobs/{_start_job_id(client)}/cancel")
    _patch(client, _arts(client)["m-gguf-q4"], note="keep this")
    new = Q4 | {"m-Q4.gguf": b"n" * 1000}
    hub.history, hub.at, hub.revision = [REV2, REV], {REV: dict(hub.content)}, REV2
    hub.content = hub.content | new
    _put(root, "flash", f"hf/{REPO}", new)
    f = _one(client, worker)
    assert _import(client, f["id"]).json()["artifact"]["revision"] == REV2
    _note_follows_the_alias(client, "m-gguf-q4", f"m-gguf-q4@{REV[:8]}")


# ------------------------------------------------------------------ the assistant reads notes
BIG_REPO = "mlx-community/Big-4bit"
PROPOSAL = {"trigger": {"kind": "schedule"},
            "actions": [{"op": "copy", "alias": "big", "tier": "mac-ssd", "reason": "pinned"}],
            "blocked": [], "warnings": []}


def _assistant(client, reply: str) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    client.app.state.llm = client_replying(reply, seen)
    return seen


def _user_prompt(request: httpx.Request) -> str:
    return json.loads(request.content)["messages"][1]["content"]


def _set_assistant_notes(client, on: bool) -> None:
    body = client.get("/api/settings").json()["mcp_assistant"] | {"assistant_notes": on}
    assert client.put("/api/settings/mcp-assistant", json=body).status_code == 200


def _with_notes(client) -> None:
    client.post("/api/catalog/import/registry")
    arts = _arts(client)
    _patch(client, arts["big"], note="Loads slowly; Q4 is enough.")
    _patch(client, arts["big-draft"], note="Draft for big only.")


def test_recommend_includes_the_notes_of_that_repositorys_library_models(client):
    _with_notes(client)
    seen = _assistant(client, '{"variant":"Q4_K_M","reason":"r"}')
    assert client.post("/api/assistant/recommend", json={"repo": BIG_REPO}).status_code == 200
    prompt = _user_prompt(seen[0])
    assert "<user_notes>" in prompt and "Loads slowly; Q4 is enough." in prompt
    assert "Draft for big only." not in prompt   # another repository's model


SIBLING = "mlx-community/Big-8bit"


def _family_page(client) -> None:
    """A model page combining two quantization siblings, with a noted artifact of each."""
    from modelharbor.sources.base import ModelDetail, ModelSummary, VariantInfo
    variants = [VariantInfo(key=q, format="mlx", quantization=q, total_bytes=10, fit="fits",
                            files=[], dependencies=[], include=[], repo=r)
                for q, r in (("4bit", BIG_REPO), ("8bit", SIBLING))]
    client.app.state.hf.detail = lambda repo, rev, budget: ModelDetail(
        summary=ModelSummary(repo=BIG_REPO), revision="a" * 40, license=None,
        variants=variants, repos=[BIG_REPO, SIBLING])
    with new_session() as session:
        session.add(Artifact(alias="big-8bit", repo=SIBLING, format="mlx", quantization="8bit",
                             revision="e" * 40, user_note="8bit is worth the memory."))
        session.commit()


def test_recommend_includes_the_notes_of_a_familys_sibling_repositories(client):
    _with_notes(client)
    _family_page(client)
    seen = _assistant(client, '{"variant":"x","reason":"r"}')
    assert client.post("/api/assistant/recommend", json={"repo": BIG_REPO}).status_code == 200
    prompt = _user_prompt(seen[0])
    data = json.loads(prompt.split("<user_notes>")[1].split("</user_notes>")[0])
    assert {"alias": "big-8bit", "repo": SIBLING, "quantization": "8bit",
            "note": "8bit is worth the memory."} in data
    assert {(d["alias"], d["repo"]) for d in data} == {("big", BIG_REPO),
                                                        ("big-8bit", SIBLING)}

    _set_assistant_notes(client, False)
    client.post("/api/assistant/recommend", json={"repo": BIG_REPO})
    assert "user_notes" not in _user_prompt(seen[-1])
    assert "worth the memory" not in _user_prompt(seen[-1])


def test_explain_includes_the_notes_of_the_models_in_the_proposal(client):
    _with_notes(client)
    seen = _assistant(client, '{"explanation":"e"}')
    assert client.post("/api/assistant/explain", json={"proposal": PROPOSAL}).status_code == 200
    prompt = _user_prompt(seen[0])
    assert "Loads slowly; Q4 is enough." in prompt and "Draft for big only." not in prompt


def test_the_assistant_gets_no_notes_when_the_switch_is_off(client):
    _with_notes(client)
    _set_assistant_notes(client, False)
    seen = _assistant(client, '{"variant":"Q4_K_M","reason":"r","explanation":"e"}')
    client.post("/api/assistant/recommend", json={"repo": BIG_REPO})
    client.post("/api/assistant/explain", json={"proposal": PROPOSAL})
    assert len(seen) == 2
    for request in seen:
        prompt = _user_prompt(request)
        assert "user_notes" not in prompt and "Loads slowly" not in prompt

    _set_assistant_notes(client, True)
    client.post("/api/assistant/explain", json={"proposal": PROPOSAL})
    assert "Loads slowly" in _user_prompt(seen[-1])


def test_no_assistant_output_changes_a_note(client):
    """A reply that tries to write or clear a note is display data: the note stays."""
    _with_notes(client)
    for extra in ({"note": "hacked", "user_note": None},
                  {"note": "", "alias": "big", "notes": "hacked"}):
        _assistant(client, json.dumps({"variant": "Q4_K_M", "reason": "r", **extra}))
        rec = client.post("/api/assistant/recommend", json={"repo": BIG_REPO}).json()
        _assistant(client, json.dumps({"explanation": "e", **extra}))
        exp = client.post("/api/assistant/explain", json={"proposal": PROPOSAL}).json()
        assert set(rec) == {"variant", "reason", "valid"} and set(exp) == {"explanation"}
    arts = _arts(client)
    assert arts["big"]["note"] == "Loads slowly; Q4 is enough."
    assert arts["big-draft"]["note"] == "Draft for big only."
    # The assistant has no route that writes: every one is a POST that returns a suggestion.
    from modelharbor.api.assistant import router
    assert router.routes and all(r.methods == {"POST"} for r in router.routes)


def test_a_new_artifact_that_supersedes_nothing_starts_without_a_note(tmp_path):
    client, worker, _, _ = _make_download(tmp_path, _tiers(tmp_path))
    _start(client)
    worker.tick()
    _patch(client, _arts(client)["m-gguf-q4"], note="about Q4 only")
    # Another variant of the same repository is a new artifact, not a new revision.
    assert _start(client, variant="Q8").json()["artifact"]["note"] is None
    assert _arts(client)["m-gguf-q8"]["note"] is None
