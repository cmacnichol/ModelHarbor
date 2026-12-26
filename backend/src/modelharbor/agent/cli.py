"""`modelharbor-agent`: run approved transfer jobs on this machine (docs/host-agent.md,
step 5). `init-tier` and `run` are dry runs unless given --execute; `check` writes only the
write check's probe file, and deletes it.

    modelharbor-agent check                     read the config, tiers and service, and run
                                                the read and write checks (the write probe is
                                                the one file it writes, and deletes)
    modelharbor-agent init-tier <name> [--execute]   write a tier's marker
    modelharbor-agent run [--execute]           the job loop (and the ready listener)
    modelharbor-agent ready <alias> [--hold] --port <port> -- <command...>
                                                make the alias ready on the serving tier,
                                                then run the command (llama-swap's `cmd`)
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import re
import signal
import sys
import threading
from pathlib import Path

import httpx

from modelharbor import buildinfo
from modelharbor.agent import executor, runner
from modelharbor.agent.client import (
    HEADER_TOKEN,
    Refused,
    ServiceClient,
    Unreachable,
    token_sendable,
)
from modelharbor.agent.config import ConfigError, load_config, load_secrets
from modelharbor.agent.runner import Agent, locate, tier_report

log = logging.getLogger("modelharbor.agent")


def _client(cfg, secrets) -> ServiceClient:
    if not secrets.token:
        raise ConfigError("no agent token: set MODELHARBOR_AGENT_TOKEN_FILE (or "
                          "MODELHARBOR_AGENT_TOKEN) before starting the agent")
    if not token_sendable(secrets.token):
        # Never the token itself, nor the character: only where it came from.
        raise ConfigError(f"{HEADER_TOKEN} (the token from {secrets.origin}: printable "
                          "ASCII only, nothing else on its line)")
    return ServiceClient(cfg.service, secrets.token)


SERVICE_READ_ONLY = "the tier's settings on the Tiers page"
_DRIVE = re.compile(r"^(?:\\\\\?\\)?([A-Za-z]):")


def drive_letter_hint(root: str, root_there: bool, windows: bool) -> str | None:
    """Issue 126: a hint for a Windows root on a drive letter that is not there. A mapped
    drive belongs to the logon session that mapped it, so a service account (or a scheduled
    task) does not see a drive mapped in a desktop login. Pure, so it is tested everywhere."""
    if not windows or root_there:
        return None
    m = _DRIVE.match(root.replace("/", "\\"))
    if m is None:
        return None
    drive = m.group(1).upper() + ":"
    return (f"{drive} is not there in this logon session. A mapped drive belongs to the "
            "logon session that mapped it, so a service account does not see a drive mapped "
            r"in your desktop login: give the network path (\\host\share) as the root")


def _size(n: int) -> str:
    return f"{n / 1e9:.0f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def _on_windows() -> bool:
    return os.name == "nt"


def _root_there(root: str) -> bool:
    try:
        return Path(root).is_dir()
    except OSError:
        return False


def check_tier(cfg, name: str, info: dict, known: dict | None,
               answered: bool) -> tuple[list[str], bool]:
    """One tier's block of `check`, and whether it passed. The read check runs on a model
    folder that is there; the write probe (the running agent's own, `runner.write_probe`)
    only on a tier that is reached and not read-only for this agent. A read-only tier is not
    a failure."""
    tier = cfg.tiers[name]
    lines = [f"tier {name}",
             f"  root:          {info['root']}",
             f"  folder:        {info['folder'] if info['folder'] is not None else '(not known)'}",
             f"  model folder:  {info['path'] or '(not known: the service gave no folder)'}"]
    if info["mount"] is None:
        lines.append("  mount:         not checked (`mount: true` not set)")
    elif info["mount"]:
        lines.append(f"  mount:         mounted from {info['mount_source'] or '(source unknown)'}")
    else:
        lines.append("  mount:         not a mount point")

    present, path = info["present"], info["path"]
    read_ok: bool | None = None
    read_line = "not checked: the model folder is not there"
    if present and path is not None:
        try:
            runner.read_root(Path(path))
            read_ok, read_line = True, "ok"
        except OSError as e:
            read_ok, read_line = False, f"failed: {runner._reason(e)}"

    expected = (known or {}).get("marker_id")
    if answered and known is None:
        state = "not reached: no tier of that name on the service"
    elif not present:
        state = f"not there: {info['why']}"
    elif read_ok is False:
        state = "not reached: the read check failed"
    elif info["marker"] is None:
        state = f"no marker: run `modelharbor-agent init-tier {name} --execute`"
    elif expected and info["marker"] != expected:
        state = "not reached: the folder holds another tier's marker"
    else:
        state = "reached"
    lines.append(f"  state:         {state}")
    if not present:
        hint = drive_letter_hint(info["root"], _root_there(info["root"]), _on_windows())
        if hint:
            lines.append(f"  hint:          {hint}")
    if info.get("free") is not None:
        lines.append(f"  free:          {_size(info['free'])}")
    lines.append(f"  read:          {read_line}")

    where = [w for w, on in (("agent.yml", tier.read_only),
                             (SERVICE_READ_ONLY, bool((known or {}).get("read_only")))) if on]
    lines.append("  read-only:     " + (f"yes ({' and '.join(where)})" if where else "no"))

    write_ok: bool | None = None
    if where:
        write_line = "skipped: the tier is read-only for this agent"
    elif state != "reached":
        write_line = "skipped: the tier is not reached"
    else:
        try:
            runner.write_probe(Path(path), runner.probe_name(cfg.name))
            write_ok, write_line = True, "ok (a probe file was created, read back and deleted)"
        except OSError as e:
            write_ok, write_line = False, f"failed: {runner._reason(e)}"
    lines.append(f"  write:         {write_line}")
    return lines, state == "reached" and read_ok is not False and write_ok is not False


NO_ENGINE = ("this agent lists no engine, and this is the serving tier: ModelHarbor cannot know "
             "which models are loaded here unless another agent reports them. List the engines "
             "on this host, or the front door, under `engines:` in agent.yml; ignore this if "
             "none runs")


def no_engine_warning(cfg, name: str, known: dict | None) -> str | None:
    """The serving tier, which this agent may write, with no engine listed (issue 309). None
    too when the service does not say which tier serves (an older one, or no answer)."""
    known = known or {}
    if (not known.get("serving") or cfg.engines or cfg.tiers[name].read_only
            or known.get("read_only")):
        return None
    return NO_ENGINE


UNKNOWN_ALIAS = ("the service has no current model of that alias (never added, removed, or "
                 "renamed): llama-swap's hand-written config has drifted from the registry. "
                 "`ready` refuses to start it, and while it runs it is not in use for the "
                 "guard unless its command names the model's folder")


def check_swap(data: dict, client, answered: bool,
               http: httpx.Client | None = None) -> tuple[list[str], bool]:
    """One llama-swap engine's block of `check` (issue 97): whether it answers, the aliases
    its models start through `modelharbor-agent ready`, and which of them the service does
    not know. Passed unless an alias is unknown, or the config file or the service's answer
    cannot be read; an engine that does not answer is reported, not a failure."""
    from modelharbor.agent import engines as engine_io
    from modelharbor.agent.engines.swap import SwapConfigError, config_commands, ready_alias

    engine = engine_io.Engine.from_dict(data)
    lines = [f"engine {engine.name}", "  type:          llama-swap",
             f"  url:           {engine.url}"]
    ok = True
    # Reach: the adapter's own read (GET /running and the activity list), without the
    # config file, which is read below on its own.
    report = engine_io.read(dataclasses.replace(engine, config=None), {}, http,
                            counters=False)
    if report["reachable"]:
        lines.append("  reached:       yes")
    else:
        lines.append(f"  reached:       no ({report.get('error') or 'no answer'})")
    sources: dict[str, set[str]] = {}       # alias -> the llama-swap models that name it
    if engine.config:
        try:
            cmds = config_commands(engine.config)
            for model, cmd in cmds.items():
                alias = ready_alias(cmd)
                if alias:
                    sources.setdefault(alias, set()).add(model)
            through = sum(1 for c in cmds.values() if ready_alias(c))
            lines.append(f"  config file:   {engine.config} ({len(cmds)} models, {through} "
                         "through `ready`)")
        except SwapConfigError as e:
            ok = False
            lines.append(f"  config file:   {e}")
            lines.append("  warning:       the agent reports this engine as not reachable "
                         "until its config file can be read")
    else:
        lines.append("  config file:   not set: llama-swap's API gives a model's command only "
                     "while it runs (`cmd` in GET /running, where its build sends one), so "
                     "only running models are checked; set `config:` to llama-swap's config "
                     "file to check every model")
    for m in report.get("models") or []:
        if m.get("alias"):
            sources.setdefault(m["alias"], set()).add(m["model"])
    if not sources:
        lines.append("  ready aliases: none found")
        return lines, ok
    names = sorted(sources)
    if not answered:
        lines.append(f"  ready aliases: {', '.join(names)} (not checked: the service did not "
                     "answer)")
        return lines, ok
    try:
        known = set(client.aliases(names).get("known") or [])
    except (Unreachable, Refused) as e:
        lines.append(f"  ready aliases: {', '.join(names)} (not checked: the service: {e})")
        return lines, False
    lines.append("  ready aliases: " + ", ".join(
        f"{a} ({'known' if a in known else 'unknown'})" for a in names))
    for a in names:
        if a not in known:
            ok = False
            models = ", ".join(sorted(sources[a]))
            lines.append(f"  warning:       {a} (llama-swap model {models}): {UNKNOWN_ALIAS}")
    return lines, ok


def cmd_check(cfg, secrets, client: ServiceClient | None = None,
              engine_http: httpx.Client | None = None) -> int:
    """Exit 0 when the service answers and every tier is reached and passes its read check
    and, unless read-only for this agent, its write check, and no llama-swap model starts
    through `ready` with an alias the service does not know; 1 otherwise (2 for a config
    error, from `main`). A llama-swap engine that does not answer is not a failure, nor is a
    serving tier for which `agent.yml` lists no engine: that is a warning."""
    ok = True
    print(f"config: {cfg.source}")
    print(f"service: {cfg.service}")
    print(f"token: from {secrets.origin}")
    listen = cfg.ready_listen
    print("ready listener: " + (f"{listen[0]}:{listen[1]} (with run --execute)" if listen
                                else "off (ready_listen not set)"))
    for w in secrets.warnings:
        print(f"  warning: {w}")
        ok = False
    try:
        client = client or _client(cfg, secrets)
        known = client.tiers(list(cfg.tiers))["tiers"]
        answered = True
        print("service: answers")
    except Unreachable as e:
        print(f"service: the service at {e.service or cfg.service} does not answer: {e}")
        known, ok, answered = {}, False, False
    except (Refused, ConfigError) as e:
        print(f"service: {e}")
        known, ok, answered = {}, False, False
    # The model folder is the root joined with the tier's folder, which the service gives.
    report = tier_report(cfg, {n: i["folder"] for n, i in known.items()
                               if (i or {}).get("folder") is not None})
    for name, info in report.items():
        lines, passed = check_tier(cfg, name, info, known.get(name), answered)
        if warning := no_engine_warning(cfg, name, known.get(name)):
            lines.append(f"  warning:       {warning}")   # not a failure
        print()
        print("\n".join(lines))
        ok = ok and passed
    for data in cfg.engines:
        if data.get("type") != "llama-swap":
            continue
        lines, passed = check_swap(data, client, answered, engine_http)
        print()
        print("\n".join(lines))
        ok = ok and passed
    return 0 if ok else 1


def cmd_init_tier(cfg, secrets, name: str, execute: bool,
                  client: ServiceClient | None = None, replace: bool = False) -> int:
    tier = cfg.tiers.get(name)
    if tier is None:
        print(f"{name} is not in the tiers of {cfg.source}")
        return 2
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
    # The root must be there (and mounted where agent.yml says so). The tier's folder under
    # it is made only for a tier the catalog lists no verified copy on; nothing is ever
    # made outside the model folder.
    loc = locate(name, tier, known.get("folder"))
    path = loc.path
    if path is None or not (loc.present or (loc.folder_missing and not folders)):
        print(f"{name}: {loc.why}; nothing written")
        return 1
    make = not loc.present
    found = None if make else executor.read_marker(path)
    if found == marker_id:
        print(f"{path} already holds the marker of {name}")
        return 0
    if found is not None:
        print(f"{path} holds another tier's marker; nothing written")
        return 1
    try:
        none_there = bool(folders) and not any((path / f).is_dir() for f in folders)
    except OSError as e:
        print(f"cannot look for the copies' folders in {path}: {runner._reason(e)}; "
              "nothing written")
        return 1
    if none_there:
        print(f"the service lists {len(folders)} verified copies on {name} and none of their "
              f"folders is under {path}: wrong root, or the share is not mounted. "
              "Nothing written")
        return 1
    if known.get("marker_written") and not folders and not replace:
        # A tier is one storage location. Its marker is somewhere already and the catalog
        # lists no copy that could show this folder is that place.
        print(f"the marker of {name} was written before and is not in {path}: wrong root, "
              "the share is not mounted, or this is other storage. A tier is one storage "
              "location: give other storage its own tier. If this folder is the tier's "
              "storage now, add --replace. Nothing written")
        return 1
    if not execute:
        what = f"make the folder {path} and " if make else ""
        print(f"dry run: would {what}write the marker of {name} in {path}; add --execute")
        return 0
    # The account may not be allowed to make the folder or write the marker (issue 180):
    # the operating system's reason in one line, and nothing left behind.
    made: list[Path] = []
    try:
        if make:
            # Only below the root, which is there (locate checked it).
            below = [path, *(p for p in path.parents if tier.root in p.parents)]
            for folder in reversed(below):
                if not folder.is_dir():
                    folder.mkdir()
                    made.append(folder)
    except OSError as e:
        _unmake(made)
        print(f"cannot make {path}: {runner._reason(e)}; nothing written")
        return 1
    try:
        executor.write_marker(path, marker_id, name)
    except OSError as e:
        _unmake(made)
        print(f"cannot write the marker of {name} in {path}: {runner._reason(e)}; nothing "
              "written")
        return 1
    print(f"wrote the marker of {name} in {path}")
    return 0


def _unmake(made: list[Path]) -> None:
    """Remove the folders init-tier made, newest first; each is empty (rmdir refuses
    anything else). Best effort: one that stays is left as it is."""
    for folder in reversed(made):
        try:
            folder.rmdir()
        except OSError:
            return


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
    listener = None
    if cfg.ready_listen and execute:
        from modelharbor.agent.listener import ReadyListener
        listener = ReadyListener(cfg.ready_listen, agent.client, roots=cfg.roots,
                                 berth_token=os.environ.get("MODELHARBOR_BERTH_TOKEN")).start()
    elif cfg.ready_listen:
        log.info("dry run: the ready listener is not started (it creates move requests)")
    if not execute:
        log.info("dry run: pinging and showing the job it would claim; add --execute")
    try:
        agent.run()
    finally:
        if listener is not None:
            listener.stop()
    return 0


def cmd_ready(a: argparse.Namespace, command: list[str]) -> int:
    """No token is read here: `ready` runs as the engine's account and only talks to the
    agent daemon on loopback."""
    from modelharbor.agent import ready as rd
    from modelharbor.agent.config import parse_listen

    if not command:
        rd.say("give the engine command after --")
        return rd.EXIT_USAGE
    if not a.health_path.startswith("/"):
        rd.say("--health-path must start with /")
        return rd.EXIT_USAGE
    try:
        if a.daemon:
            address = parse_listen(a.daemon, "--daemon")
        else:
            cfg = load_config(Path(a.config) if a.config else None)
            if cfg.ready_listen is None:
                rd.say(f"`ready_listen` is not set in {cfg.source}: the agent daemon does not "
                       "listen for ready requests")
                return rd.EXIT_DAEMON
            address = cfg.ready_listen
    except ConfigError as e:
        rd.say(str(e))
        return rd.EXIT_USAGE
    opts = rd.Options(alias=a.alias, command=command, port=a.port, host=a.host,
                      health_path=a.health_path, timeout_s=a.timeout, poll_s=a.poll, hold=a.hold)
    stop, codes = threading.Event(), {}
    rd.install_stop(stop, codes)
    code = rd.ready(opts, rd.Daemon(address), stop)
    # A stream llama-swap no longer reads must not turn the code into 120 at exit.
    rd.settle_streams()
    return codes.get("signal", code)


def build_parser() -> argparse.ArgumentParser:
    """The command's grammar. `ready`'s options are read back out of a llama-swap `cmd` by
    agent/engines/swap.py, whose option sets a test checks against this parser."""
    p = argparse.ArgumentParser(prog="modelharbor-agent",
                                description="Run approved ModelHarbor transfer jobs here")
    p.add_argument("--config", help="agent.yml (default: MODELHARBOR_AGENT_CONFIG or the "
                                    "system location)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {buildinfo.THIS.text()}",
                   help="print the version and the commit it was built from")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="check the config, the service and each tier: reach, read "
                                 "and write (a probe file is created and deleted)")
    init = sub.add_parser("init-tier", help="write a tier's marker")
    init.add_argument("name")
    init.add_argument("--execute", action="store_true")
    init.add_argument("--replace", action="store_true",
                      help="write the marker although the tier's marker was written "
                           "elsewhere before: this folder is the tier's storage now")
    run = sub.add_parser("run", help="claim and run jobs")
    run.add_argument("--execute", action="store_true")
    rdy = sub.add_parser("ready", help="make an alias ready on the serving tier, then run "
                                       "the command after --",
                         usage="%(prog)s <alias> [--hold] [--port PORT] [options] -- <command...>")
    rdy.add_argument("alias")
    rdy.add_argument("--hold", action="store_true",
                     help="stay alive after a successful start command until stopped")
    rdy.add_argument("--port", type=int, help="the engine's port (llama-swap's ${PORT}): "
                                              "health answers go there while waiting")
    rdy.add_argument("--host", default="127.0.0.1", help="the address to answer on "
                                                         "(default 127.0.0.1)")
    rdy.add_argument("--health-path", default="/health",
                     help="llama-swap's checkEndpoint (default /health)")
    rdy.add_argument("--timeout", type=float, help="limit the wait for the serving copy in seconds")
    rdy.add_argument("--poll", type=float, default=2.0, help="seconds between checks")
    rdy.add_argument("--daemon", help="the daemon's ready_listen address (default: read "
                                      "from agent.yml)")
    return p


HTTP_LOGGERS = ("httpx", "httpcore")


def quiet_http(verbose: bool) -> None:
    """Every subcommand logs its own lines only (issue 156; `run` and the others decided
    2026-12-14): the HTTP client's per-request lines (request addresses, at INFO) only
    with -v. The agent's own INFO lines stay."""
    for name in HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG if verbose else logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    p = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "ready" in argv and "--" in argv[argv.index("ready"):]:
        cut = argv.index("--", argv.index("ready"))
        argv, command = argv[:cut], argv[cut + 1:]
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    quiet_http(a.verbose)
    if a.cmd == "ready":
        return cmd_ready(a, command)
    try:
        cfg = load_config(Path(a.config) if a.config else None)
        secrets = load_secrets()
        if a.cmd == "check":
            return cmd_check(cfg, secrets)
        if a.cmd == "init-tier":
            return cmd_init_tier(cfg, secrets, a.name, a.execute, replace=a.replace)
        return cmd_run(cfg, secrets, a.execute)
    except ConfigError as e:
        print(f"modelharbor-agent: {e}", file=sys.stderr)
        return 2
    except (Unreachable, Refused) as e:
        print(f"modelharbor-agent: the service: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
