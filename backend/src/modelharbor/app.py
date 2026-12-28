"""FastAPI application and `modelharbor` entry point."""

from __future__ import annotations

import argparse
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from modelharbor import __version__, buildinfo, release
from modelharbor.agent.local import Worker
from modelharbor.api import (
    agent,
    agents,
    assistant,
    automation,
    catalog,
    downloads,
    engines,
    found,
    jobs,
    results,
    sources,
    tiers,
)
from modelharbor.api import settings as settings_api
from modelharbor.api import signin as signin_api
from modelharbor.api.auth import admin_rule
from modelharbor.api.origin import OriginCheck, answers_any_host
from modelharbor.config import REPO_ROOT, Settings, config_source, get_settings
from modelharbor.db import init_db, new_session, starting
from modelharbor.listen import ListenRefused, is_loopback
from modelharbor.llm.client import LLMClient
from modelharbor.logs import LEVEL_ENV, LEVELS, configure_logging, default_level
from modelharbor.oidc import SignIn
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.tiers.store import seed_from_config

log = logging.getLogger("modelharbor")

# The built UI: inside the installed package (put there by the wheel build hook,
# backend/hatch_build.py), else the checkout's frontend/dist after `npm run build`.
PACKAGE_UI = Path(__file__).resolve().parent / "ui"


def ui_dir() -> Path | None:
    for d in (PACKAGE_UI, REPO_ROOT / "frontend" / "dist"):
        if (d / "index.html").exists():
            return d
    return None


def check_listen(host: str, settings: Settings) -> None:
    """The access-control rule (docs/plan.md, "Access control"): a loopback address needs
    nothing; any other address needs the admin token, sign-in (`oidc`), or the explicit setting
    that a reverse proxy with single sign-on is the only way in. Raises ListenRefused naming the
    ways out."""
    if is_loopback(host):
        return
    if settings.admin_token:
        log.info("listening on %s; the admin token guards the routes that require it", host)
        return
    if settings.oidc:
        log.info("listening on %s; a change needs a sign-in. No admin token is set, so programs "
                 "other than host agents can only read", host)
        return
    if settings.behind_sso_proxy:
        log.warning(
            "listening on %s with no admin token because MODELHARBOR_BEHIND_SSO_PROXY is set: "
            "every route is open to whoever reaches this port, so the single-sign-on reverse "
            "proxy must be the only way in", host)
        return
    raise ListenRefused(
        f"modelharbor: refusing to listen on {host}, which is not a loopback address, without "
        "an admin token. Either set MODELHARBOR_ADMIN_TOKEN (the UI then asks for it), or "
        "configure sign-in (`oidc` in harbor.yml), or set "
        "MODELHARBOR_BEHIND_SSO_PROXY=true when a reverse proxy with single sign-on is the only "
        "way to reach this port. To listen on this machine only, use --host 127.0.0.1.")


def make_signin(settings: Settings) -> SignIn | None:
    if settings.oidc is None:
        return None
    if not settings.oidc_client_secret:
        raise SystemExit("modelharbor: harbor.yml configures sign-in (`oidc`), but "
                         "MODELHARBOR_OIDC_CLIENT_SECRET is not set.")
    return SignIn(settings.oidc, settings.oidc_client_secret)


def default_host() -> str:
    return os.environ.get("MODELHARBOR_HOST") or "127.0.0.1"


def create_app(settings: Settings | None = None, listen: str | None = None) -> FastAPI:
    """`listen`: the address the server will listen on (default MODELHARBOR_HOST, else
    loopback), which decides what an empty `allowed_hosts` means."""
    settings = settings or get_settings()
    listen = listen or default_host()
    signin = make_signin(settings)      # before the database is touched
    init_db(settings.database_url)
    # Config only seeds an empty database; afterwards tiers are managed in the UI.
    with starting() as session:
        seed_from_config(session, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Re-checks tier assignments on a timer and, when the local agent is enabled, runs
        # this machine's transfer jobs. File work happens on a thread of its own, never in a
        # request.
        app.state.worker = Worker(settings, source=app.state.hf)
        app.state.worker.start()
        yield
        app.state.worker.stop()

    # The admin rule on every route: with an admin token set or sign-in configured, everything
    # but a read needs one, except a short, listed set (api/auth.py).
    app = FastAPI(title="ModelHarbor", version=__version__, lifespan=lifespan,
                  dependencies=[Depends(admin_rule)])
    # Before the admin rule, and for the built UI too: known host names, no other page's changes.
    app.add_middleware(OriginCheck, settings=settings, listen=listen)
    if answers_any_host(settings, listen):
        log.warning(
            "this service is reached over the network and answers to every host name, so a web "
            "page can reach it through a browser here by giving its own name this address (DNS "
            "rebinding). Set allowed_hosts in harbor.yml, or MODELHARBOR_ALLOWED_HOSTS, to the "
            "names and addresses that browsers, host agents, other clients and the reverse "
            "proxy use for it; any other is then refused")
    # An agent below the minimum protocol is refused on every agent route but hello and ping.
    app.add_exception_handler(agent.ProtocolRefused, agent.refused_response)
    app.state.settings = settings
    app.state.signin = signin
    app.state.hf = HuggingFaceSource(settings.sources.huggingface.endpoint, settings.hf_token)
    app.state.llm = LLMClient(settings.llm, settings.llm_api_key)

    @app.get("/api/live")
    async def live() -> dict:
        """The service is running and answers: what a container health check asks. It says
        nothing of the database, because a restart does not bring that back. It uses no worker
        thread either, since requests that wait for the database can hold them all."""
        return {"ok": True}

    @app.get("/api/health")
    def health() -> dict:
        """The service's own health, its database included: without that it fails. It never
        depends on an agent: an inactive agent does not make the service unhealthy
        (docs/host-agent.md, "Health ping")."""
        from modelharbor import db
        from modelharbor.catalog.models import Agent
        from modelharbor.tiers.dispatch import connected

        with new_session() as session:
            rows = [a for a in session.query(Agent).all() if not a.revoked]
            active = sum(1 for a in rows if connected(a, settings))
            never = sum(1 for a in rows if a.last_ping is None)
            newer = release.notice(session, settings.agents.repo_url, buildinfo.THIS.version)
        build = buildinfo.THIS
        return {"ok": True, "version": build.version, "commit": build.commit,
                "commit_note": build.commit_note, "llm_enabled": settings.llm.enabled,
                # For the sidebar; newer_release is null unless the release check is on.
                "repo_url": release.web_url(settings.agents.repo_url), "newer_release": newer,
                "agents": {"active": active, "inactive": len(rows) - active - never,
                           "never_connected": never},
                # Rows referring to missing rows at the last start (logged one by one).
                "database": db.health()}

    for r in (sources.router, catalog.router, tiers.router, jobs.router, assistant.router,
              settings_api.router, downloads.router, automation.router, found.router,
              agents.router, agent.router, engines.router, results.router, signin_api.router):
        app.include_router(r)

    dist = ui_dir()
    if dist:
        app.mount("/", StaticFiles(directory=dist, html=True), name="ui")
    else:
        log.warning("no built UI found (run `npm run build` in frontend/); serving the API only")
    return app


def build_parser() -> argparse.ArgumentParser:
    """The command's grammar (also read by scripts/gen_reference.py for docs/reference)."""
    p = argparse.ArgumentParser(prog="modelharbor", description="Run the ModelHarbor API")
    p.add_argument("--host", default=default_host(),
                   help="listen address (env MODELHARBOR_HOST; default 127.0.0.1). Any "
                        "non-loopback address needs MODELHARBOR_ADMIN_TOKEN, `oidc` in "
                        "harbor.yml or MODELHARBOR_BEHIND_SSO_PROXY")
    p.add_argument("--port", type=int, default=int(os.environ.get("MODELHARBOR_PORT") or 8765),
                   help="listen port (env MODELHARBOR_PORT; default 8765)")
    p.add_argument("--log-level", choices=LEVELS,
                   help=f"level of ModelHarbor's own log lines (env {LEVEL_ENV}; default "
                        "info); uvicorn's lines keep their own level")
    p.add_argument("--reload", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {buildinfo.THIS.text()}",
                   help="print the version and the commit it was built from")
    return p


def main() -> None:
    import uvicorn

    p = build_parser()
    a = p.parse_args()
    try:
        level = a.log_level or default_level()
    except ValueError as e:
        p.error(str(e))
    # Before anything logs: the upgrade and database lines come from create_app below.
    log_config = configure_logging(level)
    log.info(config_source())
    check_listen(a.host, get_settings())
    if a.reload:
        os.environ["MODELHARBOR_HOST"] = a.host   # the reloaded process calls create_app()
        uvicorn.run("modelharbor.app:create_app", factory=True, host=a.host, port=a.port,
                    reload=True, log_config=log_config)
    else:
        uvicorn.run(create_app(listen=a.host), host=a.host, port=a.port, log_config=log_config)


if __name__ == "__main__":
    main()
