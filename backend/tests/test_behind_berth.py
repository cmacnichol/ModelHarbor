"""Berth's report alone covers the engines behind it (issue 321): its request counts, the
models they have loaded that it did not load, and the engine type of its own loads.

Everything goes through both agents and the real adapters. `Door` answers by Berth's hook
contract and `OMLX` stands in for the admin API of the oMLX behind it; neither was recorded
from a live one.
"""

from __future__ import annotations

import datetime as dt
import time

import httpx
import pytest
from sqlalchemy import select
from test_apply_updates import OLD
from test_changing_files import TOKEN
from test_release_loaded import Berth, World

from modelharbor.agent import engines as engine_io
from modelharbor.agent.engines import adapters
from modelharbor.agent.read_speed import engines_hold
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    EngineEvidence,
    EngineState,
    EngineStatus,
    JobState,
    Tier,
    TransferJob,
    UsageHour,
    utcnow,
)
from modelharbor.config import EngineConfig
from modelharbor.db import new_session
from modelharbor.tiers import jobs
from modelharbor.tiers.engines import EngineReport, fresh_guard, record, requests_since
from modelharbor.tiers.state import in_use_ids

REV = "a" * 40
OMLX = "http://127.0.0.1:9"
BEHIND = {"name": "omlx", "type": "omlx", "url": OMLX, "front_door": "berth"}


class Door(Berth):
    """`Berth` with the fields a current one adds to its state; None: left out."""

    def __init__(self):
        super().__init__()
        self.since, self.counts = "2027-01-01T00:00:00Z", {}
        self.block = self.engines = None      # in place of the counts; the engines it has

    def state(self):
        status, body = super().state()
        if status != 200:
            return status, body
        if self.block != "left out":
            body["requests"] = self.block or {"since": self.since, "counts": [
                {"alias": a, "revision": f"{a}@{REV}", "count": n}
                for a, n in self.counts.items()]}
        if self.engines is not None:
            body["engines"] = self.engines
        return status, body


class Scene(World):
    def __init__(self, tmp_path, kind: str, monkeypatch):
        super().__init__(tmp_path, kind)
        self.berth.close()
        self.berth = Door()
        self.omlx_down, self.omlx_loaded, self.total, self.tokens = False, False, 0, 0
        real = adapters._get

        def get(http, url, headers=None, params=None):
            if not url.startswith(OMLX):
                return real(http, url, headers, params)
            if self.omlx_down:
                raise httpx.ReadTimeout("timed out")
            path = url.removeprefix(OMLX + "/admin/api/")
            if path == "models":
                return [{"id": "m", "loaded": self.omlx_loaded,
                         "model_path": str(tmp_path / "ssd/hf/org/m-GGUF")}]
            return {"requests": self.total, "completion_tokens": self.tokens} \
                if path == "stats" else {}

        monkeypatch.setattr(adapters, "_get", get)
        self.watches(self.berth.engine)

    def watches(self, *engines: dict) -> None:
        """The agent's list of engines, as it is after a restart."""
        adapters.reset_counters()
        if self.agent is None:
            self.settings.engines = [EngineConfig(**e) for e in engines]
        else:
            self.agent.cfg.engines = list(engines)
            self.agent.hello()

    def counted(self) -> int:
        self.watch()
        with new_session() as session:
            return sum(requests_since(session, utcnow() - dt.timedelta(days=1)).values())

    def usage(self) -> dict[str, tuple[int, int, int, bool]]:
        with new_session() as session:
            return {u.engine: (u.requests, u.tokens_out, u.seconds_loaded // 15, u.estimated)
                    for u in session.scalars(select(UsageHour).order_by(UsageHour.engine))}


@pytest.fixture(params=["host", "local"])
def scene(request, tmp_path, monkeypatch):
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    s = Scene(tmp_path, request.param, monkeypatch)
    yield s
    s.berth.close()
    adapters.reset_counters()


# ------------------------------------------------------------------ requests are counted once
def test_berths_counts_are_exact_without_a_direct_entry(scene):
    scene.installed()
    assert scene.counted() == 0
    scene.berth.load()
    scene.berth.counts["m"] = 3
    assert scene.counted() == 3
    scene.berth.loads = []
    scene.berth.counts["m"] = 5            # one came and went between two reads
    assert scene.counted() == 5
    assert scene.counted() == 5
    assert scene.usage() == {"berth": (5, 0, 1, False)}


def test_no_request_is_counted_twice_after_a_restart_or_a_lost_report(scene):
    scene.berth.counts["m"] = 40
    scene.installed()
    assert scene.counted() == 0            # the agent's first read is the starting point
    scene.berth.counts["m"] = 41
    assert scene.counted() == 1
    adapters.reset_counters()              # the agent or the service restarted
    scene.berth.counts["m"] = 43
    assert scene.counted() == 1
    scene.berth.since, scene.berth.counts["m"] = "2027-01-02T00:00:00Z", 2    # Berth did
    assert scene.counted() == 3
    scene.berth.down = True
    assert scene.counted() == 3
    scene.berth.down, scene.berth.counts["m"] = False, 4
    assert scene.counted() == 5


def test_an_engine_behind_berth_adds_tokens_and_loaded_time_only(scene):
    scene.watches(scene.berth.engine, BEHIND)
    scene.installed()
    scene.berth.load()
    scene.omlx_loaded, scene.total, scene.tokens, scene.berth.counts["m"] = True, 4, 90, 3
    assert scene.counted() == 3            # the fourth was sent straight to oMLX
    assert scene.usage() == {"berth": (3, 0, 0, False), "omlx": (0, 90, 1, False)}
    scene.berth.loads, scene.omlx_loaded = [], False
    scene.total, scene.berth.counts["m"] = 5, 4
    assert scene.counted() == 4


def test_an_engine_that_misses_a_report_adds_no_request_later(scene):
    scene.watches(scene.berth.engine, BEHIND)
    scene.installed()
    scene.berth.load()
    scene.omlx_down, scene.total, scene.berth.counts["m"] = True, 3, 3
    assert scene.counted() == 3
    scene.omlx_down = False
    assert scene.counted() == 3


@pytest.mark.parametrize("first", ["engine", "door"])
def test_a_request_between_the_two_reads_counts_once(scene, first):
    scene.watches(scene.berth.engine, BEHIND)
    scene.installed()
    scene.berth.load()
    if first == "engine":
        scene.total = 1
    else:
        scene.berth.counts["m"] = 1
    scene.counted()
    scene.total, scene.berth.counts["m"] = 1, 1
    assert scene.counted() == 1


def test_an_engines_counts_do_not_step_in_while_berth_is_silent(scene):
    scene.watches(scene.berth.engine, BEHIND)
    scene.installed()
    scene.berth.down, scene.total, scene.berth.counts["m"] = True, 3, 3
    assert scene.counted() == 0
    scene.berth.down = False
    assert scene.counted() == 3


@pytest.mark.parametrize("direct", [False, True])
def test_a_block_that_cannot_be_read_once_is_no_estimate(scene, direct):
    scene.watches(scene.berth.engine, *([BEHIND] if direct else []))
    scene.installed()
    scene.berth.load(in_flight=1)
    assert scene.counted() == 0
    scene.berth.block, scene.berth.counts["m"], scene.total = {"since": 1}, 1, 1
    assert scene.counted() == 0
    scene.berth.block = None
    assert scene.counted() == 1
    assert not any(u[3] for u in scene.usage().values())


def test_an_older_berth_without_counts_is_estimated_as_before(scene):
    scene.watches(scene.berth.engine, BEHIND)
    scene.berth.block = "left out"
    scene.installed()
    scene.berth.load(in_flight=1)
    scene.total = 2
    assert scene.counted() == 2            # the engine's own counter
    scene.watches(scene.berth.engine)
    assert scene.counted() == 3            # an estimate
    assert scene.usage()["berth"][3] is True
    scene.berth.block, scene.berth.counts["m"] = None, 9     # Berth was updated
    assert scene.counted() == 3
    scene.berth.counts["m"] = 10
    assert scene.counted() == 4


def test_an_engine_beside_berth_keeps_its_own_counts(scene):
    """Without `front_door:` nothing says that Berth counts its requests."""
    scene.watches(scene.berth.engine, {k: v for k, v in BEHIND.items() if k != "front_door"})
    scene.installed()
    scene.total = 2
    assert scene.counted() == 2


# ------------------------------------------------------------------ models Berth did not load
def _engine(others, name: str = "omlx", **kw) -> dict:
    return {"name": name, "kind": "multi-model", "type": "omlx", "reachable": True,
            "others": others, **kw}


def _other(path, model: str = "m-GGUF") -> dict:
    return {"model": model, "path": None if path is None else str(path)}


def _loaded(scene) -> dict:
    return _other(scene.root / "ssd/hf/org/m-GGUF")


def _try(scene, passes: int = 1) -> None:
    """The agent's jobs, past any back-off, with no regular engine report."""
    scene.worker._engines_read = time.monotonic()
    for _ in range(passes):
        with new_session() as session:
            for job in session.scalars(select(TransferJob)):
                job.not_before = None
            session.commit()
        scene.worker.tick()
        while scene.agent is not None and scene.agent.once():
            scene.worker.tick()


def _held(scene, reason: str) -> bool:
    job = scene.ssd_job()
    assert reason in (job["detail"] or ""), job
    return job["state"] == "queued" and scene.weights() == OLD


@pytest.fixture
def quiet(scene):
    """No regular report but those the test asks for."""
    scene.settings.agents.engine_interval_s = 3600
    scene.berth.engines = [_engine([])]
    return scene


ACTIONS = ["update", "remove", "retire"]


@pytest.mark.parametrize("action", ACTIONS)
def test_the_fresh_read_sees_a_model_berth_did_not_load(quiet, action):
    art = quiet.installed()
    quiet.start(action, art)
    quiet.berth.engines = [_engine([_loaded(quiet)])]       # after the last report
    _try(quiet, 2)
    assert _held(quiet, "omlx behind berth has m loaded")
    assert quiet.berth.released == []
    quiet.berth.engines = [_engine([])]
    _try(quiet)
    assert quiet.finished(action)


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("too", [False, True])
def test_a_reported_model_berth_did_not_load_waits_and_is_never_released(scene, action, too):
    """`too`: Berth's own load of it is there as well. A release would end only that one."""
    art = scene.installed()
    scene.berth.engines = [_engine([_loaded(scene)])]
    if too:
        scene.berth.load()
    scene.watch()
    if action == "remove":
        said = scene.remove(art)
        assert said.status_code == 409 and "loaded on omlx behind berth" in said.text
        return
    scene.start(action, art)
    scene.run(2)
    assert scene.weights() == OLD and scene.berth.released == []
    scene.berth.engines = [_engine([])]
    scene.run(3)
    assert scene.finished(action) and scene.berth.unloaded == ["m"] * too


@pytest.mark.parametrize("action", ACTIONS)
def test_the_fresh_read_tells_berths_load_from_the_other_one(quiet, action):
    """Berth has it loaded, and the engine has it once more: nothing is unloaded for it."""
    art = quiet.installed()
    quiet.berth.load()
    quiet.start(action, art)
    quiet.berth.engines = [_engine([_loaded(quiet)])]
    _try(quiet, 2)
    assert quiet.weights() == OLD and quiet.berth.released == []


@pytest.mark.parametrize("where", [None, "elsewhere", "ssd/hf/org/gone"])
@pytest.mark.parametrize("reported", [False, True])
def test_an_unknown_model_guards_the_whole_serving_tier(quiet, where, reported):
    art = quiet.installed()
    quiet.start("retire", art)
    quiet.berth.engines = [_engine([_other(where and quiet.root / where, "odd")])]
    if reported:
        quiet.watch()
        assert quiet.remove(art).status_code == 409
    _try(quiet, 2)
    assert quiet.weights() == OLD and quiet.berth.released == []
    if not reported:
        assert _held(quiet, "omlx behind berth has an unknown loaded model (odd)")
    quiet.berth.engines = [_engine([])]
    quiet.watch()
    _try(quiet, 2)
    assert quiet.finished("retire")


NOT_SAID = "omlx behind berth did not say which models it has loaded"


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("others", [None, {}, [{"path": None}], [7], "left out"])
def test_others_that_are_not_known_hold_the_change(quiet, action, others):
    art = quiet.installed()
    quiet.start(action, art)
    engine = _engine(others)
    if others == "left out":      # with a type, so this Berth does say
        del engine["others"]
    quiet.berth.engines = [_engine([], "llama-server"), engine]
    _try(quiet)
    assert _held(quiet, NOT_SAID) and quiet.berth.released == []
    quiet.berth.engines = [_engine([])]
    _try(quiet)
    assert quiet.finished(action)


def test_a_waiting_job_is_not_started_while_others_are_not_known(quiet):
    """Or an update would be copied and released again and again."""
    art = quiet.installed()
    quiet.berth.engines = [_engine(None)]
    quiet.watch()
    said = quiet.remove(art)
    assert said.status_code == 409 and NOT_SAID in said.text
    quiet.start("update", art)
    _try(quiet, 3)
    with new_session() as session:
        job = session.get(TransferJob, quiet.ssd_job()["id"])
        assert job.state == JobState.queued and not job.releases
        assert jobs.wait(session, job) == ("turn", f"waiting: {NOT_SAID}")
    assert quiet.weights() == OLD
    quiet.berth.engines = [_engine([])]
    quiet.watch()
    _try(quiet, 2)
    assert quiet.finished("update")


def _states() -> set[tuple[str, str | None, bool]]:
    with new_session() as session:
        return {(r.model, r.backend, r.scoped) for r in session.scalars(select(EngineState))}


def test_what_an_engine_had_loaded_stays_while_it_does_not_say(quiet):
    """Of that engine only, and until it says otherwise. Berth being silent changes nothing."""
    quiet.installed()
    both = [_engine([_loaded(quiet)]), _engine([_other(None, "odd")], "second")]
    quiet.berth.engines = both
    quiet.watch()
    was = {("m-GGUF", "omlx", False), ("odd", "second", False)}
    assert _states() == was
    quiet.berth.down = True
    quiet.watch()
    assert _states() == was
    quiet.berth.down, quiet.berth.engines = False, [_engine(None), _engine([], "second")]
    quiet.watch()
    assert _states() == {("m-GGUF", "omlx", False)}
    quiet.berth.engines = [_engine([])]
    quiet.watch()
    assert _states() == set()


def test_while_berth_is_silent_nothing_reads_the_engine_in_its_place(quiet, monkeypatch):
    art = quiet.installed()
    quiet.start("retire", art)
    quiet.berth.down = True
    quiet.omlx_loaded = False      # a direct read would find nothing in the way
    asked, real = [], adapters._get
    monkeypatch.setattr(adapters, "_get", lambda http, url, *a, **kw: (
        asked.append(url), real(http, url, *a, **kw))[1])
    _try(quiet, 2)
    assert _held(quiet, "berth did not answer")
    assert asked and not any(url.startswith(OMLX) for url in asked)


@pytest.mark.parametrize("engines", [
    None, [], [{"name": "omlx", "kind": "multi-model", "reachable": True}]])
def test_a_berth_that_does_not_say_changes_nothing(quiet, engines):
    quiet.berth.engines = engines
    art = quiet.installed()
    quiet.start("retire", art)
    _try(quiet)
    assert quiet.finished("retire")


@pytest.mark.parametrize("engines", [{}, ["omlx"], [{"type": "omlx", "others": []}]])
def test_a_state_whose_engines_cannot_be_read_is_no_answer(quiet, engines):
    art = quiet.installed()
    quiet.start("retire", art)
    quiet.berth.engines = engines
    _try(quiet)
    assert _held(quiet, "berth did not answer")


def _needs(model: int, alias: str, kind: str) -> int:
    with new_session() as session:
        dep = Artifact(alias=alias, repo=f"org/{alias}", format="gguf", revision=REV)
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        session.add(Copy(artifact=dep, tier=ssd, path=dep.library_folder,
                         state=CopyState.verified))
        session.flush()
        session.add(Dependency(artifact_id=model, requires_id=dep.id,
                               kind=DependencyKind(kind)))
        session.commit()
        return dep.id


@pytest.mark.parametrize("kind", ["draft", "projector"])
def test_every_linked_draft_of_such_a_model_is_guarded(quiet, kind):
    """Its engine does not name the draft it uses, unlike Berth for its own loads."""
    art = quiet.installed()
    dep = _needs(art, "helper", kind)
    quiet.berth.load()
    quiet.watch()
    with new_session() as session:
        assert in_use_ids(session) == ({art} if kind == "draft" else {art, dep})
    others = [_engine([_loaded(quiet)])]

    def fresh(engines, **kw):
        quiet.berth.engines = engines
        reports = engine_io.read_all([quiet.berth.engine], {"ssd": quiet.root / "ssd"},
                                     counters=False)
        with new_session() as session:
            tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
            job = TransferJob(artifact=session.get(Artifact, dep), op="remove", tier=tier,
                              agent_id=session.scalar(select(EngineStatus.agent_id)))
            reason = fresh_guard(session, job, reports, **kw)
            session.rollback()
            return reason

    for how in ({}, {"unload": True}, {"released": True}):
        assert fresh(others, **how) == "helper is a dependency of m, which is in use"
    if kind == "draft":
        assert fresh([_engine([])]) is None
    quiet.berth.engines = others
    quiet.watch()
    with new_session() as session:
        assert in_use_ids(session) == {art, dep}
        # An update moved the link to a newer revision: the engine has the older files open.
        old = session.get(Artifact, dep)
        old.superseded_by_id = old.id     # frees the alias for the insert
        session.flush()
        new = Artifact(alias="helper", repo=old.repo, format="gguf", revision="b" * 40)
        session.add(new)
        session.flush()
        old.superseded_by_id = new.id
        session.scalars(select(Dependency)).one().requires_id = new.id
        session.commit()
    assert "helper is a dependency" in fresh(others)


def test_a_dependency_of_a_model_in_an_engine_beside_berth_is_guarded(quiet):
    """The fresh read sees a load that no regular report has told of yet."""
    art = quiet.installed()
    dep = _needs(art, "helper", "projector")
    quiet.watch()
    reports = engine_io.read_all([quiet.berth.engine], {"ssd": quiet.root / "ssd"},
                                 counters=False)
    beside = {"name": "other", "type": "llama-server", "reachable": True, "models": [
        {"model": "m-GGUF", "loaded": True, "tier": "ssd", "dir": "hf/org/m-GGUF"}]}
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        job = TransferJob(artifact=session.get(Artifact, dep), op="remove", tier=tier,
                          agent_id=session.scalar(select(EngineStatus.agent_id)))
        assert fresh_guard(session, job, reports) is None
        assert fresh_guard(session, job, [*reports, beside]) == (
            "helper is a dependency of m, which is in use")
        session.rollback()


def test_an_older_service_does_not_take_them_for_berths_own_loads(quiet):
    """It reads `models` only: what is there is released for an action the user started."""
    quiet.installed()
    quiet.berth.load()
    quiet.berth.engines = [_engine([_loaded(quiet), _other(None, "odd")])]
    report = engine_io.read_all([quiet.berth.engine], {"ssd": quiet.root / "ssd"})[0]
    assert [m["model"] for m in report["models"]] == ["m"]
    assert report["behind"] == [{"name": "omlx", "type": "omlx", "reachable": True, "others": [
        {"model": "m-GGUF", "tier": "ssd", "dir": "hf/org/m-GGUF", "file": None},
        {"model": "odd", "tier": None, "dir": None, "file": None}]}]


def test_an_older_agent_is_guarded_as_before(quiet):
    """It sends no `behind`: what a newer one reported before it is no longer known."""
    quiet.installed()
    quiet.berth.load()
    quiet.berth.engines = [_engine([_loaded(quiet)])]
    quiet.watch()
    with new_session() as session:
        agent = session.scalars(select(Agent)).first()
        report = {"name": "berth", "type": "berth", "workloads": [], "models": [
            {"model": "m", "alias": "m", "revision": f"m@{REV}", "loaded": True}]}
        record(session, agent, "ai-01", [EngineReport.from_dict(report)], 15)
        rows = session.scalars(select(EngineState).where(EngineState.agent_id.is_not_distinct_from(
            agent.id if agent else None))).all()
        assert [(r.model, r.scoped) for r in rows] == [("m", True)]


def test_a_report_on_the_engines_that_cannot_be_read_is_no_answer():
    for broken in (7, [7], [{"type": "omlx"}], [{"name": "omlx", "others": [7]}],
                   [{"name": "omlx", "others": [{}]}]):
        report = EngineReport.from_dict({"name": "berth", "type": "berth", "workloads": [],
                                         "models": [], "behind": broken})
        assert not report.reachable and report.error


def test_others_add_no_use_and_no_loaded_time(scene):
    scene.berth.engines = [_engine([_loaded(scene)])]
    scene.installed()
    assert scene.counted() == 0 and scene.usage() == {}


def test_others_hold_a_read_speed_test():
    def hold(*engines):
        return engines_hold([{"name": "berth", "reachable": True, "models": [],
                              "capabilities": {"can": {"busy": True}}, "behind": [*engines]}])

    quiet = {"name": "omlx", "type": "omlx", "reachable": True}
    assert hold() is None and hold(quiet, {**quiet, "others": []}) is None
    assert "omlx behind berth" in hold({**quiet, "others": None})
    assert "omlx behind berth" in hold({**quiet, "others": [{"model": "m"}]})


# ------------------------------------------------------------------ the engine type of a load
def _evidence() -> dict[str, str]:
    with new_session() as session:
        return {e.engine_type: session.get(Artifact, e.artifact_id).alias
                for e in session.scalars(select(EngineEvidence))}


def test_a_finished_load_verifies_the_type_of_its_engine(quiet):
    quiet.installed()
    quiet.berth.engines = [_engine([]), _engine([], "second", type="llama-server")]
    quiet.berth.load()
    quiet.watch()
    assert _evidence() == {"omlx": "m"}
    quiet.berth.load(engine="second")      # the same model in both
    quiet.watch()
    assert _evidence() == {"omlx": "m", "llama-server": "m"}


@pytest.mark.parametrize("engine,load", [
    (_engine([]), {"loading": True}), (_engine([], reachable=False), {}),
    (_engine([], type=None), {}), (_engine([], "another"), {}), (_engine([]), {"engine": None}),
    (_engine([], type="some-engine"), {}), (_engine([]), {"revision": "m@" + "b" * 40})])
def test_a_load_that_proves_nothing_verifies_no_type(quiet, engine, load):
    """Not finished, its engine silent, of no known type or not listed, another revision."""
    quiet.installed()
    quiet.berth.engines = [engine]
    quiet.berth.load(**load)
    quiet.watch()
    assert _evidence() == {}


def test_a_draft_and_a_model_berth_did_not_load_verify_nothing(quiet):
    art = quiet.installed()
    _needs(art, "helper", "draft")
    quiet.berth.engines = [_engine([_loaded(quiet)])]
    quiet.watch()
    assert _evidence() == {}
    quiet.berth.load(dependencies=[
        {"alias": "helper", "revision": f"helper@{REV}", "role": "draft"}])
    quiet.watch()
    assert _evidence() == {"omlx": "m"}


def test_a_load_without_a_verified_serving_copy_verifies_nothing(quiet):
    art = quiet.installed()
    with new_session() as session:
        for copy in session.scalars(select(Copy).join(Tier).where(
                Copy.artifact_id == art, Tier.name == "ssd")):
            copy.state = CopyState.partial
        session.commit()
    quiet.berth.load()
    quiet.watch()
    assert _evidence() == {}


@pytest.mark.parametrize("ran_on", [None, 7, "omlx", [7], {"omlx": 1}])
def test_a_report_without_readable_types_verifies_nothing(quiet, ran_on):
    """An older agent sends none."""
    quiet.installed()
    report = {"name": "berth", "type": "berth", "workloads": [], "models": [
        {"model": "m", "alias": "m", "revision": f"m@{REV}", "ran_on": ran_on}]}
    with new_session() as session:
        record(session, session.scalars(select(Agent)).first(), "ai-01",
               [EngineReport.from_dict(report)], 15)
    assert _evidence() == {}


# ------------------------------------------------------------------ the Engines page
def _card(scene) -> dict:
    page = scene.client.get("/api/engines").json()
    return next(e for h in page["hosts"] for e in h["engines"] if e["name"] == "berth")


def test_the_engines_page_names_what_berth_did_not_load(quiet):
    quiet.installed()
    quiet.berth.load()
    quiet.berth.engines = [_engine([_loaded(quiet), _other(None, "odd")]),
                           _engine([], "llama", type="llama-server", reachable=False),
                           _engine(None, "third")]
    quiet.watch()
    card = _card(quiet)
    assert card["behind"] == [
        {"name": "omlx", "type": "omlx", "reachable": True, "others": "known"},
        {"name": "llama", "type": "llama-server", "reachable": False, "others": "known"},
        {"name": "third", "type": "omlx", "reachable": True, "others": "unknown"}]
    assert [(m["model"], m["artifact"], m["backend"], m["past_front_door"])
            for m in card["models"]] == [
        ("m", "m", "omlx", False), ("m-GGUF", "m", "omlx", True), ("odd", None, "omlx", True)]


def test_the_engines_page_tells_an_older_berth_from_one_that_says(quiet):
    quiet.installed()
    for engines in (None, [{"name": "omlx", "kind": "multi-model", "reachable": True}]):
        quiet.berth.engines = engines
        quiet.watch()
        assert _card(quiet)["behind"] == (engines and [
            {"name": "omlx", "type": None, "reachable": True, "others": None}])
