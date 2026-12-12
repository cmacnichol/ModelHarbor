"""FastAPI application and `modelharbor` entry point."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from modelharbor import __version__
from modelharbor.agent.local import Worker
from modelharbor.api import (
    agent,
    agents,
    assistant,
    automation,
    catalog,
    downloads,
    found,
    jobs,
    sources,
    tiers,
)
from modelharbor.api import settings as settings_api
from modelharbor.api.auth import admin_rule
from modelharbor.config import REPO_ROOT, Settings, get_settings
from modelharbor.db import init_db, new_session
from modelharbor.llm.client import LLMClient
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.tiers.store import seed_from_config


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    init_db(settings.database_url)
    # Config only seeds an empty database; afterwards tiers are managed in the UI.
    with new_session() as session:
        seed_from_config(session, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Re-checks tier assignments on a timer and, when the local agent is enabled, runs
        # this machine's transfer jobs. File work happens on this thread, never in a request.
        app.state.worker = Worker(settings, source=app.state.hf)
        app.state.worker.start()
        yield
        app.state.worker.stop()

    # The admin rule on every route: with an admin token set, everything but a read needs it,
    # except a short, listed set (api/auth.py).
    app = FastAPI(title="ModelHarbor", version=__version__, lifespan=lifespan,
                  dependencies=[Depends(admin_rule)])
    app.state.settings = settings
    app.state.hf = HuggingFaceSource(settings.sources.huggingface.endpoint, settings.hf_token)
    app.state.llm = LLMClient(settings.llm, settings.llm_api_key)

    @app.get("/api/health")
    def health() -> dict:
        """The service's own health. It never depends on an agent: an inactive agent does
        not make the service unhealthy (docs/host-agent.md, "Health ping")."""
        from modelharbor import db
        from modelharbor.catalog.models import Agent
        from modelharbor.tiers.dispatch import connected

        with new_session() as session:
            rows = [a for a in session.query(Agent).all() if not a.revoked]
            active = sum(1 for a in rows if connected(a, settings))
            never = sum(1 for a in rows if a.last_ping is None)
        return {"ok": True, "version": __version__, "llm_enabled": settings.llm.enabled,
                "agents": {"active": active, "inactive": len(rows) - active - never,
                           "never_connected": never},
                # Rows referring to missing rows at the last start (logged one by one).
                "database": db.health()}

    for r in (sources.router, catalog.router, tiers.router, jobs.router, assistant.router,
              settings_api.router, downloads.router, automation.router, found.router,
              agents.router, agent.router):
        app.include_router(r)

    dist = REPO_ROOT / "frontend" / "dist"
    if dist.exists():
        app.mount("/", StaticFiles(directory=dist, html=True), name="ui")
    return app


def main() -> None:
    import uvicorn

    p = argparse.ArgumentParser(description="Run the ModelHarbor API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--reload", action="store_true")
    a = p.parse_args()
    if a.reload:
        uvicorn.run("modelharbor.app:create_app", factory=True, host=a.host, port=a.port,
                    reload=True)
    else:
        uvicorn.run(create_app(), host=a.host, port=a.port)


if __name__ == "__main__":
    main()
