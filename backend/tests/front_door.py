"""Berth, as far as the in-use guard sees it: the workloads it lists and what it has loaded
(docs/adr/0007). It stands beside the service's own local agent, among its engines."""

from __future__ import annotations

from sqlalchemy import select

from modelharbor.agent import engines
from modelharbor.agent.engines import adapters
from modelharbor.agent.local import Worker
from modelharbor.catalog.models import Agent, EngineState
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


def load_elsewhere(artifact_id: int) -> None:
    """Another host agent reports it loaded in an engine beside the front door, which nobody
    asks to unload it: also an update the user started waits (issue 267)."""
    unload_elsewhere()
    with new_session() as session:
        agent = session.scalars(select(Agent).where(Agent.name == "ai-01")).first()
        if agent is None:
            agent = Agent(name="ai-01", token_sha256="0" * 64)
            session.add(agent)
            session.flush()
        session.add(EngineState(agent_id=agent.id, engine="lms", model="m", loaded=True,
                                artifact_id=artifact_id))
        session.commit()


def unload_elsewhere() -> None:
    with new_session() as session:
        for row in session.scalars(select(EngineState).where(EngineState.engine == "lms")):
            session.delete(row)
        session.commit()
