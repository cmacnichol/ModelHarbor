"""Berth's report alone covers the engines behind it (issue 321): its request counts, the
models they have loaded that it did not load, and the engine type of its own loads.

Everything goes through both agents and the real adapters. `Door` answers by Berth's hook
contract and `OMLX` stands in for the admin API of the oMLX behind it; neither was recorded
from a live one.
"""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
from sqlalchemy import select
from test_changing_files import TOKEN
from test_release_loaded import Berth, World

from modelharbor.agent.engines import adapters
from modelharbor.catalog.models import UsageHour, utcnow
from modelharbor.config import EngineConfig
from modelharbor.db import new_session
from modelharbor.tiers.engines import requests_since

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
