"""A note on a Library model: the user's own text, set through the artifact update call."""

from __future__ import annotations

from sqlalchemy import select
from test_api import _relock
from test_downloads import REV, REV2, _start, _tiers
from test_downloads import _make as _make_download
from test_import import Q4, REPO, _import, _one, _put, _start_job_id
from test_import import _make as _make_import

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


def test_a_new_artifact_that_supersedes_nothing_starts_without_a_note(tmp_path):
    client, worker, _, _ = _make_download(tmp_path, _tiers(tmp_path))
    _start(client)
    worker.tick()
    _patch(client, _arts(client)["m-gguf-q4"], note="about Q4 only")
    # Another variant of the same repository is a new artifact, not a new revision.
    assert _start(client, variant="Q8").json()["artifact"]["note"] is None
    assert _arts(client)["m-gguf-q8"]["note"] is None
