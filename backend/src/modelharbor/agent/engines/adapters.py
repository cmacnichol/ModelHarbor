"""Engine adapters, one per engine type. Each reads its engine over localhost and returns
the `models` and `capabilities` parts of a report (see modelharbor.agent.engines).

See docs/host-agent.md for the versions checked against live engines. Parsing
is lenient: a missing field falls back to a default, but an engine that did not answer
raises, so that the caller reports it as not reachable rather than as "nothing loaded".
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePath, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

from modelharbor.agent.engines import Engine, adapter, by_id, locate
from modelharbor.agent.engines.swap import config_commands, ready_alias
from modelharbor.agent.views import is_view_path, name_in
from modelharbor.listen import is_loopback
from modelharbor.sources.variants import is_projector

# ---------------------------------------------------------------- counters

# engine name -> model -> last cumulative (requests, tokens in, tokens out); None: never read
_LAST: dict[str, dict[str, tuple[int | None, int | None, int | None]]] = {}
# engine name -> highest activity id seen (llama-swap)
_LAST_ACTIVITY: dict[str, int] = {}
# engine name -> id of a load it lists -> its last request time (Berth)
_LAST_REQUEST: dict[str, dict[str, Any]] = {}
# engine name -> (when Berth started, (alias, revision) -> its request count) (Berth)
_LAST_COUNTS: dict[str, tuple[str, dict[tuple[str, str], int]]] = {}
_LOCK = threading.Lock()


@contextlib.contextmanager
def counters_unchanged():
    """A read that does not move the counter baseline: the fresh read before a removal
    must not swallow differences the next engine report would send."""
    with _LOCK:
        last = {k: dict(v) for k, v in _LAST.items()}
        activity = dict(_LAST_ACTIVITY)
        asked = {k: dict(v) for k, v in _LAST_REQUEST.items()}
        counts = dict(_LAST_COUNTS)     # each value is replaced, never changed
    try:
        yield
    finally:
        with _LOCK:
            _LAST.clear()
            _LAST.update(last)
            _LAST_ACTIVITY.clear()
            _LAST_ACTIVITY.update(activity)
            _LAST_REQUEST.clear()
            _LAST_REQUEST.update(asked)
            _LAST_COUNTS.clear()
            _LAST_COUNTS.update(counts)


def reset_counters() -> None:
    """Forget every engine's last counters (tests, or an agent restart)."""
    with _LOCK:
        _LAST.clear()
        _LAST_ACTIVITY.clear()
        _LAST_REQUEST.clear()
        _LAST_COUNTS.clear()


def _delta(engine: Engine, model: str, requests: int | None, tokens_in: int | None,
           tokens_out: int | None) -> tuple[int | None, int, int]:
    """Differences since the previous read of this engine's model.

    The first read reports 0, not the engine's lifetime totals, and so does a counter
    seen for the first time. A counter missing from one read (None) keeps its last value
    as the baseline, so its total is not counted as new when it comes back. When any
    counter went down the engine restarted: every counter reports its new value, counted
    from zero. `requests` stays None when the engine has no request counter; the tokens
    are still reported (the service counts their growth as use, issue 105)."""
    cur = (requests, tokens_in, tokens_out)
    with _LOCK:
        prev = _LAST.setdefault(engine.name, {}).get(model)
        _LAST[engine.name][model] = cur if prev is None else \
            (_keep(requests, prev[0]), _keep(tokens_in, prev[1]), _keep(tokens_out, prev[2]))
    if prev is None:
        return (None if requests is None else 0), 0, 0
    restarted = any(n is not None and p is not None and n < p
                    for n, p in zip(cur, prev, strict=True))

    def diff(new: int | None, old: int | None) -> int:
        if new is None or old is None:
            return 0
        return new if restarted else new - old

    return (None if requests is None else diff(requests, prev[0]),
            diff(tokens_in, prev[1]), diff(tokens_out, prev[2]))


def _from_zero(engine: Engine, model: str) -> None:
    """The model has no process: the next one's token counts start at zero, so all of them
    are new use."""
    with _LOCK:
        _LAST.setdefault(engine.name, {})[model] = (None, 0, 0)


def _keep(new: int | None, old: int | None) -> int | None:
    return old if new is None else new


# ---------------------------------------------------------------- helpers

def _get(http: httpx.Client, url: str, headers: Mapping[str, str] | None = None,
         params: Mapping[str, str] | None = None) -> Any:
    r = http.get(url, headers=dict(headers or {}), params=dict(params or {}))
    r.raise_for_status()
    return r.json()


def _get_text(http: httpx.Client, url: str, headers: Mapping[str, str] | None = None,
              params: Mapping[str, str] | None = None) -> str:
    r = http.get(url, headers=dict(headers or {}), params=params)
    r.raise_for_status()
    return r.text


def _is_status(e: httpx.HTTPError, *codes: int) -> bool:
    return isinstance(e, httpx.HTTPStatusError) and e.response.status_code in codes


def _int(v: Any) -> int | None:
    try:
        return None if v is None or isinstance(v, bool) else int(v)
    except (TypeError, ValueError):
        return None


def _first(d: Mapping[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def _items(data: Any, *keys: str) -> list[dict]:
    """The list of entries in a response that is either a list or a dict holding one."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
            if isinstance(v, dict):  # {"<id>": {...}}
                return [{"id": name, **x} for name, x in v.items() if isinstance(x, dict)]
    return []


def _entry(engine: Engine, roots: Mapping[str, Path], model: str, path: str | None,
           loaded: bool, busy: bool, requests: int | None = None,
           tokens_in: int | None = None, tokens_out: int | None = None,
           *, directory: bool = False, backend: str | None = None,
           loading: bool = False) -> dict:
    """One model of a report: located by its path where the engine gives one under a tier
    root, else by the id map in agent.yml."""
    tier = folder = file = None
    found = locate(path, roots, directory=directory)
    if found:
        tier, folder, file = found
    else:
        tier, folder = by_id(engine, model)
        if path and folder is None and not directory:
            file = PurePath(path).name
    r, ti, to = _delta(engine, model, requests, tokens_in, tokens_out)
    entry = {"model": model, "tier": tier, "dir": folder, "file": file,
             "loaded": bool(loaded), "busy": bool(busy), "backend": backend,
             "requests": r, "tokens_in": ti, "tokens_out": to}
    # An id mapping alone cannot prove that oMLX discovered the folder.
    if directory and found:
        entry["discovered"] = True
        if (view := name_in(path or "")) and not is_view_path(folder or ""):
            entry["view"] = view
    if loaded and loading:   # counted as loaded, but it may still fail
        entry["loading"] = True
    return entry


def _can(loaded: bool = True, busy: bool | None = False, requests: bool | None = False,
         tokens: bool | None = False, backend: bool = False, refresh: bool = False,
         ) -> dict[str, bool]:
    """What can be read from an engine or done to it; None (not known) is left out."""
    said = {"loaded": loaded, "busy": busy, "requests": requests, "tokens": tokens,
            "backend": backend, "refresh": refresh}
    return {k: v for k, v in said.items() if v is not None}


_LOADED_WORDS = {"loaded", "ready", "running", "active", "loading", "starting"}


def _state_loaded(v: Any) -> bool:
    """A state field read as loaded. A model being loaded counts as loaded (fail safe)."""
    if isinstance(v, bool):
        return v
    if isinstance(v, dict):
        return _state_loaded(_first(v, "value", "state", "status"))
    return str(v or "").strip().lower() in _LOADED_WORDS


def _state_loading(v: Any) -> bool:
    if isinstance(v, dict):
        return _state_loading(_first(v, "value", "state", "status"))
    return str(v or "").strip().lower() in ("loading", "starting")


# ---------------------------------------------------------------- Prometheus text

_METRIC = re.compile(r'^([A-Za-z_:][\w:]*)(\{[^}]*\})?\s+(\S+)')


def _prometheus(text: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    out: dict[str, list[tuple[dict[str, str], float]]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _METRIC.match(line.strip())
        if not m:
            continue
        labels = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or ""))
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        out.setdefault(m.group(1), []).append((labels, value))
    return out


def _metric(metrics: Mapping[str, list[tuple[dict[str, str], float]]], *names: str,
            model: str | None = None) -> int | None:
    """The sum of the first named metric found, for one model's label where given."""
    for name in names:
        for key in (name, name.replace(":", "_")):
            rows = metrics.get(key)
            if not rows:
                continue
            if model is not None and any("model" in labels for labels, _ in rows):
                rows = [(labels, v) for labels, v in rows if labels.get("model") == model]
                if not rows:
                    continue
            return int(sum(v for _, v in rows))
    return None


# ---------------------------------------------------------------- lm-studio

@adapter("lm-studio")
def lm_studio(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """LM Studio's REST API. From the docs; unverified against a live engine.

    GET /api/v1/models: {"models": [{"key", "path"?, "loaded_instances": [...]}]}; a model
    with a non-empty `loaded_instances` is loaded. Older builds (v1 answers 404):
    GET /api/v0/models: {"data": [{"id", "path"?, "state": "loaded" | "not-loaded"}]}.
    Models are named by key; a `path` is located under the tier roots when given, else the
    key is mapped through `models:`. No counters, no busy state.
    """
    try:
        data = _get(http, f"{engine.url}/api/v1/models")
        rows = _items(data, "models", "data")
        models = []
        for m in rows:
            key = str(_first(m, "key", "id", "model_key") or "")
            if key:
                models.append(_entry(engine, roots, key, _first(m, "path", "model_path"),
                                     bool(m.get("loaded_instances")), False))
        return {"models": models, "capabilities": _can()}
    except httpx.HTTPError as e:
        if not _is_status(e, 404):
            raise
    data = _get(http, f"{engine.url}/api/v0/models")
    models = []
    for m in _items(data, "data", "models"):
        key = str(_first(m, "id", "key") or "")
        if key:
            models.append(_entry(engine, roots, key, _first(m, "path", "model_path"),
                                 str(m.get("state", "")).lower() == "loaded", False))
    return {"models": models, "capabilities": _can()}


# ---------------------------------------------------------------- llama-server

def _slot_busy(slot: Mapping[str, Any]) -> bool:
    if "is_processing" in slot:
        return bool(slot["is_processing"])
    state = slot.get("state")
    return bool(state) and state not in ("idle", 0, "0")  # older builds: 0 idle, 1 busy


def _llama_metrics(engine: Engine, http: httpx.Client, headers: Mapping[str, str],
                   model: str | None = None) -> dict | None:
    """The metrics, of one model behind a router when `model` is given. The router is told
    not to load it: it may have been unloaded since it was listed."""
    params = None if model is None else {"model": model, "autoload": "false"}
    try:
        return _prometheus(_get_text(http, f"{engine.url}/metrics", headers, params))
    except httpx.HTTPError as e:
        if isinstance(e, httpx.HTTPStatusError):
            return None  # started without --metrics
        raise


@adapter("llama-server")
def llama_server(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """llama.cpp's llama-server. From its docs and source; router mode run with build 13735.

    Every call carries the key named by `key_env` as a bearer token (--api-key).

    Router mode is told apart by GET /models listing entries with a `status`
    ({"data": [{"id", "status": {"value": "loaded" | "loading" | "unloaded" | ..., "args":
    [...]}}]}). It answers GET /metrics only for a named model, so each loaded one is asked,
    and busy comes from there alone: GET /slots counts as work to llama.cpp, so it would
    keep an idle model from going to sleep.

    Otherwise one model: GET /props gives `model_path` (and `model_alias`), GET /slots
    a list of slots with `is_processing` (older: `state` 0/1); /slots answering 501 (turned
    off) leaves busy to the `requests_processing` metric. GET /metrics (Prometheus text,
    with --metrics): `llamacpp:prompt_tokens_total`, `llamacpp:tokens_predicted_total`,
    and `llamacpp:requests_total` when a build has it (otherwise `requests` is None and
    only the token differences are reported; b13171 and Homebrew 1.1.1 have no
    requests_total).
    """
    headers = {"Authorization": f"Bearer {engine.key}"} if engine.key else {}
    router: list[dict] = []
    try:
        listed = _items(_get(http, f"{engine.url}/models", headers), "data", "models")
        router = [m for m in listed if "status" in m or "state" in m]
    except httpx.HTTPError as e:
        if not isinstance(e, httpx.HTTPStatusError):
            raise
    except ValueError:
        pass  # not JSON: not router mode
    if router:
        return _llama_router(engine, roots, http, headers, router)

    props = _get(http, f"{engine.url}/props", headers)
    if not isinstance(props, dict):
        raise ValueError("llama-server /props did not answer with an object")
    metrics = _llama_metrics(engine, http, headers)

    def has(*names: str) -> bool:
        return metrics is not None and _metric(metrics, *names) is not None

    path = _first(props, "model_path", "model")
    name = str(_first(props, "model_alias", "model_path", "model") or engine.name)
    busy, sees_busy = False, True
    try:
        slots = _get(http, f"{engine.url}/slots", headers)
        busy = any(_slot_busy(s) for s in _items(slots, "slots"))
    except httpx.HTTPStatusError:
        sees_busy = has("llamacpp:requests_processing")
        if metrics:
            busy = (_metric(metrics, "llamacpp:requests_processing") or 0) > 0
    req = tin = tout = None
    if metrics:
        req = _metric(metrics, "llamacpp:requests_total")
        tin = _metric(metrics, "llamacpp:prompt_tokens_total")
        tout = _metric(metrics, "llamacpp:tokens_predicted_total")
    return {"models": [_entry(engine, roots, name, path, True, busy, req, tin, tout,
                              backend=engine.type)],
            "capabilities": _can(
                busy=sees_busy, requests=has("llamacpp:requests_total"), backend=True,
                tokens=has("llamacpp:prompt_tokens_total",
                           "llamacpp:tokens_predicted_total"))}


def _llama_router(engine: Engine, roots: Mapping[str, Path], http: httpx.Client,
                  headers: Mapping[str, str], listed: list[dict]) -> dict:
    """llama-server in router mode, from what GET /models listed."""
    models: list[dict] = []
    read: list[dict] = []  # the metrics of each loaded model; empty: it gave none
    for m in listed:
        mid = str(_first(m, "id", "name", "model") or "")
        if not mid:
            continue
        state = _first(m, "status", "state")
        loaded, loading = _state_loaded(state), _state_loading(state)
        path = _first(m, "path", "model_path")
        args = state.get("args") if isinstance(state, dict) else None
        if path is None and isinstance(args, list):
            path = _model_arg(args)
        req = tin = tout = None
        busy = False
        if loaded and not loading:
            metrics = _llama_metrics(engine, http, headers, mid) or {}
            read.append(metrics)
            req = _metric(metrics, "llamacpp:requests_total")
            tin = _metric(metrics, "llamacpp:prompt_tokens_total")
            tout = _metric(metrics, "llamacpp:tokens_predicted_total")
            busy = (_metric(metrics, "llamacpp:requests_processing") or 0) > 0
        models.append(_entry(engine, roots, mid, path, loaded, busy, req, tin, tout,
                             backend=engine.type, loading=loading))
        if isinstance(state, dict) and state.get("value") == "unloaded":
            _from_zero(engine, mid)

    def has(*names: str) -> bool | None:
        """Whether these counters are there; None with no loaded model to ask."""
        return any(_metric(x, *names) is not None for x in read) if read else None

    return {"models": models, "capabilities": _can(
        busy=has("llamacpp:requests_processing"), requests=has("llamacpp:requests_total"),
        backend=True,
        tokens=has("llamacpp:prompt_tokens_total", "llamacpp:tokens_predicted_total"))}


def _model_arg(args: Iterable[str]) -> str | None:
    """The model path in a llama-server command line (-m / --model)."""
    args = list(args)
    for i, a in enumerate(args):
        if a in ("-m", "--model") and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--model="):
            return a.split("=", 1)[1]
    return None


# ---------------------------------------------------------------- omlx

def _omlx_ids(entries: Iterable[Any]) -> set[str]:
    ids = set()
    for e in entries:
        if isinstance(e, str):
            ids.add(e)
        elif isinstance(e, dict):
            v = _first(e, "model", "model_id", "id", "name")
            if v:
                ids.add(str(v))
    return ids


_PART = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)


def _omlx_gguf(path: str, roots: Mapping[str, Path]) -> str | None:
    """Identify the model in an external oMLX gguf/<model> directory: its one weight, or the
    first part of a split one, whose parts are all in `split/` (its gguf.py, read at 0.8.9).

    Every GGUF must link to the same managed folder. A projector alone, competing weights, a
    part that is missing or an unreadable link must leave the loaded model unidentified.
    """
    folder = Path(path)
    if (not folder.is_absolute() or folder.parent.name.lower() != "gguf"
            or folder.drive.startswith("\\\\") or ".." in folder.parts):
        return None
    weights: list[str] = []
    parts: list[tuple[int, int, str]] = []   # (its number, how many there are, path)
    owner: tuple[str, str] | None = None
    try:
        split = folder / "split"
        for link in (*folder.iterdir(), *(split.iterdir() if split.is_dir() else ())):
            if link.suffix.lower() != ".gguf":
                continue
            if not link.is_symlink():
                return None
            target = link.resolve(strict=True)
            if target.suffix.lower() != ".gguf" or not target.is_file():
                return None
            found = locate(str(target), roots)
            if not found or (owner and owner != found[:2]):
                return None
            owner = found[:2]
            if link.parent == split:
                if not (part := _PART.search(target.name)):
                    return None
                parts.append((int(part[1]), int(part[2]), str(target)))
            elif not is_projector(target.name):
                weights.append(str(target))
    except (OSError, RuntimeError, ValueError):
        return None
    parts.sort()
    if parts and [p[:2] for p in parts] == [(n, len(parts)) for n in range(1, len(parts) + 1)]:
        weights.append(parts[0][2])
    elif parts:
        return None
    return weights[0] if len(weights) == 1 else None


@adapter("omlx")
def omlx(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """oMLX's admin API, with the main key as a bearer token. On 0.8.6rc2 model_path is
    the model folder and active_models.models contains per-model activity (issue 181).

    GET /admin/api/models: a list (or {"models": [...]}) of {"id", "path"?, "loaded" |
    "state" | "status"}. GET /admin/api/activity: `loaded`/`loaded_models` (adds to the
    load state) and `running`/`active`/`requests` (entries naming a model: busy).
    GET /admin/api/stats?scope=session&model=<id>: `requests`/`total_requests`,
    `prompt_tokens`/`input_tokens`, `completion_tokens`/`output_tokens`. Activity and
    stats are optional; the models call must answer. Nothing here says which engine runs a
    model (oMLX may start another one for it), so no backend is reported.
    """
    headers = {"Authorization": f"Bearer {engine.key}"} if engine.key else {}
    rows = _items(_get(http, f"{engine.url}/admin/api/models", headers), "models", "data")
    loaded_ids: set[str] = set()
    loading_ids = {str(_first(m, "id", "model_id", "name")) for m in rows if m.get("is_loading")}
    busy_ids: set[str] = set()
    sees_busy = False
    try:
        act = _get(http, f"{engine.url}/admin/api/activity", headers)
        if isinstance(act, dict):
            sees_busy = True
            loaded_ids = _omlx_ids(_first(act, "loaded_models", "loaded") or [])
            busy_ids = _omlx_ids(_first(act, "running", "active", "requests",
                                        "in_flight") or [])
            for item in _items(act.get("active_models"), "models"):
                mid = str(_first(item, "id", "model_id", "name") or "")
                if not mid:
                    continue
                loaded_ids.add(mid)
                if item.get("is_loading"):
                    loading_ids.add(mid)
                if (item.get("is_loading") or (_int(item.get("active_requests")) or 0) > 0
                        or (_int(item.get("waiting_requests")) or 0) > 0):
                    busy_ids.add(mid)
    except (httpx.HTTPStatusError, ValueError):
        pass
    # A model may have appeared since the models call. Keep the activity in the report
    # even without a path, so an unknown load still guards the serving tier.
    listed = {str(_first(m, "id", "model_id", "name")) for m in rows}
    rows.extend({"id": mid} for mid in sorted((loaded_ids | busy_ids) - listed))
    models = []
    counted: list[tuple[bool, bool]] = []   # (requests, tokens) counters, per model asked
    for m in rows:
        mid = str(_first(m, "id", "model_id", "name") or "")
        if not mid:
            continue
        state = _first(m, "loaded", "is_loaded", "state", "status")
        loaded = _state_loaded(state) or mid in loaded_ids
        # Loaded for sure only when nothing says it is still being loaded, and its own state,
        # where it has one, says so too.
        loading = (mid in loading_ids or _state_loading(state) or not loaded
                   or (state is not None and not _state_loaded(state)))
        req = tin = tout = None
        try:
            st = _get(http, f"{engine.url}/admin/api/stats", headers,
                      {"scope": "session", "model": mid})
            if isinstance(st, dict):
                st = st.get("stats") if isinstance(st.get("stats"), dict) else st
                req = _int(_first(st, "requests", "total_requests", "request_count"))
                tin = _int(_first(st, "prompt_tokens", "input_tokens", "tokens_in",
                                  "total_prompt_tokens"))
                tout = _int(_first(st, "completion_tokens", "output_tokens", "tokens_out",
                                   "total_completion_tokens"))
        except (httpx.HTTPStatusError, ValueError):
            pass
        counted.append((req is not None, tin is not None or tout is not None))
        path = m.get("model_path") or m.get("path")
        directory = bool(m.get("model_path"))
        if (directory and not locate(path, roots, directory=True)
                and (weight := _omlx_gguf(path, roots))):
            path, directory = weight, False
        models.append(_entry(engine, roots, mid, path,
                             loaded or mid in busy_ids, mid in busy_ids, req, tin, tout,
                             directory=directory, loading=loading))
    return {"models": models, "capabilities": _can(
        busy=sees_busy, refresh=True,
        requests=any(r for r, _ in counted) if counted else None,
        tokens=any(t for _, t in counted) if counted else None)}


# ---------------------------------------------------------------- splash

def _profile_model(profile: str | None) -> str | None:
    """The `model` path in a YAML or JSON profile file, if it has one."""
    if not profile:
        return None
    p = Path(profile)
    if not p.is_file():
        return None
    text = p.read_text(encoding="utf-8")
    try:
        data = json.loads(text) if p.suffix.lower() == ".json" else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError):
        return None
    if isinstance(data, dict) and isinstance(data.get("model"), str):
        return data["model"]
    return None


@adapter("splash")
def splash(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """Splash has no load-state API: one model per process. From the plan (open question
    5); unverified against a live engine.

    Reachable when GET /v1/models (OpenAI list, {"data": [{"id"}]}) or GET /health answers.
    The model is the `model` path in the profile file the process was started with
    (`profile` in agent.yml, YAML or JSON), located under the tier roots; without one, the
    ids /v1/models lists, mapped through `models:`. Loaded while the process answers. No
    counters, no busy state.
    """
    ids: list[str] = []
    try:
        ids = [str(m["id"]) for m in _items(_get(http, f"{engine.url}/v1/models"), "data")
               if m.get("id")]
    except (httpx.HTTPStatusError, ValueError):
        r = http.get(f"{engine.url}/health")
        r.raise_for_status()
    path = _profile_model(engine.profile)
    if path:
        found = [(ids[0] if len(ids) == 1 else PurePath(path).name, path)]
    else:
        found = [(mid, None) for mid in ids]
    return {"models": [_entry(engine, roots, name, p, True, False, backend=engine.type)
                       for name, p in found],
            "profile": engine.profile, "capabilities": _can(loaded=False, backend=True)}


# ---------------------------------------------------------------- basalt

@adapter("basalt")
def basalt(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """Basalt for Apple silicon (goodmai/basalt), `basalt serve --rest`. From its docs and
    source at v0.24.0; unverified against a live engine.

    GET /v1/models/current: {"id", "display_name", "is_ready"}. `display_name` is what the
    process was started with: the folder for `--model-path`, located under the tier roots,
    else a Hub repository, which Basalt keeps in a cache of its own (mapped through
    `models:`). The model counts as loaded while the process answers, as Splash's does: it
    names one while loading, asleep or unloaded too. Unless `is_ready`, it is also reported
    as loading, which guards it and proves nothing. GET /v1/models: the entries with a
    `task` are side models (embedding, reranking) loaded beside it. GET /api/v1/stats:
    `activeRequests`, `totalRequests` and `totalTokensGenerated` of the whole process,
    counted for the main model; it has no count of prompt tokens. Other models of a compose
    file are not listed by any of these.
    """
    headers = {"Authorization": f"Bearer {engine.key}"} if engine.key else {}
    current = _get(http, f"{engine.url}/v1/models/current", headers)
    name = str(_first(current, "display_name", "id") or "")
    if not name:
        raise ValueError("Basalt named no current model")
    # Not optional: without it a loaded side model would go unseen, and unguarded.
    side = [m for m in _items(_get(http, f"{engine.url}/v1/models", headers), "data")
            if m.get("task") and m.get("id")]
    stats: Any = None
    with contextlib.suppress(httpx.HTTPStatusError, ValueError):
        stats = _get(http, f"{engine.url}/api/v1/stats", headers)
    stats = stats if isinstance(stats, dict) else {}
    active, requests = _int(stats.get("activeRequests")), _int(stats.get("totalRequests"))
    tokens = _int(stats.get("totalTokensGenerated"))

    def entry(model: str, **kw: Any) -> dict:
        path = model if PurePath(model).is_absolute() else None
        out = _entry(engine, roots, model, path, True, backend=engine.type,
                     directory=path is not None and not model.lower().endswith(".gguf"), **kw)
        out.pop("discovered", None)   # said of oMLX's own folder listing only
        return out

    models = [entry(name, busy=bool(active), requests=requests, tokens_out=tokens,
                    loading=current.get("is_ready") is not True),
              *(entry(str(m["id"]), busy=False) for m in side if str(m["id"]) != name)]
    return {"models": models, "capabilities": _can(
        busy=active is not None, requests=requests is not None, tokens=tokens is not None,
        backend=True)}


# ---------------------------------------------------------------- mlx-serve

def _mlx_serve_folder(engine: Engine, roots: Mapping[str, Path], model: str) -> str | None:
    """The folder of a model below the server's --model-dir, which its id names. Links are
    followed: the server may have been given a folder of links to some models only."""
    parts = PurePosixPath(model).parts
    if not engine.model_dir or not parts or ".." in parts or "\\" in model:
        return None
    base = Path(engine.model_dir)
    named = base.joinpath(*parts)
    if not base.is_absolute() or named == base or not named.is_relative_to(base):
        return None
    with contextlib.suppress(OSError, RuntimeError):
        real = str(named.resolve(strict=True))
        if locate(real, roots, directory=True):
            return real
    return str(named)   # a tier root that is a link itself


def _mlx_serve_state(row: Mapping[str, Any]) -> tuple[bool, bool]:
    """(loaded, still loading). Not loaded only when the server says so in words known here."""
    state = str(row.get("state") or "").strip().lower()
    if state in ("ready", "evicting") or (not state and row.get("loaded") is True):
        return True, False
    if row.get("loaded") is False and state in ("", "unloaded", "error"):
        return False, False
    return True, True


def _total(counts: Mapping[str, Any] | None, *names: str) -> int | None:
    return None if counts is None else sum(_int(counts.get(n)) or 0 for n in names)


@adapter("mlx-serve")
def mlx_serve(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """mlx-serve started by anything but Berth (issue 372). From its docs and source at
    26.12.6; read from a live server with no model loaded.

    GET /v1/models: {"data": [{"id", "loaded", "state"}]}, every model it can serve. `state`
    is `unloaded`, `loading`, `ready`, `evicting` or `error`; one being evicted still has its
    files open. It names no path: the id is the folder below --model-dir (`model_dir` in
    agent.yml), else it is mapped through `models:`. Rows with `lan_peer` or `provider` are
    models of other machines. GET /metrics.json, with --metrics only (else 503): `usage`, a
    row per model that has answered, with `requests`, `embedding_requests` and
    `media_requests` (finished images, video and audio) and their tokens. Its number of
    running requests names no model and leaves media out, so no busy state is reported.
    """
    headers = {"Authorization": f"Bearer {engine.key}"} if engine.key else {}
    listed = _get(http, f"{engine.url}/v1/models", headers)
    if not isinstance(listed, dict) or not isinstance(listed.get("data"), list):
        raise ValueError("mlx-serve /v1/models did not answer with a list of models")
    usage: dict[str, dict] | None = None
    with contextlib.suppress(httpx.HTTPStatusError, ValueError):
        counted = _get(http, f"{engine.url}/metrics.json", headers)
        if isinstance(counted, dict) and isinstance(counted.get("usage"), list):
            usage = {str(u.get("model")): u for u in _items(counted, "usage")}
    models = []
    for row in _items(listed, "data"):
        if row.get("lan_peer") or row.get("provider"):
            continue
        name = str(row.get("id") or "")
        if not name:
            raise ValueError("mlx-serve listed a model without an id")

        # A model without a row has answered nothing yet: 0, so that its first request counts.
        used = None if usage is None else usage.get(name, {})
        loaded, loading = _mlx_serve_state(row)
        out = _entry(engine, roots, name, _mlx_serve_folder(engine, roots, name), loaded, False,
                     _total(used, "requests", "embedding_requests", "media_requests"),
                     _total(used, "prompt_tokens", "embedding_tokens"),
                     _total(used, "generation_tokens"),
                     directory=True, backend=engine.type, loading=loading)
        out.pop("discovered", None)   # said of oMLX's own folder listing only
        models.append(out)
    return {"models": models, "capabilities": _can(
        requests=usage is not None, tokens=usage is not None, backend=True)}


# ---------------------------------------------------------------- llama-swap

def _cmd_model(cmd: Any) -> str | None:
    if isinstance(cmd, list):
        return _model_arg(str(a) for a in cmd)
    if isinstance(cmd, str):
        try:
            return _model_arg(shlex.split(cmd, posix=True))
        except ValueError:
            return None
    return None


def _swap_headers(engine: Engine) -> dict[str, str]:
    """The key named by `key_env`, as a bearer token (the OpenAI-style header llama-swap's
    API keys are expected to use; unverified against a live llama-swap)."""
    return {"Authorization": f"Bearer {engine.key}"} if engine.key else {}


def _swap_activity(engine: Engine, http: httpx.Client) -> dict[str, list[int]] | None:
    """Requests and tokens per model since the previous read, from llama-swap's in-memory
    request list. None when the list cannot be read (a key not allowed to read it too)."""
    try:
        data = _get(http, f"{engine.url}/api/metrics/activity", _swap_headers(engine))
    except (httpx.HTTPStatusError, ValueError):
        return None
    rows = _items(data, "activity", "metrics", "data", "requests")
    ids = [i for i in (_int(r.get("id")) for r in rows) if i is not None]
    if rows and not ids:
        return None  # no ids: requests cannot be told apart between reads
    top = max(ids) if ids else None
    with _LOCK:
        last = _LAST_ACTIVITY.get(engine.name)
        if top is not None:
            _LAST_ACTIVITY[engine.name] = top
    totals: dict[str, list[int]] = {}
    for r in rows:
        model = r.get("model")
        if not model:
            continue
        t = totals.setdefault(str(model), [0, 0, 0])
        rid = _int(r.get("id"))
        if last is None or rid is None:
            continue  # first read reports 0
        if top is not None and top < last:
            pass  # restarted: the list is new, count all of it
        elif rid <= last:
            continue
        tokens = r.get("tokens") if isinstance(r.get("tokens"), dict) else r
        t[0] += 1
        t[1] += _int(_first(tokens, "input_tokens", "prompt_tokens")) or 0
        t[2] += _int(_first(tokens, "output_tokens", "completion_tokens")) or 0
    return totals


@adapter("llama-swap")
def llama_swap(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """llama-swap in front of engines it starts. From its docs and the 2026-12-11 check of
    v280 (which confirmed the endpoints exist, not every field); unverified against a live
    engine on the inference host.

    GET /running: {"running": [{"model", "state": "ready" | "starting" | ..., "cmd"?}]};
    a model is loaded while its state is ready, starting or stopping. Its command is the
    entry's `cmd` when /running gives one, else the model's `cmd` in llama-swap's config
    file (`config` in agent.yml; whether /running carries `cmd` is not documented). The
    model's folder is the -m/--model argument of the command, else the name mapped through
    `models:`; and the alias, when the command starts through `modelharbor-agent ready
    <alias>`, is reported beside it (the service uses it when no folder names a copy).
    A config file that cannot be read fails the read (not reachable: the last report
    stands). GET /api/metrics/activity: a list of requests with `id`, `model`,
    `input_tokens`, `output_tokens` (or nested under `tokens`); the agent counts the ones
    newer than the last id it saw. A model with activity but no longer running is reported
    not loaded, so its counts are not lost. With `key_env`, both calls carry the key as a
    bearer token. No other endpoint is called, so a key that may read only these two is
    enough.
    """
    configured = config_commands(engine.config) if engine.config else {}
    data = _get(http, f"{engine.url}/running", _swap_headers(engine))
    running = _items(data, "running", "models", "data")
    activity = _swap_activity(engine, http)
    models, seen = [], set()
    for m in running:
        name = str(_first(m, "model", "id", "name") or "")
        if not name:
            continue
        seen.add(name)
        state = str(m.get("state", "ready")).lower()
        loaded = state in {"ready", "starting", "stopping", "loading", "running"}
        counts = (activity or {}).get(name)
        cmd = m.get("cmd") or configured.get(name)
        models.append(_swap_entry(engine, roots, name, cmd, loaded, counts,
                                  activity is not None))
    for name, counts in (activity or {}).items():
        if name not in seen and counts[0]:
            models.append(_swap_entry(engine, roots, name, configured.get(name), False,
                                      counts, True))
    counted = activity is not None
    return {"models": models, "capabilities": _can(requests=counted, tokens=counted)}


def _swap_entry(engine: Engine, roots: Mapping[str, Path], name: str, cmd: Any,
                loaded: bool, counts: list[int] | None, has_activity: bool) -> dict:
    out = _entry(engine, roots, name, _cmd_model(cmd), loaded, False)
    out["alias"] = ready_alias(cmd)
    if has_activity:
        c = counts or [0, 0, 0]
        out.update(requests=c[0], tokens_in=c[1], tokens_out=c[2])
    return out


@adapter("berth")
def berth(engine: Engine, roots: Mapping[str, Path], http: httpx.Client) -> dict:
    """Berth's `GET /v1/state` (its docs/hook-contract.md). From the contract; unverified
    against a running Berth.

    Every load in `loaded` or `loading`, and each dependency it names, is reported loaded by
    alias and revision, even when Berth loaded it from its cached inventory. `workloads` go
    along as they are. A state that lacks any of what the guard needs raises, so Berth reads
    as not reachable and its last report keeps guarding (fail safe).

    `requests.counts` says how many requests each revision has had since `requests.since`,
    loaded or not; `requests` is the difference since the previous read, and a revision that
    had some and is no longer loaded is reported with `loaded` false. Counts that cannot be
    read once there is a baseline report 0: the next ones that can have them too. An older
    Berth sends none: `requests` is then None and the service estimates use from `busy`: a
    request in flight or queued now, or a `last_request_at` that moved since the previous
    read (a short request between two reads). The first read only sets the baseline. Loads
    are told apart by `id` alone: one alias can have several at once, and an id is never
    reused, so the times of loads no longer listed are forgotten. `resident` is a load Berth
    keeps until the user unloads it or clears the mark there. A load's `engine` is the
    backend, by the name Berth's host config gives it.

    `behind` is what Berth says of its engines (`engines` in its state): `others` are the
    models one has in memory that Berth did not load, located by their path as in a direct
    read, and None when Berth does not know. They are not in `models`, where an older service
    would take them for Berth's own loads, which a release unloads. A model's `ran_on` are
    the types of the engines that answer and have finished loading it as a load of its own,
    not as a dependency of one.
    """
    endpoint = urlsplit(engine.url)
    if endpoint.scheme != "http" or not is_loopback(endpoint.hostname or "") or not engine.key:
        raise ValueError("Berth state requires a loopback HTTP endpoint and a hook token")
    state = _get(http, f"{engine.url}/v1/state", {"Authorization": f"Bearer {engine.key}"})
    workloads = [{"name": _berth_text(w, "name"), "alias": _berth_text(w, "alias"),
                  "draft": None if w["draft"] is None else _berth_text(w, "draft")}
                 for w in _berth_list(state, "workloads")]
    behind = _berth_engines(state, roots)
    types = {e["name"]: e["type"] for e in behind or () if e["reachable"] and e["type"]}
    ran_on: dict[tuple[str, str], set[str]] = {}
    with _LOCK:
        before = _LAST_REQUEST.get(engine.name)
    asked: dict[str, Any] = {}     # only the loads this state lists
    models: dict[tuple[str, str], dict] = {}
    backends: dict[tuple[str, str], list[str]] = {}   # a shared dependency may be in several
    loading = _berth_list(state, "loading")
    for load in (*_berth_list(state, "loaded"), *loading):
        load_id, at = _berth_text(load, "id"), load.get("last_request_at")
        _berth_list(load, "names")      # may be empty: the load still holds its files
        known = (before or {}).get(load_id)
        used = bool(load.get("in_flight") or load.get("queued"))
        if at is not None:
            used = used or (before is not None and known != at)
        asked[load_id] = known if at is None else at
        if load not in loading and isinstance(load.get("engine"), str) \
                and load["engine"] in types:
            ran_on.setdefault((_berth_text(load, "alias"), _berth_text(load, "revision")),
                              set()).add(types[load["engine"]])
        for entry in (load, *_berth_list(load, "dependencies")):
            alias, revision = _berth_text(entry, "alias"), _berth_text(entry, "revision")
            seen = models.get((alias, revision), {})
            busy = used or seen.get("busy", False)
            resident = load.get("resident") is True or seen.get("resident", False)
            runs = backends.setdefault((alias, revision), [])
            if isinstance(load.get("engine"), str) and load["engine"] not in ("", *runs):
                runs.append(load["engine"])
            models[alias, revision] = {
                "model": alias, "alias": alias, "revision": revision, "loaded": True,
                "requests": None, "busy": busy, "resident": resident,
                "backend": ", ".join(runs) or None}
            if load in loading:
                models[alias, revision]["loading"] = True
    for key, kinds in ran_on.items():
        models[key]["ran_on"] = sorted(kinds)
    used_since = _berth_requests(engine, state)
    if used_since is not None:
        for key, m in models.items():
            m["requests"] = used_since.pop(key, 0)
        for (alias, revision), n in used_since.items():     # unloaded since
            if n:
                models[alias, revision] = {
                    "model": alias, "alias": alias, "revision": revision, "loaded": False,
                    "requests": n, "busy": False, "resident": False, "backend": None}
    with _LOCK:
        _LAST_REQUEST[engine.name] = asked
    return {"models": list(models.values()), "workloads": workloads,
            **({} if behind is None else {"behind": behind}),
            "capabilities": _can(busy=True, backend=True, requests=used_since is not None)}


def _berth_engines(state: dict, roots: Mapping[str, Path]) -> list[dict] | None:
    """The engines Berth says it has, each with `others`; without that key where Berth is
    older and does not say. None when its state names no engines."""
    if "engines" not in state:
        return None
    listed = _berth_list(state, "engines")
    says = any("type" in e or "others" in e for e in listed)
    return [{"name": _berth_text(e, "name"),
             "type": e["type"] if isinstance(e.get("type"), str) else None,
             "reachable": e.get("reachable") is True,
             **({"others": _berth_others(e.get("others"), roots)} if says else {})}
            for e in listed]


def _berth_others(others: Any, roots: Mapping[str, Path]) -> list[dict] | None:
    """Each model an engine has in memory that Berth did not load, with where its files are
    (no folder when that is not known, so the service guards the whole tier). None: not known,
    also when one of them cannot be read."""
    if not isinstance(others, list) or not all(
            isinstance(m, dict) and isinstance(m.get("model"), str) and m["model"]
            for m in others):
        return None
    out = []
    for m in others:
        path = m["path"] if isinstance(m.get("path"), str) else ""
        directory = not path.lower().endswith(".gguf")
        found = locate(path, roots, directory=directory)
        view = name_in(path) if found and directory else None
        if not found and directory and path and (weight := _omlx_gguf(path, roots)):
            found = locate(weight, roots)
        tier, folder, file = found or (None, None, None)
        out.append({"model": m["model"], "tier": tier, "dir": folder, "file": file,
                    **({"view": view} if view and not is_view_path(folder or "") else {})})
    return out


def _berth_requests(engine: Engine, state: dict) -> dict[tuple[str, str], int] | None:
    """Requests per (alias, revision) since the previous read, from the state's `requests`.
    The counts are statistics, so this never makes Berth unreadable. The first read reports
    none. A count not listed before was 0, and a different `since` means all of them began at
    0 again. Counts that cannot be read leave the baseline where it was, and report none:
    an estimate in their place would count the same requests again at the next read. None when
    there is no baseline, or Berth sends no counts at all (an older one): use is then
    estimated, so the baseline is forgotten."""
    with _LOCK:
        if "requests" not in state:
            _LAST_COUNTS.pop(engine.name, None)
            return None
        last = _LAST_COUNTS.get(engine.name)
    try:
        block = state["requests"]
        since = _berth_text(block, "since")
        counts = {(_berth_text(c, "alias"), _berth_text(c, "revision")): c["count"]
                  for c in _berth_list(block, "counts")}
        if any(type(n) is not int or n < 0 for n in counts.values()):
            raise ValueError("a count that is no number")
    except (KeyError, TypeError, ValueError):
        return None if last is None else {}
    with _LOCK:
        _LAST_COUNTS[engine.name] = since, counts
    if last is None:
        return {}
    before = last[1] if last[0] == since else {}
    return {key: n - before.get(key, 0) if n >= before.get(key, 0) else n
            for key, n in counts.items()}


def _berth_list(data: dict, key: str) -> list:
    if not isinstance(data[key], list):
        raise ValueError(f"Berth state has no list of {key}")
    return data[key]


def _berth_text(data: dict, key: str) -> str:
    if not isinstance(data[key], str) or not data[key]:
        raise ValueError(f"Berth state has an entry without {key}")
    return data[key]
