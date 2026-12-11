"""A note on a Library model: the user's own text, set through the artifact update call."""

from __future__ import annotations

from sqlalchemy import select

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
