"""Berth, as far as the in-use guard sees it: the workloads it lists and what it has loaded
(docs/adr/0007). It stands beside the service's own local agent, among its engines."""

from __future__ import annotations

from modelharbor.agent import engines
from modelharbor.agent.engines import adapters
from modelharbor.agent.local import Worker
from modelharbor.config import EngineConfig
from modelharbor.db import new_session


class FrontDoor:
    """Only its HTTP answers are faked: the local agent reads its state, on a worker pass and
    again just before serving files change, and the service records and guards by it."""

    def __init__(self, monkeypatch, worker: Worker):
        self.worker = worker
        self.state: dict = {"workloads": [], "loaded": [], "loading": []}
        monkeypatch.setenv("BERTH_TEST_TOKEN", "test-hook")
        monkeypatch.setattr(adapters, "_get", lambda *_: self.state)
        monkeypatch.setattr(engines, "_release", lambda *_: None)   # it always releases
        worker.settings.engines = [EngineConfig(
            name="berth", type="berth", url="http://127.0.0.1:8769", key_env="BERTH_TEST_TOKEN")]

    def report(self, *workloads: tuple[str, str, str | None],
               loaded: tuple[tuple[str, str], ...] = ()) -> None:
        """It now has these workloads, as (name, alias, draft's alias), and these models
        loaded, as (alias, commit); the local agent reads and reports that at once."""
        self.state = {
            "workloads": [{"name": n, "alias": a, "draft": d} for n, a, d in workloads],
            "loaded": [{"id": f"{a}-{c}", "names": [a], "alias": a, "revision": f"{a}@{c}",
                        "engine": "omlx", "in_flight": 0, "queued": 0, "last_request_at": None,
                        "dependencies": []} for a, c in loaded],
            "loading": []}
        self.worker._engines_read = None   # not waiting for the next engine interval
        with new_session() as session:
            self.worker.watch_engines(session)
