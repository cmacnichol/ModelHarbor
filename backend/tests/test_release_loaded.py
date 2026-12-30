"""Asking the front door to unload a model for an action the user started (issue 267).

An applied update, Remove model and retiring may have a loaded model released; nothing else
may, whatever the front door shows. Everything goes through the HTTP API with a fake source,
and through both agents: a host agent, and the service's local agent. `Berth` stands in for
the front door by its hook contract: it lists its loads in state, and releases every load of
an alias or none.
"""

from __future__ import annotations

import datetime as dt
import logging

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_apply_updates import (
    NEW,
    OLD,
    REV,
    REV2,
    Hub,
    _check,
    _copies,
    _current,
    _download,
    _install,
    _jobs,
    _served,
    _set,
)
from test_changing_files import TOKEN, FrontDoor, _vanish
from test_host_agent import _add_agent, _host, _markers, _tier_id

from modelharbor.agent import engines as engine_io
from modelharbor.agent.local import Worker, copy_dir
from modelharbor.agent.spec import JobSpec
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Artifact,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    EngineState,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import EngineConfig, Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import dispatch, release

R1, R2 = f"m@{REV}", f"m@{REV2}"
TIERS = (("ssd", "serving"), ("flash", "ready"), ("archive", "archive"))


class Berth(FrontDoor):
    """The front door's loads, and its release of them: all of an alias's, or none."""

    def __init__(self, base: str = "http://127.0.0.1:9"):
        super().__init__(base)
        self.loads: list[dict] = []
        self.workloads: list[dict] = []
        self.down = False
        self.unloaded: list[str] = []

    def load(self, alias: str = "m", revision: str = R1, **kw) -> dict:  # type: ignore[override]
        one = {"id": f"l{len(self.loads)}", "names": [alias], "alias": alias,
               "revision": revision, "engine": "omlx", "in_flight": 0, "queued": 0,
               "last_request_at": None, "resident": False, "loading": False,
               "dependencies": [], **kw}
        self.loads.append(one)
        return one

    def state(self):
        if self.down:
            return 503, {}
        return 200, {"workloads": self.workloads,
                     "loaded": [x for x in self.loads if not x["loading"]],
                     "loading": [x for x in self.loads if x["loading"]]}

    def release(self, alias):
        if alias in self.answers:
            return self.answers[alias]
        mine = [x for x in self.loads
                if alias in (x["alias"], *(d["alias"] for d in x["dependencies"]))]
        why = [f"{x['alias']} {what}" for x in mine for what, on in (
            ("is loading", x["loading"]), ("has a request in flight", x["in_flight"]),
            ("is resident", x["resident"])) if on]
        if why:
            return 409, {"state": "refused", "reason": "; ".join(why)}
        self.loads = [x for x in self.loads if x not in mine]
        self.unloaded += [x["alias"] for x in mine]
        return 200, {"state": "released"}


class World:
    def __init__(self, tmp_path, kind: str):
        self.kind, self.root = kind, tmp_path
        self.settings = Settings(database_url=database_url(tmp_path), tiers=[
            TierConfig(name=n, level=i, role=r, host="ai-01", root=str(tmp_path / n),
                       budget_gb=1) for i, (n, r) in enumerate(TIERS, start=1)])
        self.settings.llm.enabled = False
        # A released job's back-off must outlast a slow machine; run() ends it itself.
        self.settings.agents.poll_interval_s = 120
        self.hub, self.berth = Hub(), Berth()
        app = create_app(self.settings)
        app.state.hf = self.hub
        self.client = TestClient(app)
        _set(self.client, archive="off", update="off")
        self.worker = Worker(self.settings, fetch=self.hub.fetch, source=self.hub)
        self.agent = None
        if kind == "local":
            for name, _ in TIERS:
                r = self.client.patch(f"/api/tiers/{_tier_id(self.client, name)}",
                                      json={"local_agent": True})
                assert r.status_code == 200, r.text
            self.settings.engines = [EngineConfig(**self.berth.engine)]
        else:
            roots = {n: tmp_path / n for n, _ in TIERS}
            for r in roots.values():
                r.mkdir()
            _, token = _add_agent(self.client, tiers=tuple(roots))
            _markers(self.client, token, roots)
            self.agent = _host(self.client, token, roots)
            self.agent.fetch = self.hub.fetch
            self.agent.cfg.engines = [self.berth.engine]
            self.agent.hello()

    def installed(self, *tiers: str, **fields) -> int:
        """r1 of `m`, with a verified copy on each tier."""
        art = _install(self.hub, tiers or tuple(n for n, _ in TIERS), **fields)
        self.watch()
        return art

    def watch(self) -> None:
        """Read the engines, as the engine poll does."""
        if self.agent is not None:
            self.agent.poll_engines()
        else:
            self.worker._engines_read = None
            with new_session() as session:
                self.worker.watch_engines(session)

    def run(self, passes: int = 1) -> None:
        """Worker passes with the agent's work, each past the back-off of a released job."""
        for _ in range(passes):
            with new_session() as session:
                for job in session.scalars(select(TransferJob)):
                    job.not_before = None
                session.commit()
            self.watch()
            self.worker.tick()
            while self.agent is not None and self.agent.once():
                self.watch()
                self.worker.tick()

    def update(self, art: int) -> int:
        """The user clicks Update."""
        self.hub.commit(REV2)
        _check(self.client)
        r = self.client.post(f"/api/catalog/artifacts/{art}/update")
        assert r.status_code == 201, r.text
        return r.json()["artifact"]["id"]

    def remove(self, art: int):
        return self.client.post(f"/api/catalog/artifacts/{art}/remove", json={"confirm": "m"})

    def assign(self, art: int, tier: str | None) -> None:
        r = self.client.patch(f"/api/catalog/artifacts/{art}", json={
            "assigned_tier_id": tier and _tier_id(self.client, tier)})
        assert r.status_code == 200, r.text

    def start(self, action: str, art: int) -> None:
        """One of the user's three actions on `m`."""
        if action == "update":
            self.update(art)
        elif action == "remove":
            r = self.remove(art)
            assert r.status_code == 200, r.text
        else:
            self.assign(art, "archive")

    def ssd_job(self) -> dict:
        """The latest job on the serving tier."""
        return next(j for j in self.client.get("/api/jobs").json()["jobs"]
                    if j["tier"] == "ssd")

    def weights(self) -> bytes | None:
        try:
            return _served(self.root, "ssd")
        except FileNotFoundError:
            return None

    def finished(self, action: str) -> bool:
        """The action reached the serving tier."""
        return self.weights() == (NEW if action == "update" else None)


@pytest.fixture(params=["host", "local"])
def world(request, tmp_path, monkeypatch):
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    w = World(tmp_path, request.param)
    yield w
    w.berth.close()


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    w = World(tmp_path, "host")
    yield w
    w.berth.close()


ACTIONS = ["update", "remove", "retire"]


# ------------------------------------------------------------------ what the user started
@pytest.mark.parametrize("action", ACTIONS)
def test_a_loaded_model_is_released_for_an_action_the_user_started(world, action):
    """At the release its files are as they were; the change follows."""
    art = world.installed()
    world.berth.load()
    world.watch()
    seen = []
    world.berth.after_release = lambda alias: seen.append((alias, world.weights()))
    world.start(action, art)
    world.run(3)
    assert world.berth.unloaded == ["m"]
    assert seen[0] == ("m", OLD)
    assert world.finished(action)
    if action == "retire":
        assert _copies(world.client) == {"m": {"archive": "verified"}}
    elif action == "remove":
        assert _copies(world.client) == {}
    else:
        assert _copies(world.client)["m"]["ssd"] == "verified"


@pytest.mark.parametrize("action", ACTIONS)
def test_nothing_loaded_goes_ahead_after_one_release(host, action):
    art = host.installed()
    host.start(action, art)
    host.run(2)
    assert host.berth.released == ["m"] and host.berth.unloaded == []
    assert host.finished(action)


@pytest.mark.parametrize("what", ["busy", "loading"])
@pytest.mark.parametrize("action", ACTIONS)
def test_a_refusal_waits_with_the_reason_and_asks_again_on_a_later_pass(
        world, monkeypatch, action, what):
    """The last report shows an idle model; it is busy or loading by the time it is asked."""
    art = world.installed()
    load = world.berth.load()
    world.watch()
    world.start(action, art)
    ask = world.berth.release

    def taken(alias):
        if alias == "m" and world.berth.loads:
            load.update({"in_flight": 1} if what == "busy" else {"loading": True})
        return ask(alias)

    monkeypatch.setattr(world.berth, "release", taken)
    world.run()
    job = world.ssd_job()
    assert job["state"] == "queued" and world.weights() == OLD
    assert "berth does not release m: m " in job["detail"]
    assert ("in flight" if what == "busy" else "is loading") in job["detail"]
    asked = len(world.berth.released)
    assert asked == 1
    # Not in a tight loop: the job is in its back-off, and other passes leave it there.
    for _ in range(3):
        world.worker.tick()
        if world.agent is not None:
            assert world.agent.once() is False
    assert len(world.berth.released) == asked
    with new_session() as session:
        assert session.get(TransferJob, job["id"]).not_before > utcnow()

    monkeypatch.setattr(world.berth, "release", ask)
    load.update({"in_flight": 0, "loading": False})
    world.run(3)
    assert world.berth.unloaded == ["m"] and world.finished(action)


@pytest.mark.parametrize("action", ["remove", "retire"])
def test_a_refusal_for_a_resident_model_says_what_to_do(world, action):
    """The mark was set after the last report (else Remove model is refused at once)."""
    art = world.installed()
    load = world.berth.load()
    world.watch()
    world.start(action, art)
    load["resident"] = True
    if action == "remove":   # not read again before the job runs
        world.worker._engines_read = 1e18
        with new_session() as session:
            found = dispatch.claim(session, world.settings, None) if world.agent is None else None
            if found is not None:
                world.worker.agent.run_claimed(session, *found)
        if world.agent is not None:
            assert world.agent.once()
    else:
        world.run()
    job = world.ssd_job()
    assert job["state"] == "queued" and world.weights() == OLD
    assert "unload it there, or clear its resident mark" in job["detail"]
    assert "berth does not release m: m is resident" in job["detail"]
    load["resident"] = False
    world.run(3)
    assert world.finished(action)


def test_an_update_of_a_resident_or_busy_model_waits_before_anything_is_copied(world):
    """The last report shows that Berth would refuse: a copy made now would be made again
    after every refusal. The reason says what to do."""
    art = world.installed()
    load = world.berth.load(resident=True)
    world.watch()
    world.update(art)
    world.run(2)
    job = world.ssd_job()
    assert (job["state"], job["attempts"]) == ("queued", 0)
    assert job["detail"] == ("waiting: m is resident in berth: unload it there, or clear its "
                             "resident mark")
    load.update(resident=False, in_flight=1)
    world.run()
    assert world.ssd_job()["detail"] == "waiting: berth is answering requests with m"
    assert world.berth.released == [] and world.weights() == OLD
    load["in_flight"] = 0
    world.run()
    assert world.berth.unloaded == ["m"] and world.weights() == NEW


def test_remove_model_is_refused_while_the_model_is_resident(host):
    """Refused before it is marked removed, with what to do."""
    art = host.installed()
    host.berth.load(resident=True)
    host.watch()
    r = host.remove(art)
    assert r.status_code == 409
    assert "m is resident in berth: unload it there, or clear its resident mark" in r.text
    assert _current(host.client)["removed"] is None


def test_the_removal_preview_says_that_the_model_is_unloaded(host):
    art = host.installed()
    preview = f"/api/catalog/artifacts/{art}/removal"
    assert host.client.get(preview).json()["notes"] == []
    host.berth.load()
    host.watch()
    p = host.client.get(preview).json()
    assert p["allowed"] is True and len(p["notes"]) == 1
    assert "m is loaded on berth, which is asked to unload it first" in p["notes"][0]
    host.berth.workloads = [{"name": "chat", "alias": "m", "draft": None}]
    host.watch()
    p = host.client.get(preview).json()
    assert p["allowed"] is False and p["notes"] == []


# ------------------------------------------------------------------ no answer
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("answer", [None, (503, {}), (409, {"reason": "x"}), (401, {})])
def test_no_answer_to_the_release_changes_nothing(host, action, answer):
    art = host.installed()
    host.berth.load()
    host.watch()
    host.start(action, art)
    host.berth.answers["m"] = answer
    host.run(2)
    job = host.ssd_job()
    assert job["state"] == "queued" and "release" in job["detail"]
    assert host.weights() == OLD and host.berth.unloaded == []
    host.berth.answers.clear()
    host.run(3)
    assert host.finished(action)


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("when", ["before", "after the release"])
def test_a_state_that_does_not_answer_changes_nothing(world, action, when):
    art = world.installed()
    world.berth.load()
    world.watch()
    world.start(action, art)
    if when == "before":
        world.berth.down = True
    else:
        world.berth.after_release = lambda alias: setattr(world.berth, "down", True)
    world.run()
    assert world.weights() == OLD
    assert _copies(world.client)[
        "m" if action != "update" else f"m@{REV[:8]}"]["ssd"] == "verified"
    assert world.berth.released == ([] if when == "before" else ["m"])
    world.berth.down, world.berth.after_release = False, lambda alias: None
    world.run(3)
    assert world.finished(action)


# ------------------------------------------------------------------ the fresh read decides
@pytest.mark.parametrize("action", ACTIONS)
def test_a_model_loaded_again_after_the_release_stops_the_change(world, action):
    """A 200 is about that moment: the state is read again before a file is touched."""
    art = world.installed()
    world.berth.load()
    world.watch()
    world.start(action, art)
    world.berth.after_release = lambda alias: world.berth.load()
    world.run()
    assert world.weights() == OLD and world.berth.released == ["m"]
    assert world.ssd_job()["state"] == "queued"
    assert "berth has m" in world.ssd_job()["detail"]
    world.berth.after_release = lambda alias: None
    world.run(3)
    assert world.finished(action)


def test_a_model_removed_from_the_library_is_released_by_its_exact_alias_only(host):
    """Another loaded model keeps running."""
    art = host.installed()
    other = _other(host, "other")
    host.berth.load()
    host.berth.load("other", f"other@{'c' * 40}")
    host.watch()
    assert host.remove(art).status_code == 200
    host.run(3)
    assert host.berth.unloaded == ["m"] and [x["alias"] for x in host.berth.loads] == ["other"]
    with new_session() as session:
        assert session.get(Artifact, other).copies


# ------------------------------------------------------------------ workloads
@pytest.mark.parametrize("action", ["remove", "retire"])
@pytest.mark.parametrize("when", ["reported", "after the claim's report"])
def test_a_release_does_not_get_past_a_workload(world, monkeypatch, action, when):
    art = world.installed()
    world.berth.load()
    world.watch()
    workload = [{"name": "chat", "alias": "m", "draft": None}]
    if when == "reported":
        world.berth.workloads = workload
        world.watch()
        if action == "remove":
            r = world.remove(art)
            assert r.status_code == 409 and "workload chat points to m" in r.text
            return
        world.start(action, art)
        world.run(2)
        assert not [j for j in _jobs(world.client) if j[2] == "ssd"]
    else:
        world.start(action, art)
        read = engine_io.read_all

        def late(*args, counters=True, **kw):
            if not counters:   # the fresh read just before the change
                world.berth.workloads = workload
            return read(*args, counters=counters, **kw)
        monkeypatch.setattr(engine_io, "read_all", late)
        world.run()
        monkeypatch.undo()
        monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    assert world.berth.released == [] and world.weights() == OLD
    world.berth.workloads = []
    world.run(4)
    assert world.finished(action)


def test_a_workload_does_not_hold_back_an_update(world):
    art = world.installed()
    world.berth.load()
    world.berth.workloads = [{"name": "chat", "alias": "m", "draft": None}]
    world.watch()
    world.update(art)
    world.run(3)
    assert world.berth.unloaded == ["m"] and world.weights() == NEW


# ------------------------------------------------------------------ dependencies
def _other(world, alias: str, needs: int | None = None,
           kind: DependencyKind = DependencyKind.projector) -> int:
    """Another model on ssd, which needs the artifact `needs`."""
    with new_session() as session:
        art = Artifact(alias=alias, repo=f"org/{alias}", format="gguf", revision="c" * 40,
                       total_bytes=1)
        session.add(art)
        session.flush()
        for name, _ in TIERS:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            session.add(Copy(artifact=art, tier=tier, path=art.library_folder,
                             state=CopyState.verified))
        if needs is not None:
            session.add(Dependency(artifact_id=art.id, requires_id=needs, kind=kind))
        session.commit()
        return art.id


@pytest.mark.parametrize("kind", ["projector", "draft"])
@pytest.mark.parametrize("busy", [False, True])
def test_an_update_of_a_dependency_releases_the_load_that_uses_it(world, kind, busy):
    art = world.installed()
    _other(world, "big", needs=art, kind=DependencyKind(kind))
    load = world.berth.load("big", f"big@{'c' * 40}", in_flight=int(busy), dependencies=[
        {"alias": "m", "revision": R1, "role": "draft" if kind == "draft" else "mmproj"}])
    world.watch()
    world.update(art)
    world.run(3)
    if busy:
        assert world.berth.unloaded == [] and world.weights() == OLD
        load["in_flight"] = 0
        world.run(2)
    assert world.berth.unloaded == ["big"] and world.berth.released == ["m"]
    assert world.weights() == NEW


def test_removing_a_model_releases_the_load_that_holds_its_dependency_too(host):
    art = host.installed()
    dep = _other(host, "part")
    with new_session() as session:
        session.add(Dependency(artifact_id=art, requires_id=dep, kind=DependencyKind.projector))
        session.commit()
    host.berth.load(dependencies=[
        {"alias": "part", "revision": f"part@{'c' * 40}", "role": "mmproj"}])
    host.watch()
    assert host.remove(art).status_code == 200
    host.run(4)
    assert host.berth.unloaded == ["m"] and _copies(host.client) == {}


def test_a_dependency_retires_with_its_model_and_only_by_the_user(host):
    art, dep = host.installed(), _other(host, "part")
    with new_session() as session:
        session.add(Dependency(artifact_id=art, requires_id=dep, kind=DependencyKind.projector))
        session.commit()

    def by_user() -> list[bool | None]:
        with new_session() as session:
            return [session.get(Artifact, i).retired_by_user for i in (art, dep)]

    host.assign(art, "archive")
    assert by_user() == [True, True]
    host.assign(art, None)
    assert by_user() == [None, None]
    r = host.client.post("/api/moves", json={"artifact": "m", "tier": "archive", "assign": True})
    assert r.status_code == 201, r.text
    assert by_user() == [None, None]


# ------------------------------------------------------------------ what the user did not start
def _stays(world, passes: int = 3) -> None:
    """The loaded model is left alone: no release is sent, and its files stay."""
    world.run(passes)
    assert world.berth.released == [] and world.berth.unloaded == []
    assert world.weights() == OLD


def test_the_automatic_update_rule_never_unloads_a_model(world):
    """Not at its copy to the serving tier, and not after the user retries a failed job."""
    world.installed("ssd", "archive")   # so that the download replaces nothing
    world.berth.load()
    world.watch()
    world.hub.commit(REV2)
    _check(world.client)
    _set(world.client, update="auto")
    _stays(world)
    assert _current(world.client)["revision"] == REV2
    job = world.ssd_job()
    assert (job["rule"], job["state"]) == ("update-copy", "queued")
    assert "is in use" in job["detail"]
    with new_session() as session:
        session.get(TransferJob, job["id"]).state = JobState.failed
        session.commit()
    assert world.client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    _stays(world, 2)
    world.berth.loads.clear()     # Berth unloads it by itself
    world.run(2)
    assert world.weights() == NEW


def test_an_update_the_user_approved_or_downloaded_is_the_users(world):
    art = world.installed()
    world.berth.load()
    world.watch()
    world.hub.commit(REV2)
    _check(world.client)
    _set(world.client, update="propose")
    world.worker.tick()
    job = next(j for j in world.client.get("/api/jobs").json()["jobs"]
               if j["state"] == "proposed")
    assert world.berth.released == []
    assert world.client.post(f"/api/jobs/{job['id']}/approve").status_code == 200
    world.run(3)
    assert world.berth.unloaded == ["m"] and world.weights() == NEW
    assert _current(world.client)["id"] != art


@pytest.mark.parametrize("tier", ["flash", "ssd"])
def test_a_download_of_another_commit_is_the_users(host, tier):
    """Copied to the serving tier, or downloaded to it."""
    host.installed()
    host.berth.load()
    host.watch()
    host.hub.commit(REV2)
    assert _download(host.client, tier_id=_tier_id(host.client, tier)).status_code == 201
    host.run(3)
    assert host.berth.unloaded == ["m"] and host.weights() == NEW


@pytest.mark.parametrize("pinned", [False, True])
def test_a_retried_update_the_user_started_still_is(host, pinned):
    """Assigned to the serving tier the copy has the rule `pinned`: still that update."""
    art = host.installed()
    if pinned:
        host.assign(art, "ssd")
    host.berth.load(in_flight=1)
    host.watch()
    host.update(art)
    host.run(2)
    job = host.ssd_job()
    assert job["rule"] == ("pinned" if pinned else "update-copy")
    with new_session() as session:
        session.get(TransferJob, job["id"]).state = JobState.failed
        session.commit()
    assert host.client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    host.berth.loads[0]["in_flight"] = 0
    host.run(2)
    assert host.berth.unloaded == ["m"] and host.weights() == NEW


@pytest.mark.parametrize("how", ["cancelled", "taken over"])
def test_an_update_cancelled_or_taken_over_is_no_longer_the_users(host, how):
    """The user cancels its copy, or another client assigns the model: what is copied after
    that waits for the loaded model."""
    art = host.installed()
    if how == "cancelled":
        host.assign(art, "ssd")
    host.berth.load(in_flight=1)
    host.watch()
    new = host.update(art)
    host.run(2)
    if how == "cancelled":
        assert host.ssd_job()["rule"] == "pinned"
        r = host.client.post(f"/api/jobs/{host.ssd_job()['id']}/cancel")
    else:
        r = host.client.post("/api/moves", json={"artifact": "m", "tier": "ssd",
                                                 "assign": True})
    assert r.status_code in (200, 201), r.text
    with new_session() as session:
        assert session.get(Artifact, new).updated_by_user is None
    host.berth.loads[0]["in_flight"] = 0
    _stays(host)


@pytest.mark.parametrize("source", ["api", "agent", "mcp"])
def test_a_retirement_another_client_asked_for_never_unloads_a_model(host, source):
    """Whether it was approved at once or by the user."""
    host.installed()
    host.berth.load()
    host.watch()
    r = host.client.post("/api/moves", json={"artifact": "m", "tier": "archive",
                                             "assign": True, "source": source})
    assert r.status_code == 201, r.text
    if source == "mcp":
        assert r.json()["state"] == "pending"
        assert host.client.post(f"/api/moves/{r.json()['id']}/approve").status_code == 200
    assert _current(host.client)["assigned_tier"] == "archive"
    _stays(host)
    host.berth.loads.clear()
    host.run(2)
    assert host.weights() is None


def test_a_one_time_move_and_the_idle_rule_never_unload_a_model(host):
    """Neither is one of the user's three actions, approved or not."""
    host.installed()
    host.berth.load()
    host.watch()
    r = host.client.post("/api/moves", json={"artifact": "m", "tier": "flash", "source": "ui"})
    assert r.status_code == 201, r.text
    _stays(host)
    host.client.post(f"/api/moves/{r.json()['id']}/cancel")
    host.berth.loads.clear()
    host.watch()
    with new_session() as session:
        for art in session.scalars(select(Artifact)):
            art.last_used = utcnow() - dt.timedelta(days=30)
            for copy in art.copies:
                copy.verified_at = art.last_used
        session.commit()
    _set(host.client, idle="propose", idle_days=1)
    host.worker.tick()
    job = host.ssd_job()
    assert (job["rule"], job["state"]) == ("idle", "proposed")
    assert host.client.post(f"/api/jobs/{job['id']}/approve").status_code == 200
    spec = host.agent.client.claim([])["spec"]   # nothing was loaded when it was claimed
    assert spec["by_user"] is False
    host.berth.load()
    result = host.agent.run_job(JobSpec.from_dict(spec))
    assert result.status == "released" and "berth has m loaded" in result.reason
    _stays(host, 1)


@pytest.mark.parametrize("fact", ["updated_by_user", "retired_by_user"])
def test_an_action_from_before_the_record_counts_as_not_the_users(host, fact):
    """A database an older version wrote has neither mark."""
    art = host.installed()
    host.berth.load()
    host.watch()
    if fact == "updated_by_user":
        art = host.update(art)
    else:
        host.assign(art, "archive")
    with new_session() as session:
        setattr(session.get(Artifact, art), fact, None)
        session.commit()
    _stays(host)


def test_a_tier_that_becomes_the_archive_retires_nothing_by_the_user(host):
    """Only the assignment to the archive tier is the user's retirement."""
    art = host.installed()
    host.assign(art, "flash")
    with new_session() as session:
        assert session.get(Artifact, art).retired_by_user is None


# ------------------------------------------------------------------ mixed versions
def test_a_job_description_without_the_mark_never_releases_a_loaded_model(host):
    """An older service sends none: the agent does not have a loaded model released, even if
    it is told to."""
    reports = [host.berth.report(("m", R1))]
    asked = []

    def ask(_reports, released):
        asked.append(released)
        return "not yet", ["m"]

    spec = JobSpec.from_dict({"job": 1, "claim": "c", "op": "remove",
                              "dest": {"tier": "ssd", "dir": "x"}})
    assert spec.by_user is False
    reason, _ = engine_io.clear_to_change(lambda: reports, ask, [host.berth.engine],
                                          spec.by_user)
    assert reason == "berth has m loaded" and asked == [[]]
    assert host.berth.released == []


def test_an_agent_from_before_this_change_is_served_the_same_guard(host):
    """It releases what the service names and reads again; it reports no resident mark."""
    art = host.installed()
    host.berth.load()
    host.watch()
    assert host.remove(art).status_code == 200
    spec = host.agent.client.claim([])["spec"]
    ask = host.agent.client.serving_guard

    def reports() -> list[dict]:
        out = host.agent.engine_reports()
        for m in out[0]["models"]:
            del m["resident"]
        return out

    reason, names = ask(spec["job"], spec["claim"], reports(), [])
    assert names == ["m"] and reason
    # Told it was released while the model is still loaded: no go-ahead.
    assert ask(spec["job"], spec["claim"], reports(), ["m"]) == ("berth has m loaded", [])
    host.berth.release("m")
    assert ask(spec["job"], spec["claim"], reports(), ["m"]) == (None, [])


def test_a_claim_that_has_ended_names_nothing_to_release(host):
    """The user's action was cancelled, or its agent vanished: nothing is unloaded for it."""
    art = host.installed()
    host.berth.load()
    host.watch()
    assert host.remove(art).status_code == 200
    spec = host.agent.client.claim([])["spec"]
    reports = host.agent.engine_reports()
    _vanish("lease", host.client, host.agent, host.settings)
    with new_session() as session:
        job = session.get(TransferJob, spec["job"])
        assert dispatch.go_ahead(session, job, spec["claim"], reports) == (
            "the job was cancelled, or its claim has ended", [])


# ------------------------------------------------------------------ an engine behind Berth
@pytest.mark.parametrize("action", ACTIONS)
def test_an_engine_behind_the_front_door_reports_the_same_load(host, monkeypatch, action):
    """The engine names the folder only. While the update's copy runs, the older and the newer
    revision both have a record there: only the older one has files to load."""
    engine_io._load_adapters()

    def omlx(_engine, _roots, _http):
        return {"capabilities": {}, "models": [
            {"model": "m-GGUF", "tier": "ssd", "dir": "hf/org/m-GGUF", "loaded": True}
            for x in host.berth.loads if x["alias"] == "m"]}

    monkeypatch.setitem(engine_io.ADAPTERS, "omlx", omlx)
    host.agent.cfg.engines = [host.berth.engine, {
        "name": "omlx", "type": "omlx", "url": "http://127.0.0.1:9", "front_door": "berth"}]
    host.agent.hello()
    art = host.installed()
    host.berth.load()
    host.watch()
    fetch, copying = engine_io.read_all, []

    def polled(*args, counters=True, **kw):
        if not counters:      # the engine poll goes on while the job runs
            host.agent.poll_engines()
            with new_session() as session:
                copying.append([r.artifact_id for r in session.scalars(select(EngineState))])
        return fetch(*args, counters=counters, **kw)

    monkeypatch.setattr(engine_io, "read_all", polled)
    host.start(action, art)
    host.run(3)
    assert copying[0] == [art, art]
    assert host.berth.unloaded == ["m"] and host.finished(action)


def test_an_engine_that_has_it_past_the_front_door_holds_it(host, monkeypatch):
    engine_io._load_adapters()
    monkeypatch.setitem(engine_io.ADAPTERS, "omlx", lambda *_: {"capabilities": {}, "models": [
        {"model": "m-GGUF", "tier": "ssd", "dir": "hf/org/m-GGUF", "loaded": True}]})
    host.agent.cfg.engines = [host.berth.engine, {
        "name": "omlx", "type": "omlx", "url": "http://127.0.0.1:9"}]
    host.agent.hello()
    art = host.installed()
    host.berth.load()
    host.watch()
    assert host.remove(art).status_code == 409
    host.assign(art, "archive")
    _stays(host, 2)


def test_an_update_never_unloads_another_model_that_shares_a_file(host):
    """Only the model the user acted on is unloaded for it."""
    art = host.installed()
    with new_session() as session:
        mine = session.get(Artifact, art)
        other = Artifact(alias="twin", repo=mine.repo, format="gguf", quantization="Q8",
                         revision=REV, total_bytes=1)
        from modelharbor.catalog.models import ArtifactFile
        f = next(f for f in mine.files if f.path == "m-Q4.gguf")
        other.files.append(ArtifactFile(path=f.path, size=f.size, sha256=f.sha256))
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(Copy(artifact=other, tier=ssd, path=mine.library_folder,
                         state=CopyState.verified))
        session.commit()
    host.berth.load()
    host.berth.load("twin", f"twin@{REV}")
    host.watch()
    host.update(art)
    _stays(host, 2)
    assert "twin" in host.ssd_job()["detail"]
    host.berth.loads.pop()
    host.run(2)
    assert host.berth.unloaded == ["m"] and host.weights() == NEW


# ------------------------------------------------------------------ what is logged
def test_neither_the_token_nor_an_answer_is_logged(world, caplog):
    art = world.installed()
    world.berth.load()
    world.watch()
    assert world.remove(art).status_code == 200
    secret = "words only the front door said"
    with caplog.at_level(logging.DEBUG):
        world.berth.answers["m"] = (409, {"state": "refused", "reason": secret})
        world.run()
        assert secret in world.ssd_job()["detail"]
        world.berth.answers["m"] = (500, {"error": secret})
        world.run()
    assert world.berth.released == ["m", "m"]
    text = caplog.text + "".join(str(r.__dict__) for r in caplog.records)
    assert secret not in text and TOKEN not in text


def test_a_long_reason_keeps_what_the_user_can_do(host):
    art = host.installed()
    load = host.berth.load()
    host.watch()
    assert host.remove(art).status_code == 200
    load["resident"] = True
    host.berth.answers["m"] = (409, {"state": "refused", "reason": "r\n" * 2000})
    host.agent.once()
    detail = host.ssd_job()["detail"]
    assert "clear its resident mark" in detail and "\n" not in detail and len(detail) <= 320


# ------------------------------------------------------------------ the recorded facts
def test_what_counts_as_the_users_action():
    from modelharbor.catalog.models import TierRole

    def job(op, rule, tier_role=None, **facts):
        superseded = facts.pop("superseded", False)
        art = Artifact(alias="m", repo="org/m", **facts)
        art.superseded_by_id = 2 if superseded else None
        if tier_role:
            art.assigned_tier = Tier(name="t", role=tier_role)
        return release.by_user(TransferJob(op=op, rule=rule, artifact=art))

    archive = TierRole.archive
    gone, retired = {"removed_at": utcnow()}, {"retired_by_user": True}
    assert job("remove", "remove-model", **gone)
    assert not job("remove", "remove-model")
    assert not job("remove", "idle", **gone)
    assert job("remove", "retire", archive, **retired)
    assert job("remove", "policy", archive, **retired)
    assert not job("remove", "policy", TierRole.ready, **retired)
    assert not job("remove", "retire", archive)
    assert not job("remove", "retire", archive, superseded=True, **retired)
    for rule in ("idle", "pressure", "request", "assigned"):
        assert not job("remove", rule, archive, **retired)
    updated = {"updated_by_user": True}
    for op, rule in (("download", "update"), ("download", "download"),
                     ("copy", "update-copy"), ("copy", "pinned")):
        assert job(op, rule, **updated)
        assert not job(op, rule)
        assert not job(op, rule, superseded=True, **updated)
        assert not job(op, rule, **updated, **gone)
    for op, rule in (("copy", "demand"), ("copy", "request"), ("copy", "archive"),
                     ("copy", "download"), ("copy", "assigned"), ("import", "import"),
                     ("download", "redownload"), ("download", "download-request")):
        assert not job(op, rule, **updated)


def test_files_are_where_the_helpers_look(host):
    art = host.installed()
    with new_session() as session:
        a = session.get(Artifact, art)
        assert (copy_dir(a.copies[0].tier, a) / "m-Q4.gguf").is_file()
