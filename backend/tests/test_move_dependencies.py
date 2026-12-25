"""A one-time move that takes a model off the serving tier takes the dependencies nothing else
there needs along (issue 329), through the HTTP API with the local agent on temp folders."""

from __future__ import annotations

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from front_door import FrontDoor, load_elsewhere, unload_elsewhere
from sqlalchemy import select
from test_automation import _add, _copies, _jobs, _move, _set, _status

from modelharbor.agent import executor
from modelharbor.agent.local import Worker
from modelharbor.app import create_app
from modelharbor.catalog.models import Artifact, Dependency, DependencyKind, Tier
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import moves

ON_ALL = ("ssd", "flash", "archive")
OFF = {"flash": "verified", "archive": "verified"}
ALL = OFF | {"ssd": "verified"}


@pytest.fixture
def env(tmp_path):
    """A serving tier, two ready tiers and the archive, all worked by the local agent."""
    s = Settings(database_url=database_url(tmp_path), tiers=[
        TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                   local_agent=True)
        for i, (n, r) in enumerate((("ssd", "serving"), ("flash", "ready"), ("nas", "ready"),
                                    ("archive", "archive")), start=1)])
    s.llm.enabled = False
    client = TestClient(create_app(s))
    _set(client, idle="off", archive="off")
    return client, Worker(s), tmp_path


def _needs(alias: str, *deps: str, kind: DependencyKind = DependencyKind.draft) -> None:
    with new_session() as session:
        ids = dict(session.execute(select(Artifact.alias, Artifact.id)).all())
        for dep in deps:
            session.add(Dependency(artifact_id=ids[alias], requires_id=ids[dep], kind=kind))
        session.commit()


def _step(worker: Worker) -> None:
    """One pass of the service, then one job of the agent."""
    with new_session() as session:
        jobq.reconcile(session)
        claimed = worker.agent.next_job(session)
        assert claimed is not None
        worker.agent.run_claimed(session, *claimed)


def _serving_change() -> str | None:
    with new_session() as session:
        return session.scalar(select(Tier.serving_change).where(Tier.name == "ssd"))


def _seen(client, move: int) -> tuple[str, str, str | None]:
    st = _status(client, move)
    return st["state"], st["phase"], st["reason"]


CLOSES = ("approved", "queued", "in place: the request closes at the next worker pass")


def test_a_move_there_and_back_leaves_no_draft_behind(env):
    """The case of the issue. The archive copies are never touched."""
    client, worker, root = env
    for alias in ("big", "draft"):
        _add(alias, on=("flash", "archive"))
    _needs("big", "draft")
    _move(client, "big", "ssd")
    worker.tick()
    assert _copies(client, "big") == _copies(client, "draft") == ALL

    move = _move(client, "big", "flash").json()
    assert move["remove_hotter"] is True
    worker.tick()
    assert _copies(client, "big") == _copies(client, "draft") == OFF
    assert _seen(client, move["id"]) == ("done", "done", "on flash")
    assert _jobs(client)[2:] == [("remove", "big", "ssd", "request", "done"),
                                 ("remove", "draft", "ssd", "request", "done")]
    assert not any((root / "ssd").rglob("model.safetensors"))
    assert len(list((root / "archive").rglob("model.safetensors"))) == 2


def test_the_request_is_done_only_when_the_dependency_is_off_too(env):
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    move = _move(client, "big", "flash").json()["id"]
    _step(worker)
    assert (_copies(client, "big"), _copies(client, "draft")) == (OFF, ALL)
    waits = "dependency draft: waiting: the next worker pass queues its job"
    assert _seen(client, move) == ("approved", "queued", waits)

    with new_session() as session:
        jobq.reconcile(session)
    assert _seen(client, move) == ("approved", "queued", "dependency draft: queued")
    before = _serving_change()
    _step(worker)
    assert _copies(client, "draft") == OFF
    assert _serving_change() != before   # an oMLX server is due a refresh for it
    assert _seen(client, move) == CLOSES
    worker.tick()
    assert _seen(client, move) == ("done", "done", "on flash")


def test_a_shared_draft_goes_with_the_last_model_one_move_after_the_other(env):
    client, worker, _ = env
    for alias in ("one", "two", "draft"):
        _add(alias, on=ON_ALL)
    _needs("one", "draft")
    _needs("two", "draft")
    first = _move(client, "one", "flash").json()["id"]
    worker.tick()
    assert _status(client, first)["state"] == "done"   # nothing of it is left to take off
    assert _copies(client, "draft") == ALL
    second = _move(client, "two", "flash").json()["id"]
    worker.tick()
    assert _status(client, second)["state"] == "done"
    assert _copies(client, "draft") == OFF


def test_a_shared_draft_goes_with_the_last_model_when_both_move_at_once(env):
    client, worker, _ = env
    for alias in ("one", "two", "draft"):
        _add(alias, on=ON_ALL)
    _needs("one", "draft")
    _needs("two", "draft")
    asked = [_move(client, alias, "flash").json()["id"] for alias in ("one", "two")]
    _step(worker)
    assert _copies(client, "one") == OFF and _copies(client, "draft") == ALL
    worker.tick()
    assert [_status(client, m)["state"] for m in asked] == ["done", "done"]
    assert _copies(client, "two") == _copies(client, "draft") == OFF
    assert [j[1] for j in _jobs(client)] == ["one", "two", "draft"]   # one removal each


def test_a_dependency_with_an_assigned_tier_stays_and_is_not_waited_for(env):
    """The other model is assigned to the serving tier but has no copy anywhere yet, so only
    the assignment, which the draft follows, keeps the draft there."""
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    with new_session() as session:
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(Artifact(alias="pinned", repo="org/pinned", format="mlx",
                             assigned_tier=ssd))
        session.commit()
    _needs("big", "draft")
    _needs("pinned", "draft")
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert (_copies(client, "big"), _copies(client, "draft")) == (OFF, ALL)
    assert _seen(client, move) == ("done", "done", "on flash")


def test_a_dependency_only_the_archive_has_stays_and_is_not_waited_for(env):
    client, worker, _ = env
    _add("big", on=ON_ALL)
    _add("draft", on=("ssd", "archive"))
    _needs("big", "draft")
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert _copies(client, "draft") == {"ssd": "verified", "archive": "verified"}
    assert _seen(client, move) == ("done", "done", "on flash")


def test_a_loaded_dependency_waits_and_the_request_says_so(env):
    client, worker, _ = env
    _add("big", on=ON_ALL)
    draft = _add("draft", on=ON_ALL)
    _needs("big", "draft")
    load_elsewhere(draft)
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert (_copies(client, "big"), _copies(client, "draft")) == (OFF, ALL)
    assert _seen(client, move) == ("approved", "blocked", "dependency draft: in use")
    unload_elsewhere()
    worker.tick()
    assert _copies(client, "draft") == OFF
    assert _status(client, move)["state"] == "done"


def test_a_failed_removal_of_the_dependency_fails_the_request_until_it_is_retried(
        env, monkeypatch):
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    move = _move(client, "big", "flash").json()["id"]
    _step(worker)
    with monkeypatch.context() as m:
        def refuse(*_, **__):
            raise OSError("the file is open")
        m.setattr(executor, "remove_files", refuse)
        worker.tick()
    state, phase, reason = _seen(client, move)
    assert (state, phase) == ("approved", "failed")
    assert reason.startswith("dependency draft: a job failed:")
    job = client.get("/api/jobs").json()["jobs"][0]
    assert (job["artifact"], job["state"]) == ("draft", "failed")
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    worker.tick()
    assert _copies(client, "draft") == OFF
    assert _status(client, move)["state"] == "done"


def test_a_cancelled_request_takes_the_dependencys_removal_with_it(env):
    client, worker, _ = env
    for alias in ("one", "two", "draft"):
        _add(alias, on=ON_ALL)
    _needs("one", "draft")
    _needs("two", "draft")
    asked = [_move(client, alias, "flash").json()["id"] for alias in ("one", "two")]
    with new_session() as session:   # both models go before the next pass of the service
        jobq.reconcile(session)
        for _ in asked:
            worker.agent.run_claimed(session, *worker.agent.next_job(session))
        jobq.reconcile(session)
    assert _jobs(client)[2:] == [("remove", "draft", "ssd", "request", "queued")]
    client.post(f"/api/moves/{asked[0]}/cancel")
    assert _jobs(client)[2][-1] == "queued"      # the other request takes it off too
    client.post(f"/api/moves/{asked[1]}/cancel")
    assert _jobs(client)[2][-1] == "cancelled"   # at once, not at the next pass
    worker.tick()
    assert _copies(client, "draft") == ALL


def test_a_newer_request_for_another_ready_tier_still_takes_the_dependency_off(env):
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    first = _move(client, "big", "flash").json()["id"]
    _step(worker)
    with new_session() as session:
        jobq.reconcile(session)
    second = _move(client, "big", "nas").json()["id"]
    assert _status(client, first)["state"] == "cancelled"
    assert _jobs(client)[1] == ("remove", "draft", "ssd", "request", "queued")
    worker.tick()
    assert _status(client, second)["state"] == "done"
    assert _copies(client, "big") == {"nas": "verified", "archive": "verified"}
    assert _copies(client, "draft") == OFF


def test_asking_for_the_model_back_keeps_the_draft_there(env):
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    _move(client, "big", "flash")
    _step(worker)
    with new_session() as session:
        jobq.reconcile(session)
    back = _move(client, "big", "ssd").json()["id"]
    assert _jobs(client)[1] == ("remove", "draft", "ssd", "request", "cancelled")
    worker.tick()
    assert _status(client, back)["state"] == "done"
    assert _copies(client, "big") == _copies(client, "draft") == ALL
    assert _jobs(client)[2:] == [("copy", "big", "ssd", "request", "done")]


def test_what_a_dependency_needs_goes_too_before_the_request_ends(env):
    client, worker, _ = env
    for alias in ("big", "draft", "tokenizer"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    _needs("draft", "tokenizer", kind=DependencyKind.tokenizer)
    move = _move(client, "big", "flash").json()["id"]
    _step(worker)
    _step(worker)
    assert (_copies(client, "draft"), _copies(client, "tokenizer")) == (OFF, ALL)
    assert _status(client, move)["state"] == "approved"
    worker.tick()
    assert _copies(client, "tokenizer") == OFF
    assert _status(client, move)["state"] == "done"


def test_a_request_ends_when_there_is_no_serving_tier_any_more(env):
    client, worker, _ = env
    _add("big", on=ON_ALL)
    draft = _add("draft", on=ON_ALL)
    _needs("big", "draft")
    load_elsewhere(draft)
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert _status(client, move)["phase"] == "blocked"
    ssd = next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == "ssd")
    assert client.patch(f"/api/tiers/{ssd}", json={"role": "ready"}).status_code == 200
    worker.tick()
    assert _status(client, move)["state"] == "done"


def test_a_recently_used_model_does_not_keep_its_draft_there(env):
    """With its defaults the demand rule proposes the model again at once. A proposal is not
    a model on the serving tier: the draft goes and the request ends."""
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    client.post("/api/usage", json={"artifact": "big"})
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert _copies(client, "big") == _copies(client, "draft") == OFF
    assert _status(client, move)["state"] == "done"
    assert {j[3:] for j in _jobs(client) if j[0] == "copy"} <= {("demand", "proposed")}


def test_a_model_the_front_door_brings_back_meanwhile_stays_and_ends_the_request(env):
    """The move took the model off, its draft is still loaded, and the front door asks for
    the model again: the open request must not take it off a second time."""
    client, worker, _ = env
    big, draft = _add("big", on=ON_ALL), _add("draft", on=ON_ALL)
    _needs("big", "draft")
    load_elsewhere(draft)
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert _status(client, move)["phase"] == "blocked"
    with new_session() as session:   # what prepare does (api/agent.py, `_prepare_move`)
        moves.request_move(session, big, "ssd", "front_door", members=[draft])
    unload_elsewhere()
    worker.tick()
    worker.tick()
    assert _copies(client, "big") == _copies(client, "draft") == ALL
    assert _seen(client, move) == ("done", "done", "on flash")


def test_a_model_a_rule_brings_back_meanwhile_stays_and_ends_the_request(env):
    """The same with the demand rule on automatic, which makes no request of its own: the
    model is back before the request sees it."""
    client, worker, _ = env
    _add("big", on=ON_ALL)
    draft = _add("draft", on=ON_ALL)
    _needs("big", "draft")
    load_elsewhere(draft)
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert _status(client, move)["phase"] == "blocked"
    _set(client, demand="auto")
    client.post("/api/usage", json={"artifact": "big"})
    worker.tick()
    assert _copies(client, "big") == ALL
    unload_elsewhere()
    worker.tick()
    assert _copies(client, "big") == _copies(client, "draft") == ALL
    assert _seen(client, move) == ("done", "done", "on flash")


def test_a_newer_request_made_before_the_model_is_off_still_takes_it_off(env):
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    _move(client, "big", "flash")
    second = _move(client, "big", "nas").json()["id"]
    worker.tick()
    assert _status(client, second)["state"] == "done"
    assert _copies(client, "big") == {"nas": "verified", "archive": "verified"}
    assert _copies(client, "draft") == OFF


def test_a_move_between_ready_tiers_leaves_the_dependency_on_the_serving_tier(env):
    client, worker, _ = env
    _add("big", on=("flash", "archive"))
    _add("draft", on=ON_ALL)
    _needs("big", "draft")
    move = _move(client, "big", "nas").json()["id"]
    worker.tick()
    assert _status(client, move)["state"] == "done"
    assert _copies(client, "draft") == ALL


def test_a_draft_the_front_door_still_uses_waits(env, monkeypatch):
    """The removal is checked against the front door's own report, as any removal there."""
    client, worker, _ = env
    for alias in ("big", "draft"):
        _add(alias, on=ON_ALL)
    _needs("big", "draft")
    door = FrontDoor(monkeypatch, worker)
    door.report(loaded=(("draft", "a" * 40),))
    move = _move(client, "big", "flash").json()["id"]
    worker.tick()
    assert _seen(client, move) == ("approved", "blocked", "dependency draft: in use")
    door.report()
    worker.tick()
    assert _status(client, move)["state"] == "done"
    assert _copies(client, "draft") == OFF
