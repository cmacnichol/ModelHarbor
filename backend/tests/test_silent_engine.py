"""An engine that does not answer the fresh read before a serving-tier change (issue 295).

It holds the job unless its last regular report already says that it does not answer, or the
front door it is behind answered. Everything goes through the HTTP API and both agents, with
a stand-in engine; none of it was recorded from a live one.
"""

from __future__ import annotations

import time

import httpx
import pytest
from sqlalchemy import select
from test_apply_updates import OLD, _install
from test_changing_files import TOKEN
from test_release_loaded import TIERS, World

from modelharbor.agent import engines as engine_io
from modelharbor.catalog.models import EngineStatus, TransferJob, utcnow
from modelharbor.config import EngineConfig
from modelharbor.db import new_session

MLX = {"name": "mlx", "type": "omlx", "url": "http://127.0.0.1:9"}
HELD = "mlx did not answer, so what it has loaded is not known"
ACTIONS = ["update", "remove"]   # a replacement and a removal


class Scene(World):
    """`World` with an engine that is no front door, polled only when the test says so."""

    def __init__(self, tmp_path, kind: str, monkeypatch):
        super().__init__(tmp_path, kind)
        self.down, self.models = False, []
        self.settings.agents.engine_interval_s = 3600
        self.worker._engines_read = time.monotonic()
        engine_io._load_adapters()
        monkeypatch.setitem(engine_io.ADAPTERS, "omlx", self._read)
        self.watches(MLX)

    def _read(self, *_):
        if self.down:
            raise httpx.ReadTimeout("timed out")
        return {"capabilities": {}, "models": self.models}

    def watches(self, *engines: dict) -> None:
        """The agent's list of engines, as it is after a restart."""
        if self.agent is None:
            self.settings.engines = [EngineConfig(**e) for e in engines]
        else:
            self.agent.cfg.engines = list(engines)
            self.agent.hello()

    def load(self) -> None:
        self.models = [{"model": "m-GGUF", "tier": "ssd", "dir": "hf/org/m-GGUF",
                        "loaded": True}]

    def install(self) -> int:
        return _install(self.hub, tuple(n for n, _ in TIERS))

    def work(self) -> None:
        """The agent's jobs, past any back-off, with no regular engine report."""
        with new_session() as session:
            for job in session.scalars(select(TransferJob)):
                job.not_before = None
            session.commit()
        self.worker.tick()
        while self.agent is not None and self.agent.once():
            self.worker.tick()

    def stored(self) -> list[bool]:
        with new_session() as session:
            return list(session.scalars(select(EngineStatus.reachable).where(
                EngineStatus.engine == "mlx")))

    def held(self, reason: str = HELD) -> bool:
        job = self.ssd_job()
        assert reason in (job["detail"] or ""), job
        return job["state"] == "queued" and self.weights() == OLD


@pytest.fixture(params=["host", "local"])
def scene(request, tmp_path, monkeypatch):
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    s = Scene(tmp_path, request.param, monkeypatch)
    yield s
    s.berth.close()


@pytest.mark.parametrize("settles", ["answers", "reported down"])
@pytest.mark.parametrize("last", ["answered", "none"])
@pytest.mark.parametrize("action", ACTIONS)
def test_a_silent_engine_not_known_to_be_down_holds_the_change(scene, action, last, settles):
    art = scene.install()
    if last == "answered":
        scene.watch()
    before = [True] if last == "answered" else []
    assert scene.stored() == before
    scene.load()          # after that report
    scene.down = True
    scene.start(action, art)
    for _ in range(3):    # a retry before the next report is held as well
        scene.work()
        assert scene.held()
        assert scene.stored() == before      # the fresh read records nothing
    if settles == "answers":
        scene.down = False
        scene.work()
        assert scene.held("mlx has m loaded")
        scene.models = []
    else:                 # switched off: the next regular report says so
        scene.watch()
        assert scene.stored() == [False]
    scene.work()
    assert scene.finished(action)


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("ever", [True, False])
def test_an_engine_known_to_be_down_holds_nothing(scene, action, ever):
    art = scene.install()
    if ever:
        scene.watch()
    scene.down = True
    scene.watch()
    scene.start(action, art)
    scene.work()
    assert scene.finished(action)


def test_what_an_engine_known_to_be_down_had_loaded_still_holds(scene):
    art = scene.install()
    scene.load()
    scene.watch()
    scene.down = True
    scene.watch()
    assert scene.stored() == [False]
    assert scene.remove(art).status_code == 409
    scene.assign(art, "archive")
    scene.work()
    assert scene.weights() == OLD


@pytest.mark.parametrize("action", ACTIONS)
def test_an_engine_behind_a_front_door_that_answered_holds_nothing(scene, action):
    scene.watches(scene.berth.engine, {**MLX, "front_door": "berth"})
    art = scene.install()
    scene.watch()
    scene.down = scene.berth.down = True
    scene.start(action, art)
    scene.work()
    assert scene.held("berth did not answer, so what it uses is not known")
    scene.berth.down = False
    scene.work()
    assert scene.finished(action) and scene.stored() == [True]


def test_an_engine_beside_a_front_door_that_answered_holds_the_change(scene):
    scene.watches(scene.berth.engine, MLX)
    art = scene.install()
    scene.watch()
    scene.down = True
    scene.start("retire", art)
    scene.work()
    assert scene.held() and scene.berth.released == []


def test_an_engine_taken_out_of_the_settings_holds_nothing(scene):
    art = scene.install()
    scene.watch()
    scene.down = True
    scene.start("retire", art)
    scene.work()
    assert scene.held()
    scene.watches()
    scene.work()
    assert scene.finished("retire") and scene.stored() == []


def test_a_held_job_waits_before_it_is_tried_again(scene):
    """The wait doubles, so it soon outlasts the engine interval."""
    art = scene.install()
    scene.watch()
    scene.down = True
    scene.start("retire", art)
    poll = scene.settings.agents.poll_interval_s
    for n in (1, 2, 3):
        began = utcnow()
        scene.work()
        scene.worker.tick()     # at once: not handed out again
        assert scene.agent is None or scene.agent.once() is False
        with new_session() as session:
            job = session.get(TransferJob, scene.ssd_job()["id"])
            assert job.releases == n
            assert (job.not_before - began).total_seconds() >= poll * 2 ** (n - 1)


def test_the_service_decides_for_an_older_agent_too(tmp_path, monkeypatch):
    """The rule needs only what every agent that sends its fresh read has always sent."""
    monkeypatch.setenv("BERTH_TEST_TOKEN", TOKEN)
    s = Scene(tmp_path, "host", monkeypatch)
    try:
        art = s.install()
        s.start("retire", art)
        s.worker.tick()
        claimed = s.agent.client.claim([])["spec"]

        def ask():
            return s.agent.client._call(
                "POST", f"/api/agent/jobs/{claimed['job']}/progress",
                {"claim": claimed["claim"], "guard_reports": [
                    {"name": "mlx", "type": "omlx", "reachable": False, "models": []}]})[1]

        assert ask()["guard"] == HELD
        s.down = True
        s.watch()
        assert ask()["guard"] is None
    finally:
        s.berth.close()
