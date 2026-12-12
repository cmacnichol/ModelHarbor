"""`modelharbor-agent`: run approved transfer jobs on this machine (docs/host-agent.md,
step 5). Every command that changes a file is a dry run unless given --execute.

    modelharbor-agent check                     read the config, tiers and service; change nothing
    modelharbor-agent init-tier <name> [--execute]   write a tier's marker
    modelharbor-agent run [--execute]           the job loop
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys

from modelharbor.agent import executor
from modelharbor.agent.client import Refused, ServiceClient, Unreachable
from modelharbor.agent.config import ConfigError, load_config, load_secrets
from modelharbor.agent.runner import Agent, tier_report

log = logging.getLogger("modelharbor.agent")


def _client(cfg, secrets) -> ServiceClient:
    if not secrets.token:
        raise ConfigError("no agent token: set MODELHARBOR_AGENT_TOKEN_FILE (or "
                          "MODELHARBOR_AGENT_TOKEN) before starting the agent")
    return ServiceClient(cfg.service, secrets.token)


def cmd_check(cfg, secrets, client: ServiceClient | None = None) -> int:
    ok = True
    print(f"config: {cfg.source}")
    print(f"service: {cfg.service}")
    print(f"token: from {secrets.origin}")
    for w in secrets.warnings:
        print(f"  warning: {w}")
        ok = False
    report = tier_report(cfg)
    try:
        client = client or _client(cfg, secrets)
        known = client.tiers(list(cfg.tiers))["tiers"]
        print("service: answers")
    except (Unreachable, Refused, ConfigError) as e:
        print(f"service: {e}")
        known, ok = {}, False
    for name, info in report.items():
        expected = (known.get(name) or {}).get("marker_id")
        if name not in known and known:
            state = "no tier of that name on the service"
        elif not info["present"]:
            state = f"not there ({info['why']})"
        elif info["marker"] is None:
            state = f"no marker: run `modelharbor-agent init-tier {name} --execute`"
        elif expected and info["marker"] != expected:
            state = "holds another tier's marker"
        else:
            state = "reached"
        free = f", {info['free'] / 1e9:.0f} GB free" if info.get("free") is not None else ""
        print(f"tier {name}: {info['path']}: {state}{free}")
        ok = ok and state == "reached"
    return 0 if ok else 1


def cmd_init_tier(cfg, secrets, name: str, execute: bool,
                  client: ServiceClient | None = None) -> int:
    tier = cfg.tiers.get(name)
    if tier is None:
        print(f"{name} is not in the tiers of {cfg.source}")
        return 2
    info = tier_report(cfg)[name]
    if not info["present"]:
        print(f"{tier.path} is not there or not mounted ({info['why']}); nothing written")
        return 1
    client = client or _client(cfg, secrets)
    known = client.tiers([name])["tiers"].get(name)
    if not known:
        print(f"the service has no tier named {name}")
        return 1
    if tier.read_only or known.get("read_only"):
        where = "its agent.yml" if tier.read_only else "the Tiers page"
        print(f"{name} is read-only for this agent ({where}); nothing written. Write the "
              "marker with the agent that writes the tier")
        return 1
    marker_id, folders = known["marker_id"], known["folders"]
    if info["marker"] == marker_id:
        print(f"{tier.path} already holds the marker of {name}")
        return 0
    if info["marker"] is not None:
        print(f"{tier.path} holds another tier's marker; nothing written")
        return 1
    if folders and not any((tier.path / f).is_dir() for f in folders):
        print(f"the service lists {len(folders)} verified copies on {name} and none of their "
              f"folders is under {tier.path}: wrong path, or the share is not mounted. "
              "Nothing written")
        return 1
    if not execute:
        print(f"dry run: would write the marker of {name} in {tier.path}; add --execute")
        return 0
    executor.write_marker(tier.path, marker_id, name)
    print(f"wrote the marker of {name} in {tier.path}")
    return 0


def cmd_run(cfg, secrets, execute: bool) -> int:
    from modelharbor.agent.fetch import hf_fetcher

    for w in secrets.warnings:
        log.warning(w)
    endpoint = os.environ.get("HF_ENDPOINT")
    agent = Agent(cfg, _client(cfg, secrets),
                  fetch=hf_fetcher(endpoint, os.environ.get("HF_TOKEN") or None),
                  execute=execute)

    def stop(signum, frame) -> None:
        log.info("stopping: the running job is released between chunks")
        agent.stop.set()

    for sig in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), stop)
    if not execute:
        log.info("dry run: pinging and showing the job it would claim; add --execute")
    agent.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="modelharbor-agent",
                                description="Run approved ModelHarbor transfer jobs here")
    p.add_argument("--config", help="agent.yml (default: MODELHARBOR_AGENT_CONFIG or the "
                                    "system location)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="check the config, tiers and service; change nothing")
    init = sub.add_parser("init-tier", help="write a tier's marker")
    init.add_argument("name")
    init.add_argument("--execute", action="store_true")
    run = sub.add_parser("run", help="claim and run jobs")
    run.add_argument("--execute", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    from pathlib import Path

    try:
        cfg = load_config(Path(a.config) if a.config else None)
        secrets = load_secrets()
        if a.cmd == "check":
            return cmd_check(cfg, secrets)
        if a.cmd == "init-tier":
            return cmd_init_tier(cfg, secrets, a.name, a.execute)
        return cmd_run(cfg, secrets, a.execute)
    except ConfigError as e:
        print(f"modelharbor-agent: {e}", file=sys.stderr)
        return 2
    except (Unreachable, Refused) as e:
        print(f"modelharbor-agent: the service: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
