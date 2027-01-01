"""Reading the engines on an agent's machine (docs/host-agent.md, step 10).

One small adapter per engine type, each with one job: read the engine over localhost and
say what it has loaded. No database. An engine that does not answer is reported as not
reachable, never as "nothing loaded".

A report is a plain dict, sent as it is to POST /api/agent/engines:

    {"name": "llama", "type": "llama-server", "loads": "at-start", "reachable": true,
     "profile": "/path/to/profile.yml" | None,
     "url": "http://127.0.0.1:8002", "ui_url": "http://127.0.0.1:8002" | None,
     "activity": "api",
     "capabilities": {"version": 1, "can": {"loaded": true, "requests": false, ...}},
     "models": [{"model": "<as the engine names it>", "tier": "mac-ssd" | None,
                 "dir": "hf/owner/repo" | None, "file": "model.gguf" | None,
                 "alias": "coder-large" | None,
                 "loaded": true, "busy": false, "backend": "llama-server" | None,
                 "requests": 3 | None, "tokens_in": 0, "tokens_out": 0}]}

`alias` is optional (llama-swap only, no protocol bump): the alias a model's `cmd` makes
ready with `modelharbor-agent ready <alias> -- <command>`. The service ties a model to an
artifact by `tier` and `dir` first, and by `alias` only when they name no copy.

`view` is optional too (an engine that names folders, issue 268): the name of the view the
model was listed under, when `dir` is the build folder that view shows.

`loading` is optional: true for a model still being loaded. It counts as loaded (`loaded` is
true too), but nothing says yet that the engine can load it.

`behind` is optional (Berth only, no protocol bump): the engines it has, as
{"name", "type", "reachable", "others": [{"model", "tier", "dir", "file", "view"}] | None}.
`others` are models in an engine's memory that Berth did not load; None: not known. An older
Berth does not say, and the key is then left out.

`requests` and the token counts are differences since the previous read. `requests` is
None when the engine has no request counter; the token counts are then still sent (0 when
the engine has no token counters either), and the service estimates use from them.

`capabilities` says what this agent can read from the engine, or do to it, as its last
answer showed: true, false (not supported), or left out (not known). `loaded`: which models
are loaded; `busy`: whether one is serving now; `requests` and `tokens`: counters;
`backend`: which engine really runs each model; `refresh`: have it reread its model folder
(false behind a front door, which does that itself).
A name may be added without a new version; the version goes up when a name's meaning
changes, and the service reads no version it does not know. Loading and unloading are not
listed: no agent does either.

`backend` names the engine that runs the model where the engine's answer shows it. One that
may hand a model to another engine without saying so reports None.
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any
from urllib.parse import urlsplit

import httpx

from modelharbor.agent.views import is_view_path, source_of
from modelharbor.listen import is_loopback

DEFAULT_LOADS = {"lm-studio": "itself", "omlx": "itself", "llama-swap": "itself",
                 "berth": "itself",
                 "mlx-serve": "itself",
                 "llama-server": "at-start", "splash": "at-start", "basalt": "at-start"}


CAPABILITIES_VERSION = 1
# One read at a time: a read that puts the counters back must not undo another one's.
_READING = threading.Lock()


@dataclass
class Engine:
    name: str
    type: str
    url: str
    loads: str | None = None
    profile: str | None = None
    models: dict[str, str] = field(default_factory=dict)  # engine id -> tier-relative folder
    key_env: str | None = None  # the environment variable holding its admin key
    config: str | None = None   # llama-swap: its config file, read for each model's `cmd`
    model_dir: str | None = None   # mlx-serve: the folder it was given as --model-dir
    # Its web UI, for the Engines page's link (issue 139). Only reported, never called.
    ui_url: str | None = None
    # The `berth` engine on this agent that sends this engine its requests: a model both
    # report is one load, and this agent never has the engine reread its folder.
    front_door: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Engine:
        kind = str(data["type"])
        return cls(name=str(data["name"]), type=kind, url=str(data["url"]).rstrip("/"),
                   loads=data.get("loads") or DEFAULT_LOADS.get(kind),
                   profile=data.get("profile"), models=dict(data.get("models") or {}),
                   key_env=data.get("key_env"),
                   config=None if data.get("config") is None else str(data["config"]),
                   model_dir=str(data.get("model_dir") or "").strip() or None,
                   ui_url=str(data.get("ui_url") or "").strip() or None,
                   front_door=str(data.get("front_door") or "").strip() or None)

    @property
    def key(self) -> str | None:
        return os.environ.get(self.key_env) if self.key_env else None


def locate(path: str | None, roots: Mapping[str, Path], *,
           directory: bool = False) -> tuple[str, str, str | None] | None:
    """A path as (tier, relative folder, file name or None for a directory) when it is
    under one of the agent's tier roots. The folder is the library folder hf/<owner>/<repo>
    when the file is in that layout, else the file's own folder. The path of a view gives the
    build folder its links lead to."""
    if not path:
        return None
    candidate = PurePath(path)
    for tier, root in roots.items():
        try:
            rel = PurePath(os.path.normcase(str(candidate))).relative_to(
                PurePath(os.path.normcase(str(root))))
        except ValueError:
            continue
        # Use the original case of the path for the folder names.
        parts = candidate.parts[len(candidate.parts) - len(rel.parts):]
        if not parts:
            return None
        if directory:
            folder = "/".join(parts)
            # A view stands for the build it shows. One that does not say which stays under
            # its own path, where no copy is: an unknown model, so the guard stays in force.
            return tier, (is_view_path(folder) and source_of(root, folder)) or folder, None
        if len(parts) >= 4 and parts[0].lower() == "hf":
            folder, file = "/".join(parts[:3]), "/".join(parts[3:])
        else:
            folder, file = "/".join(parts[:-1]), parts[-1]
        return tier, folder, file
    return None


def by_id(engine: Engine, model_id: str) -> tuple[str | None, str | None]:
    """A model the engine names only by id, mapped through `models` in agent.yml to a
    folder as `tier:folder` or `folder` (the tier is then unknown)."""
    target = engine.models.get(model_id)
    if not target:
        return None, None
    tier, _, folder = target.partition(":")
    return (tier, folder) if folder else (None, tier)


Adapter = Callable[[Engine, Mapping[str, Path], httpx.Client], dict]
ADAPTERS: dict[str, Adapter] = {}


def adapter(kind: str) -> Callable[[Adapter], Adapter]:
    def register(fn: Adapter) -> Adapter:
        ADAPTERS[kind] = fn
        return fn
    return register


def _load_adapters() -> None:
    # Imported for their @adapter registrations.
    from modelharbor.agent.engines import adapters  # noqa: F401


def read(engine: Engine, roots: Mapping[str, Path], http: httpx.Client | None = None,
         counters: bool = True) -> dict:
    """One engine's report. Never raises: an engine that cannot be read is not reachable.
    With counters False the read leaves the usage counters' baseline where it was."""
    _load_adapters()
    # `url`, `ui_url` and `activity` describe the engine endpoint for the Engines page; every
    # adapter built so far reads the engine's API (none reads a log file yet).
    base = {"name": engine.name, "type": engine.type, "loads": engine.loads,
            "profile": engine.profile, "url": engine.url, "ui_url": engine.ui_url,
            "front_door": engine.front_door, "activity": "api", "models": []}
    fn = ADAPTERS.get(engine.type)
    if fn is None:
        return {**base, "reachable": False, "error": f"no adapter for {engine.type}"}
    client = http or httpx.Client(timeout=5)
    try:
        from modelharbor.agent.engines.adapters import counters_unchanged
        with _READING, contextlib.nullcontext() if counters else counters_unchanged():
            out = fn(engine, roots, client)
    except Exception as e:  # a broken adapter or engine reads as not reachable
        return {**base, "reachable": False, "error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        if http is None:
            client.close()
    can = dict(out["capabilities"])
    if engine.front_door and can.get("refresh"):
        can["refresh"] = False   # the front door's to do (refresh_omlx)
    return {**base, "reachable": True, **out,
            "capabilities": {"version": CAPABILITIES_VERSION, "can": can}}


def read_all(engines: list[dict], roots: Mapping[str, Path],
             http: httpx.Client | None = None, counters: bool = True) -> list[dict]:
    return [read(Engine.from_dict(e), roots, http, counters) for e in engines]


def _no_requests(data: dict) -> bool:
    for key in ("active_requests", "waiting_requests", "total_active_requests",
                "total_waiting_requests"):
        count = data.get(key, 0)
        if type(count) is not int or count != 0:
            return False
    return True


def _idle(models: object, activity: object) -> bool:
    """Positive evidence only. The monitoring adapter tolerates missing fields, but
    an unreadable or unfamiliar response must never authorize an unload."""
    rows = models.get("models") if isinstance(models, dict) else models
    if not isinstance(rows, list) or not isinstance(activity, dict):
        return False
    if not _no_requests(activity) or (isinstance(models, dict) and not _no_requests(models)):
        return False
    for row in rows:
        if not isinstance(row, dict) or row.get("loaded") is not False or not _no_requests(row):
            return False
        if any(row.get(key, False) is not False for key in ("is_loaded", "is_loading", "busy")):
            return False
        if any(row.get(key, "unloaded") != "unloaded" for key in ("state", "status")):
            return False
    if any(activity.get(key, []) != [] for key in (
        "loaded_models", "loaded", "running", "active", "requests", "in_flight"
    )):
        return False
    active = activity.get("active_models")
    if isinstance(active, dict):
        return active.get("models") == [] and _no_requests(active)
    return "active_models" not in activity and activity.get("loaded_models") == []


def refresh_omlx(engine: Engine, *, immediate: bool, http: httpx.Client | None = None) -> bool:
    """Only the operator's one-shot approval allows a reload without a fresh idle check.
    Nothing allows one behind a front door: a reload unloads what it is serving there."""
    if engine.type != "omlx" or engine.front_door:
        return False
    client = http or httpx.Client(timeout=5)
    headers = {"Authorization": f"Bearer {engine.key}"} if engine.key else {}
    base = engine.url + "/admin/api/"
    try:
        if not immediate:
            activity = client.get(base + "activity", headers=headers).raise_for_status().json()
            models = client.get(base + "models", headers=headers).raise_for_status().json()
            if not _idle(models, activity):
                return False
        client.post(base + "reload", headers=headers).raise_for_status()
        return True
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return False
    finally:
        if http is None:
            client.close()


def clear_to_change(read: Callable[[], list[dict]],
                    ask: Callable[[list[dict], list[str]], tuple[str | None, list[str]]],
                    engines: list[dict],
                    by_user: bool = False) -> tuple[str | None, list[dict]]:
    """The last check before serving files change, for either agent: read the engines and
    ask the service. When it names aliases, have the front door release them, then read and
    ask again, since a model may have been loaded meanwhile. An alias the front door has
    loaded is released only for an action the user started (`by_user`). Returns why the files must
    stay as they are, or None, and the last read."""
    reports = read()
    reason, aliases = ask(reports, [])
    if aliases:
        loads = [(r["name"], m) for r in reports if r.get("type") == "berth"
                 for m in r.get("models") or [] if m.get("loaded") and m.get("alias") in aliases]
        if loads and not by_user:
            return f"{loads[0][0]} has {loads[0][1]['alias']} loaded", reports
        reason = release(engines, aliases,
                         {m["alias"] for _, m in loads if m.get("resident") is True})
        if reason is None:
            reports = read()
            reason, _ = ask(reports, aliases)
    return reason, reports


def release(engines: list[dict], aliases: list[str], resident: Collection[str] = (),
            http: httpx.Client | None = None) -> str | None:
    """Ask every front door in `engines` to release `aliases` (`POST /v1/release`, its
    docs/hook-contract.md). None only when each one answered `released` for each alias;
    else the reason, for the user to read. Afterwards it no longer uses the paths it kept
    for them while the service gives no answer, until prepare says `ready` (issue 276).
    `resident`: aliases the state just read shows as resident, so that a refusal says what
    the user can do. The front door's own reason is only shown, never read for that."""
    doors = [e for e in map(Engine.from_dict, engines) if e.type == "berth"]
    if not doors:
        return "this agent lists no front door to ask for a release"
    # It answers within about 3 seconds. The token goes to loopback only, never a proxy.
    client = http or httpx.Client(timeout=10, trust_env=False)
    try:
        for door in doors:
            endpoint = urlsplit(door.url)
            if (endpoint.scheme != "http" or not is_loopback(endpoint.hostname or "")
                    or not door.key):
                return f"{door.name} needs a loopback HTTP address and a hook token"
            for alias in aliases:
                if reason := _release(client, door, alias, alias in resident):
                    return reason
    finally:
        if http is None:
            client.close()
    return None


def _release(client: httpx.Client, door: Engine, alias: str, resident: bool) -> str | None:
    try:
        r = client.post(f"{door.url}/v1/release", json={"alias": alias},
                        headers={"Authorization": f"Bearer {door.key}"})
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        return f"{door.name} did not answer the release of {alias} ({type(e).__name__})"
    try:
        body = r.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    if r.status_code == 200 and body.get("state") == "released":
        return None
    if (r.status_code == 409 and body.get("state") == "refused"
            and isinstance(body.get("reason"), str) and body["reason"].strip()):
        # What to do comes first: the service cuts a long reason at its end.
        hint = (f"{alias} is resident in {door.name}: unload it there, or clear its resident "
                "mark. " if resident else "")
        said = " ".join(body["reason"].split())
        return f"{hint}{door.name} does not release {alias}: {said}"[:300]
    return f"{door.name} did not release {alias} (HTTP {r.status_code})"


def loaded_under(reports: list[dict], tier: str, folder: str,
                 alias: str | None = None) -> bool:
    """True when a fresh report has a model loaded whose files are in `folder` on `tier`,
    or, given the copy's `alias`, one an engine started through `modelharbor-agent ready`
    for that alias (fail safe: either is enough, whichever revision of the alias the engine
    loaded). An engine that could not be read adds nothing here: whether that holds the job is
    the service's to say (tiers/engines.fresh_guard), which has its last report. So is Berth:
    it names exact revisions, which only the service knows."""
    for r in reports:
        if not r.get("reachable", False) or r.get("type") == "berth":
            continue
        for m in r.get("models") or []:
            if not m.get("loaded"):
                continue
            if m.get("tier") == tier and \
                    (m.get("dir") or "").lower() == folder.strip("/").lower():
                return True
            if alias and m.get("alias") == alias:
                return True
    return False
