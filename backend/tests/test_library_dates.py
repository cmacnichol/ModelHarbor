"""When a model was added to the library and last updated (issue 421)."""

import datetime as dt

import pytest
from databases import database_url
from test_api import _relock
from test_remove import _downloaded, _remove, _start
from test_remove import env as remove_env  # noqa: F401  (the fixture)

from modelharbor.catalog import library_dates
from modelharbor.catalog.models import Artifact, RevisionEvent
from modelharbor.db import init_db, new_session

LONG_AGO = dt.datetime(2026, 1, 2, 3, 4, tzinfo=dt.UTC)


def day(n: int) -> dt.datetime:
    return LONG_AGO + dt.timedelta(days=n)


# Each row: (day created, current, the days of its revision events; None: an undated one).
@pytest.mark.parametrize(("rows", "added", "updated"), [
    pytest.param([(0, True, [0])], 0, 0, id="never updated"),
    pytest.param([(0, True, [])], 0, 0, id="never updated, no events"),
    pytest.param([(0, True, [3])], 0, 0, id="locked later is not an update"),
    pytest.param([(0, False, [None]), (5, True, [5])], 0, 5, id="updated"),
    pytest.param([(0, False, []), (5, True, [])], 0, 5, id="updated before events"),
    pytest.param([(0, True, [None, 9]), (5, False, [5])], 0, 9, id="back to an older commit"),
    pytest.param([(0, True, []), (5, False, [])], 0, None, id="back, before events"),
    pytest.param([(0, True, [0]), (5, False, [])], 0, 0, id="older commit only recorded"),
])
def test_dates_from_the_catalog(tmp_path, rows, added, updated):
    init_db(database_url(tmp_path))
    with new_session() as session:
        arts = [Artifact(alias="m", repo="org/m", format="gguf", revision=str(i) * 40,
                         created=day(created)) for i, (created, _, _) in enumerate(rows)]
        current = next(a for a, (_, is_current, _) in zip(arts, rows, strict=True) if is_current)
        for a in arts:   # one current artifact per alias at every flush
            if a is not current:
                a.superseded_by = current
        session.add_all([current, *arts])
        session.flush()
        for a, (_, _, events) in zip(arts, rows, strict=True):
            for event in events:
                session.add(RevisionEvent(artifact_id=a.id,
                                          became_current=None if event is None else day(event)))
                session.flush()
        assert library_dates.of_aliases(session, ["m", "absent"]) == {
            "m": (day(added), None if updated is None else day(updated))}


def _backdate() -> None:
    """Everything in the library so far was added and became current long ago."""
    with new_session() as session:
        for a in session.query(Artifact):
            a.created = LONG_AGO
        for event in session.query(RevisionEvent):
            event.became_current = LONG_AGO
        session.commit()


def _of(client, label: str) -> tuple[str | None, str | None]:
    a = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == label)
    return a["added"], a["updated"]


def test_an_update_keeps_the_date_added(client, provisioning_repo):
    url = "/api/catalog/import/registry"
    client.post(url)
    _backdate()
    then = LONG_AGO.isoformat()
    assert _of(client, "big") == (then, then)

    _relock(provisioning_repo, "big", "d" * 40)
    client.post(url)
    added, updated = _of(client, "big")
    assert added == then and updated > then
    # The older revision is the same model: the same two dates.
    assert _of(client, "big@bbbbbbbb") == (added, updated)
    # The answer to a change of one artifact carries them too.
    current = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == "big")
    out = client.patch(f"/api/catalog/artifacts/{current['id']}", json={"note": "n"}).json()
    assert (out["added"], out["updated"]) == (added, updated)


def test_removing_and_restoring_a_model_keeps_the_date_added(remove_env):  # noqa: F811
    client, worker, _, _ = remove_env
    _downloaded(remove_env, "Q4")
    _backdate()
    then = LONG_AGO.isoformat()
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _of(client, "m-gguf-q4") == (then, then)
    assert _start(client, variant="Q4").status_code == 201
    assert _of(client, "m-gguf-q4") == (then, then)
