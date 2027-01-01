"""Engine adapters (docs/host-agent.md, step 10) against recorded-style responses.

The responses follow each engine's documentation; none was recorded from a live engine."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from modelharbor.agent import engines
from modelharbor.agent.engines import Engine, adapters, by_id, locate


@pytest.fixture(autouse=True)
def _fresh_counters():
    adapters.reset_counters()
    yield
    adapters.reset_counters()


@pytest.fixture
def roots(tmp_path: Path) -> dict[str, Path]:
    return {"mac-ssd": tmp_path / "ssd", "nas-flash": tmp_path / "flash"}


def client(routes: dict, seen: list | None = None) -> httpx.Client:
    """A client whose answers come from `routes`: path (or path?query) -> (status, body),
    a body, or a callable returning either. A missing route answers 404."""

    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        key = request.url.path
        q = request.url.query.decode() if isinstance(request.url.query, bytes) \
            else str(request.url.query)
        hit = routes.get(f"{key}?{q}") if q else None
        hit = hit if hit is not None else routes.get(key)
        if callable(hit):
            hit = hit()
        if hit is None:
            return httpx.Response(404, json={"error": "not found"})
        status, body = hit if isinstance(hit, tuple) else (200, hit)
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    return httpx.Client(transport=httpx.MockTransport(handle), base_url="http://engine")


def down() -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)
    return httpx.Client(transport=httpx.MockTransport(handle))


def engine(kind: str, **kw) -> Engine:
    return Engine.from_dict({"name": kw.pop("name", kind), "type": kind,
                             "url": "http://127.0.0.1:9000", **kw})


def only(report: dict) -> dict:
    assert report["reachable"], report
    assert len(report["models"]) == 1, report["models"]
    return report["models"][0]


# ---------------------------------------------------------------- locate, by_id

def test_locate_hf_layout(roots):
    path = roots["mac-ssd"] / "hf" / "owner" / "repo" / "sub" / "model-00001.gguf"
    assert locate(str(path), roots) == ("mac-ssd", "hf/owner/repo", "sub/model-00001.gguf")


def test_locate_other_layout_and_outside(roots, tmp_path):
    path = roots["nas-flash"] / "local" / "mine" / "model.gguf"
    assert locate(str(path), roots) == ("nas-flash", "local/mine", "model.gguf")
    assert locate(str(tmp_path / "elsewhere" / "model.gguf"), roots) is None
    assert locate(None, roots) is None


def test_by_id():
    e = engine("lm-studio", models={"a": "mac-ssd:hf/o/a", "b": "hf/o/b"})
    assert by_id(e, "a") == ("mac-ssd", "hf/o/a")
    assert by_id(e, "b") == (None, "hf/o/b")
    assert by_id(e, "c") == (None, None)


# ---------------------------------------------------------------- lm-studio

LMS_V1 = {"models": [
    {"type": "llm", "publisher": "owner", "key": "owner/chat-small", "format": "gguf",
     "loaded_instances": [{"id": "owner/chat-small", "config": {}}]},
    {"type": "llm", "publisher": "owner", "key": "owner/coder", "format": "mlx",
     "loaded_instances": []},
]}


def test_lm_studio_v1_loaded_and_mapped(roots):
    e = engine("lm-studio", models={"owner/chat-small": "mac-ssd:hf/owner/chat-small"})
    r = engines.read(e, roots, client({"/api/v1/models": LMS_V1}))
    assert r["reachable"] and r["loads"] == "itself"
    by = {m["model"]: m for m in r["models"]}
    assert by["owner/chat-small"]["loaded"] and by["owner/chat-small"]["tier"] == "mac-ssd"
    assert by["owner/chat-small"]["dir"] == "hf/owner/chat-small"
    assert by["owner/chat-small"]["requests"] is None
    assert not by["owner/coder"]["loaded"] and by["owner/coder"]["dir"] is None
    assert engines.loaded_under([r], "mac-ssd", "hf/owner/chat-small")
    assert not engines.loaded_under([r], "mac-ssd", "hf/owner/coder")


def test_lm_studio_v0_fallback_with_path(roots):
    path = roots["mac-ssd"] / "hf" / "owner" / "repo" / "m.gguf"
    v0 = {"object": "list", "data": [
        {"id": "owner/repo", "state": "loaded", "path": str(path)},
        {"id": "other", "state": "not-loaded"}]}
    r = engines.read(engine("lm-studio"), roots, client({"/api/v0/models": v0}))
    by = {m["model"]: m for m in r["models"]}
    assert by["owner/repo"]["loaded"]
    assert (by["owner/repo"]["tier"], by["owner/repo"]["dir"], by["owner/repo"]["file"]) == \
        ("mac-ssd", "hf/owner/repo", "m.gguf")
    assert not by["other"]["loaded"]


def test_lm_studio_server_error_is_unreachable(roots):
    r = engines.read(engine("lm-studio"), roots,
                     client({"/api/v1/models": (500, {"error": "boom"})}))
    assert r["reachable"] is False and r["models"] == []


# ---------------------------------------------------------------- llama-server

def metrics(prompt: int, predicted: int, processing: int = 0, requests: int | None = None):
    lines = ["# HELP llamacpp:prompt_tokens_total Number of prompt tokens processed.",
             "# TYPE llamacpp:prompt_tokens_total counter",
             f"llamacpp:prompt_tokens_total {prompt}",
             f"llamacpp:tokens_predicted_total {predicted}",
             f"llamacpp:requests_processing {processing}"]
    if requests is not None:
        lines.append(f"llamacpp:requests_total {requests}")
    return "\n".join(lines) + "\n"


def test_llama_server_single_model(roots):
    path = roots["mac-ssd"] / "hf" / "owner" / "repo" / "model-Q4_K_M.gguf"
    routes = {
        "/models": {"object": "list", "data": [{"id": str(path), "object": "model"}]},
        "/props": {"model_path": str(path), "total_slots": 2},
        "/slots": [{"id": 0, "is_processing": False}, {"id": 1, "is_processing": True}],
    }
    r = engines.read(engine("llama-server"), roots, client(routes))
    m = only(r)
    assert r["loads"] == "at-start"
    assert m["loaded"] and m["busy"]
    assert (m["tier"], m["dir"], m["file"]) == ("mac-ssd", "hf/owner/repo",
                                                "model-Q4_K_M.gguf")
    assert m["requests"] is None  # no /metrics
    assert engines.loaded_under([r], "mac-ssd", "hf/owner/repo/")


def test_llama_server_slots_off_and_metrics_counters(roots):
    state = {"m": metrics(100, 50, processing=1, requests=4)}
    routes = {"/props": {"model_path": "/somewhere/else/m.gguf", "model_alias": "chat"},
              "/slots": (501, {"error": "slots endpoint disabled"}),
              "/metrics": lambda: (200, state["m"])}
    e = engine("llama-server", models={"chat": "nas-flash:local/chat"})
    first = only(engines.read(e, roots, client(routes)))
    assert first["busy"]  # from requests_processing
    assert first["model"] == "chat" and first["dir"] == "local/chat"
    assert first["tier"] == "nas-flash"
    assert (first["requests"], first["tokens_in"], first["tokens_out"]) == (0, 0, 0)

    state["m"] = metrics(160, 90, requests=6)
    second = only(engines.read(e, roots, client(routes)))
    assert (second["requests"], second["tokens_in"], second["tokens_out"]) == (2, 60, 40)
    assert not second["busy"]

    state["m"] = metrics(10, 5, requests=1)  # restarted
    third = only(engines.read(e, roots, client(routes)))
    assert (third["requests"], third["tokens_in"], third["tokens_out"]) == (1, 10, 5)


def test_llama_server_tokens_without_a_request_counter(roots):
    """Issue 105: a build with token counters and no llamacpp:requests_total."""
    state = {"m": metrics(5000, 2000)}  # lifetime totals before the agent started
    routes = {"/props": {"model_path": "/x/m.gguf", "model_alias": "chat"},
              "/slots": [{"id": 0, "is_processing": False}],
              "/metrics": lambda: (200, state["m"])}
    e = engine("llama-server")

    def read() -> tuple:
        m = only(engines.read(e, roots, client(routes)))
        return m["requests"], m["tokens_in"], m["tokens_out"]

    assert read() == (None, 0, 0)  # first read: the lifetime totals are not new use
    state["m"] = metrics(5045, 2015)
    assert read() == (None, 45, 15)  # growth between polls
    assert read() == (None, 0, 0)  # no growth
    state["m"] = metrics(30, 2100)  # restarted: one counter went down, so both start at 0
    assert read() == (None, 30, 2100)
    state["m"] = metrics(40, 2110)
    assert read() == (None, 10, 10)


def test_llama_server_metrics_missing_for_one_read_is_not_new_use(roots):
    state: dict = {"m": (200, metrics(100, 50))}
    routes = {"/props": {"model_path": "/x/m.gguf"}, "/slots": [],
              "/metrics": lambda: state["m"]}
    e = engine("llama-server")
    assert only(engines.read(e, roots, client(routes)))["tokens_in"] == 0
    state["m"] = (503, "loading")
    assert only(engines.read(e, roots, client(routes)))["tokens_in"] == 0
    state["m"] = (200, metrics(120, 55))
    m = only(engines.read(e, roots, client(routes)))
    assert (m["tokens_in"], m["tokens_out"]) == (20, 5)


def test_llama_server_router_mode(roots):
    path = roots["mac-ssd"] / "hf" / "o" / "big" / "big.gguf"
    routes = {"/models": {"data": [
        {"id": "small", "status": {"value": "loaded"}},
        {"id": "big", "status": {"value": "loading",
                                 "args": ["llama-server", "-m", str(path)]}},
        {"id": "cold", "status": {"value": "unloaded"}}]}}
    e = engine("llama-server", models={"small": "mac-ssd:hf/o/small"})
    r = engines.read(e, roots, client(routes))
    by = {m["model"]: m for m in r["models"]}
    assert by["small"]["loaded"] and by["small"]["dir"] == "hf/o/small"
    assert by["big"]["loaded"] and by["big"]["dir"] == "hf/o/big"  # loading counts
    assert not by["cold"]["loaded"]


def test_llama_server_router_reads_each_loaded_models_metrics(roots):
    """A router answers /metrics only for a named model, and is told not to load it."""
    state = {"m": metrics(100, 50, processing=1)}
    routes = {"/models": {"data": [{"id": "a", "status": {"value": "loaded"}},
                                   {"id": "b", "status": {"value": "loading"}},
                                   {"id": "c", "status": {"value": "sleeping"}}]},
              "/metrics?model=a&autoload=false": lambda: (200, state["m"]),
              "/metrics": (400, {"error": "model name is missing from the request"})}
    seen: list = []

    def read() -> dict:
        r = engines.read(engine("llama-server"), roots, client(routes, seen))
        assert r["capabilities"]["can"]["busy"] and r["capabilities"]["can"]["tokens"]
        return {m["model"]: m for m in r["models"]}

    first = read()
    assert first["a"]["busy"] and not first["b"]["busy"]
    state["m"] = metrics(160, 90)
    a = read()["a"]
    assert not a["busy"]
    assert (a["requests"], a["tokens_in"], a["tokens_out"]) == (None, 60, 40)
    assert {x.url.path for x in seen} == {"/models", "/metrics"}   # never /slots
    assert {x.url.params.get("model") for x in seen if x.url.path == "/metrics"} == {"a"}


def test_llama_server_router_counts_from_zero_after_a_load(roots):
    """An unloaded model's next process starts its counters at zero."""
    status = {"value": "unloaded"}
    routes = {"/models": lambda: (200, {"data": [{"id": "a", "status": status}]}),
              "/metrics": metrics(30, 12)}
    e = engine("llama-server")
    assert only(engines.read(e, roots, client(routes)))["tokens_in"] == 0
    status["value"] = "loaded"
    m = only(engines.read(e, roots, client(routes)))
    assert (m["tokens_in"], m["tokens_out"]) == (30, 12)


@pytest.mark.parametrize("router", [False, True])
def test_llama_server_api_key_is_sent(roots, monkeypatch, router):
    monkeypatch.setenv("LLAMA_KEY", "secret")
    routes = {"/props": {"model_path": "/x/m.gguf"}, "/slots": [], "/metrics": metrics(1, 1)}
    if router:
        routes["/models"] = {"data": [{"id": "a", "status": {"value": "loaded"}}]}
    seen: list = []
    only(engines.read(engine("llama-server", key_env="LLAMA_KEY"), roots,
                      client(routes, seen)))
    assert len(seen) >= 2
    assert {x.headers.get("authorization") for x in seen} == {"Bearer secret"}


def test_llama_server_down(roots):
    r = engines.read(engine("llama-server"), roots, down())
    assert r["reachable"] is False and r["models"] == []
    assert "ConnectError" in r["error"]


# ---------------------------------------------------------------- omlx

def test_omlx_loaded_busy_and_stats(roots, monkeypatch):
    monkeypatch.setenv("OMLX_KEY", "secret")
    path = roots["mac-ssd"] / "hf" / "mlx-community" / "qwen" / "model.safetensors"
    stats = {"n": 3, "i": 300, "o": 120}
    routes = {
        "/admin/api/models": {"models": [
            {"id": "qwen", "path": str(path), "loaded": True},
            {"id": "embed", "state": "unloaded"}]},
        "/admin/api/activity": {"loaded_models": ["qwen"],
                                "running": [{"model": "qwen", "tokens": 12}]},
        "/admin/api/stats?scope=session&model=qwen": lambda: {
            "requests": stats["n"], "prompt_tokens": stats["i"],
            "completion_tokens": stats["o"]},
    }
    seen: list[httpx.Request] = []
    e = engine("omlx", key_env="OMLX_KEY")
    r = engines.read(e, roots, client(routes, seen))
    by = {m["model"]: m for m in r["models"]}
    assert by["qwen"]["loaded"] and by["qwen"]["busy"]
    assert (by["qwen"]["tier"], by["qwen"]["dir"]) == ("mac-ssd", "hf/mlx-community/qwen")
    assert by["qwen"]["requests"] == 0
    assert not by["embed"]["loaded"] and by["embed"]["requests"] is None
    assert all(req.headers["Authorization"] == "Bearer secret" for req in seen)

    stats.update(n=5, i=500, o=200)
    by = {m["model"]: m for m in engines.read(e, roots, client(routes))["models"]}
    assert (by["qwen"]["requests"], by["qwen"]["tokens_in"], by["qwen"]["tokens_out"]) == \
        (2, 200, 80)


def gguf_wrapper(tmp_path, folder, monkeypatch):
    wrapper = tmp_path / "state/gguf/chat-123"
    wrapper.mkdir(parents=True)
    (wrapper / "config.json").touch()
    links = {}
    is_link, resolve = Path.is_symlink, Path.resolve

    def link(name, parent=folder, into=""):
        target, name = parent / name, f"{into}/{name}" if into else name
        target.touch()
        try:
            (wrapper / name).symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            # Windows without Developer Mode cannot create unprivileged links.
            links[wrapper / name] = target
            (wrapper / name).touch()
            monkeypatch.setattr(Path, "is_symlink", lambda p: p in links or is_link(p))
            monkeypatch.setattr(Path, "resolve", lambda p, strict=False:
                                resolve(links.get(p, p), strict=strict))

    return wrapper, link


GGUF_FOUND = {"single": "chat.Q8.gguf", "projector": "chat.Q8.gguf",
              "projector-named-after": "chat.Q8.gguf",
              "split": "chat.Q8-00001-of-00002.gguf",
              "split-table": "chat.Q8-00001-of-00002.gguf"}


@pytest.mark.parametrize("case", [*GGUF_FOUND, "two", "broken", "outside", "regular",
                                  "projector-only", "mixed", "part-missing", "split-and-one",
                                  "split-not-a-part", "split-outside"])
def test_omlx_gguf_links(roots, tmp_path, berth, case, monkeypatch):
    folder = roots["mac-ssd"] / "hf/owner/repo"
    folder.mkdir(parents=True)
    wrapper, link = gguf_wrapper(tmp_path, folder, monkeypatch)
    if case == "projector-named-after":
        link("chat.mmproj-f16.gguf")
    if case.startswith("split") or case == "part-missing":
        (wrapper / "split").mkdir()
        if case != "part-missing":
            link("chat.Q8-00001-of-00002.gguf", into="split")
        link("chat-PLE-00002-of-00002.gguf" if case == "split-table" else
             "chat.Q8-00002-of-00002.gguf", tmp_path if case == "split-outside" else folder,
             into="split")
        link("mmproj-model.gguf")
        if case == "split-not-a-part":
            link("other.gguf", into="split")
    if case in {"split-and-one"} or not (
            case.startswith("split") or case in {"projector-only", "part-missing"}):
        link("chat.Q8.gguf", tmp_path if case == "outside" else folder)
    if case in {"projector", "projector-only", "mixed"}:
        link("mmproj-model.gguf", tmp_path if case == "mixed" else folder)
    if case == "two":
        link("chat.Q4.gguf")
    if case == "broken":
        (folder / "chat.Q8.gguf").unlink()
    if case == "regular":
        (wrapper / "other.gguf").touch()
    routes = {"/admin/api/models": {"models": [
        {"id": "chat", "model_path": str(wrapper), "loaded": True}]}}
    r = engines.read(engine("omlx"), roots, client(routes))
    m = only(r)
    assert m["loaded"]
    expected = ("mac-ssd", "hf/owner/repo", GGUF_FOUND[case]) if case in GGUF_FOUND else (
        None, None, None)
    assert (m["tier"], m["dir"], m["file"]) == expected
    # The same folder as Berth names it, for a model it did not load (issue 321).
    behind = berth(_state() | {"engines": [{"name": "omlx", "type": "omlx", "others": [
        {"model": "chat", "path": str(wrapper)}]}]})["behind"]
    assert behind[0]["others"] == [dict(zip(
        ("model", "tier", "dir", "file"), ("chat", *expected), strict=True))]


def test_omlx_reports_model_folder_and_nested_activity(roots):
    folder = roots["mac-ssd"] / "hf" / "owner" / "chat"
    routes = {
        "/admin/api/models": {"models": [
            {"id": "chat", "model_path": str(folder), "loaded": True},
            {"id": "queued"}, {"id": "loading"}, {"id": "idle"}]},
        "/admin/api/activity": {"active_models": {"models": [
            {"id": "chat", "active_requests": 1},
            {"id": "queued", "waiting_requests": 1},
            {"id": "loading", "is_loading": True},
            {"id": "idle", "active_requests": 0, "waiting_requests": 0}]}}}
    r = engines.read(engine("omlx"), roots, client(routes))
    by = {m["model"]: m for m in r["models"]}
    assert engines.loaded_under([r], "mac-ssd", "hf/owner/chat")
    assert by["chat"]["file"] is None
    assert all(m["loaded"] for m in by.values())
    assert {k for k, m in by.items() if m["busy"]} == {"chat", "queued", "loading"}


@pytest.mark.parametrize(("model", "activity"), [
    ({"loaded": False, "active_requests": 1}, {"active_models": {"models": []}}),
    ({"loaded": False, "waiting_requests": 1}, {"active_models": {"models": []}}),
    ({"loaded": False, "active_requests": False}, {"loaded_models": []}),
    ({"loaded": False, "waiting_requests": "0"}, {"loaded_models": []}),
    ({"loaded": False}, {"active_models": {"models": [], "total_waiting_requests": 1}}),
    ({"loaded": False}, {"loaded_models": [], "active_requests": None}),
    ({"loaded": False, "is_loading": True}, {"active_models": {"models": []}}),
    ({"loaded": False, "is_loaded": True}, {"active_models": {"models": []}}),
    ({"loaded": False}, {"active_models": {"models": [], "total_active_requests": False}}),
    ({"loaded": False}, {"active_models": {"models": []}, "running": {}}),
    ({"loaded": False}, {}),
    ({"loaded": None}, {"active_models": {"models": []}}),
])
def test_uncertain_engine_status_cannot_approve_a_refresh(model, activity):
    seen = []
    http = client({"/admin/api/models": {"models": [{"id": "m", **model}]},
                   "/admin/api/activity": activity,
                   "/admin/api/reload": {}}, seen)
    assert not engines.refresh_omlx(engine("omlx"), immediate=False, http=http)
    assert all(r.method == "GET" for r in seen)


def test_omlx_without_activity_or_stats(roots):
    routes = {"/admin/api/models": [{"id": "a", "status": "loaded"},
                                    {"id": "b", "loaded": False}]}
    r = engines.read(engine("omlx", models={"a": "mac-ssd:hf/o/a"}), roots, client(routes))
    by = {m["model"]: m for m in r["models"]}
    assert by["a"]["loaded"] and not by["a"]["busy"] and by["a"]["dir"] == "hf/o/a"
    assert not by["b"]["loaded"]


def test_omlx_refused_key_is_unreachable(roots):
    r = engines.read(engine("omlx"), roots,
                     client({"/admin/api/models": (401, {"detail": "unauthorized"})}))
    assert r["reachable"] is False


# ---------------------------------------------------------------- splash

def test_splash_profile_yaml(roots, tmp_path):
    path = roots["mac-ssd"] / "hf" / "owner" / "flash" / "flash-Q2_0.gguf"
    profile = tmp_path / "splash.yml"
    profile.write_text(f"model: {path.as_posix()}\nctx: 32768\n", encoding="utf-8")
    e = engine("splash", profile=str(profile))
    r = engines.read(e, roots, client({"/v1/models": {"data": [{"id": "flash-next"}]}}))
    m = only(r)
    assert r["profile"] == str(profile) and r["loads"] == "at-start"
    assert m["model"] == "flash-next" and m["loaded"] and not m["busy"]
    assert (m["tier"], m["dir"], m["file"]) == ("mac-ssd", "hf/owner/flash",
                                                "flash-Q2_0.gguf")
    assert m["requests"] is None
    assert engines.loaded_under([r], "mac-ssd", "hf/owner/flash")


def test_splash_json_profile_and_health_fallback(roots, tmp_path):
    path = roots["mac-ssd"] / "local" / "conv" / "m.gguf"
    profile = tmp_path / "splash.json"
    profile.write_text(json.dumps({"model": str(path)}), encoding="utf-8")
    e = engine("splash", profile=str(profile))
    m = only(engines.read(e, roots, client({"/health": {"status": "ok"}})))
    assert (m["tier"], m["dir"], m["model"]) == ("mac-ssd", "local/conv", "m.gguf")


def test_splash_without_profile_uses_ids(roots):
    e = engine("splash", models={"flash-next": "mac-ssd:hf/o/flash"})
    m = only(engines.read(e, roots, client({"/v1/models": {"data": [{"id": "flash-next"}]}})))
    assert m["dir"] == "hf/o/flash" and m["loaded"]


def test_splash_down_is_unreachable(roots, tmp_path):
    profile = tmp_path / "splash.yml"
    profile.write_text("model: /x/m.gguf\n", encoding="utf-8")
    r = engines.read(engine("splash", profile=str(profile)), roots, down())
    assert r["reachable"] is False and r["models"] == []
    assert not engines.loaded_under([r], "mac-ssd", "x")
    r = engines.read(engine("splash"), roots, client({}))  # both calls 404
    assert r["reachable"] is False


# ---------------------------------------------------------------- basalt

def _basalt(name, ready=True, side=(), **stats):
    return {"/v1/models/current": {"id": "claude-local/x", "display_name": str(name),
                                   "is_ready": ready},
            "/v1/models": {"data": [{"id": "claude-local/cached", "display_name": "o/cached",
                                     "is_loaded": False}, *side]},
            **({"/api/v1/stats": stats} if stats else {})}


def test_basalt_reports_the_folder_it_was_started_with(roots):
    folder = roots["mac-ssd"] / "hf" / "goodmai" / "gemma"
    e = engine("basalt")
    first = _basalt(folder, activeRequests=1, totalRequests=4, totalTokensGenerated=100)
    m = only(engines.read(e, roots, client(first)))       # the cached model is not loaded
    assert (m["tier"], m["dir"], m["file"]) == ("mac-ssd", "hf/goodmai/gemma", None)
    assert m["loaded"] and m["busy"] and m["backend"] == "basalt"
    assert "loading" not in m and "discovered" not in m
    r = engines.read(e, roots, client(_basalt(
        folder, activeRequests=0, totalRequests=6, totalTokensGenerated=150)))
    m = only(r)
    assert (m["requests"], m["tokens_in"], m["tokens_out"], m["busy"]) == (2, 0, 50, False)
    assert r["loads"] == "at-start"
    assert engines.loaded_under([r], "mac-ssd", "hf/goodmai/gemma")


def test_basalt_guards_a_model_that_is_not_ready(roots):
    folder = roots["mac-ssd"] / "hf" / "goodmai" / "gemma"
    m = only(engines.read(engine("basalt"), roots, client(_basalt(folder, ready=False))))
    assert m["loaded"] and m["loading"] and m["requests"] is None


def test_basalt_started_with_a_repository_is_mapped_by_its_id(roots):
    routes = _basalt("goodmai/gemma")       # in Basalt's own cache, under no tier
    m = only(engines.read(engine("basalt"), roots, client(routes)))
    assert m["model"] == "goodmai/gemma" and m["loaded"] and m["dir"] is None
    e = engine("basalt", models={"goodmai/gemma": "mac-ssd:hf/goodmai/gemma"})
    assert only(engines.read(e, roots, client(routes)))["dir"] == "hf/goodmai/gemma"


def test_basalt_side_models_count_as_loaded(roots):
    side = roots["mac-ssd"] / "hf" / "o" / "embed"
    r = engines.read(engine("basalt"), roots, client(_basalt(
        roots["mac-ssd"] / "hf" / "o" / "chat",
        side=[{"id": str(side), "is_loaded": True, "task": "embedding"}])))
    assert [m["dir"] for m in r["models"]] == ["hf/o/chat", "hf/o/embed"]
    assert all(m["loaded"] for m in r["models"])


@pytest.mark.parametrize("gone", ["/v1/models/current", "/v1/models"])
def test_basalt_that_cannot_say_what_it_has_loaded_is_not_reachable(roots, gone):
    routes = _basalt("o/m")
    del routes[gone]
    assert engines.read(engine("basalt"), roots, client(routes))["reachable"] is False


# ---------------------------------------------------------------- llama-swap

def test_llama_swap_running_and_activity(roots):
    path = roots["mac-ssd"] / "hf" / "o" / "coder" / "coder.gguf"
    activity = {"rows": [
        {"id": 1, "model": "coder", "input_tokens": 10, "output_tokens": 5},
        {"id": 2, "model": "chat", "input_tokens": 7, "output_tokens": 3}]}
    routes = {
        "/running": {"running": [
            {"model": "coder", "state": "ready",
             "cmd": f"llama-server --port 9001 -m {path.as_posix()}"},
            {"model": "chat", "state": "starting"},
            {"model": "old", "state": "stopped"}]},
        "/api/metrics/activity": lambda: activity["rows"],
    }
    e = engine("llama-swap", models={"chat": "mac-ssd:hf/o/chat"})
    r = engines.read(e, roots, client(routes))
    by = {m["model"]: m for m in r["models"]}
    assert by["coder"]["loaded"] and by["coder"]["dir"] == "hf/o/coder"
    assert by["coder"]["file"] == "coder.gguf"
    assert by["chat"]["loaded"] and by["chat"]["dir"] == "hf/o/chat"
    assert not by["old"]["loaded"]
    assert by["coder"]["requests"] == 0 and by["coder"]["tokens_in"] == 0

    activity["rows"] = activity["rows"] + [
        {"id": 3, "model": "coder", "input_tokens": 100, "output_tokens": 40},
        {"id": 4, "model": "coder", "tokens": {"input_tokens": 1, "output_tokens": 2}}]
    by = {m["model"]: m for m in engines.read(e, roots, client(routes))["models"]}
    assert (by["coder"]["requests"], by["coder"]["tokens_in"], by["coder"]["tokens_out"]) \
        == (2, 101, 42)
    assert by["chat"]["requests"] == 0

    activity["rows"] = [{"id": 1, "model": "chat", "input_tokens": 9, "output_tokens": 1}]
    by = {m["model"]: m for m in engines.read(e, roots, client(routes))["models"]}
    assert (by["chat"]["requests"], by["chat"]["tokens_in"]) == (1, 9)  # restarted
    assert by["coder"]["requests"] == 0


def test_llama_swap_without_activity(roots):
    r = engines.read(engine("llama-swap"), roots,
                     client({"/running": {"running": [{"model": "a", "state": "ready"}]}}))
    m = only(r)
    assert m["loaded"] and m["requests"] is None and m["dir"] is None


def test_llama_swap_down(roots):
    assert engines.read(engine("llama-swap"), roots, down())["reachable"] is False


# ---------------------------------------------------------------- read_all, loaded_under

def test_unknown_type_and_loaded_under_skips_unreachable(roots):
    r = engines.read(engine("nope"), roots, client({}))
    assert r["reachable"] is False and "no adapter" in r["error"]
    stale = {"reachable": False, "models": [{"loaded": True, "tier": "mac-ssd",
                                             "dir": "hf/o/a"}]}
    fresh = {"reachable": True, "models": [{"loaded": False, "tier": "mac-ssd",
                                            "dir": "hf/o/a"}]}
    assert not engines.loaded_under([stale, fresh], "mac-ssd", "hf/o/a")
    fresh["models"][0]["loaded"] = True
    assert engines.loaded_under([stale, fresh], "mac-ssd", "HF/o/a")
    assert not engines.loaded_under([fresh], "nas-flash", "hf/o/a")


def test_counters_are_per_engine(roots):
    routes = {"/props": {"model_path": "/x/m.gguf", "model_alias": "m"},
              "/metrics": metrics(100, 10, requests=5)}
    a, b = engine("llama-server", name="a"), engine("llama-server", name="b")
    assert only(engines.read(a, roots, client(routes)))["requests"] == 0
    assert only(engines.read(b, roots, client(routes)))["requests"] == 0
    routes["/metrics"] = metrics(150, 20, requests=7)
    assert only(engines.read(a, roots, client(routes)))["requests"] == 2


# ---------------------------------------------------------------- berth

T1, T2, T3 = "2026-12-21T10:00:00Z", "2026-12-21T10:00:05Z", "2026-12-21T10:00:10Z"


def _load(alias: str, *deps: str, **kw) -> dict:
    return {"id": f"id-{alias}", "names": [alias], "alias": alias, "revision": f"{alias}@1",
            "engine": "llama-server",
            "dependencies": [{"alias": d, "revision": f"{d}@1", "role": "draft"} for d in deps],
            "in_flight": 0, "queued": 0, "last_request_at": T1, "resident": False, **kw}


def _state(loaded=(), loading=(), workloads=()) -> dict:
    return {"workloads": list(workloads), "loaded": list(loaded), "loading": list(loading)}


@pytest.fixture
def berth(monkeypatch, roots):
    monkeypatch.setenv("BERTH_TEST_TOKEN", "test-hook")

    def read(state: object, counters: bool = True) -> dict:
        return engines.read(engine("berth", key_env="BERTH_TEST_TOKEN"), roots,
                            client({"/v1/state": state}), counters)
    return read


def _busy(report: dict) -> dict[str, bool]:
    assert report["reachable"], report
    assert all(m["loaded"] and m["requests"] is None for m in report["models"])
    return {m["alias"]: m["busy"] for m in report["models"]}


def test_berth_reports_loaded_and_loading_with_dependencies(berth):
    out = berth(_state([_load("coder", "draft", in_flight=1)],
                       [_load("chat", "chat-draft", queued=1), _load("idle")]))
    assert _busy(out) == {"coder": True, "draft": True, "chat": True, "chat-draft": True,
                          "idle": False}
    assert {m["revision"] for m in out["models"]} == {
        "coder@1", "draft@1", "chat@1", "chat-draft@1", "idle@1"}


def test_berth_load_without_a_name_still_reports_its_files(berth):
    out = berth(_state([_load("coder", "draft", names=[], revision="coder@old")]))
    assert _busy(out) == {"coder": False, "draft": False}
    assert {m["revision"] for m in out["models"]} == {"coder@old", "draft@1"}


def test_berth_reports_two_revisions_of_one_alias(berth):
    out = berth(_state([_load("m", in_flight=1), _load("m", id="w", revision="m@2")]))
    assert {m["revision"]: m["busy"] for m in out["models"]} == {"m@1": True, "m@2": False}


def test_berth_reports_its_workloads_loaded_or_not(berth):
    workloads = [{"name": "coding", "alias": "coder", "draft": "draft", "engine": "omlx"},
                 {"name": "chat", "alias": "chat", "draft": None, "engine": "omlx"}]
    out = berth(_state(workloads=workloads))
    assert out["reachable"] and out["models"] == []
    assert out["workloads"] == [{"name": "coding", "alias": "coder", "draft": "draft"},
                                {"name": "chat", "alias": "chat", "draft": None}]


def _without(key: str, data: dict) -> dict:
    return {k: v for k, v in data.items() if k != key}


@pytest.mark.parametrize("state", [
    _without("workloads", _state()),
    _without("loaded", _state()),
    _without("loading", _state()),
    _state() | {"workloads": None},
    _state() | {"loaded": {}},
    _state([_without("dependencies", _load("coder"))]),     # its draft is not known
    _state([_without("revision", _load("coder"))]),
    _state([_without("id", _load("coder"))]),
    _state([_load("coder", id="")]),
    _state([_load("coder", id=7)]),
    _state([_without("names", _load("coder"))]),
    _state(loading=[_load("coder", names=None)]),
    _state([_load("coder", names="coding")]),
    _state(loading=[_load("coder", dependencies=[{"alias": "draft", "role": "draft"}])]),
    _state([_load("")]),
    _state(workloads=[{"name": "coding", "draft": None}]),
    _state(workloads=[{"name": "coding", "alias": "coder"}]),
])
def test_berth_state_that_may_hide_a_use_is_not_reachable(berth, state):
    out = berth(state)
    assert not out["reachable"] and out["models"] == []


def test_berth_request_between_two_reads_counts_as_use(berth):
    def state(at, *more):
        return _state([_load("coder", last_request_at=at), *more])

    assert _busy(berth(state(T1))) == {"coder": False}    # the first read is the baseline
    assert _busy(berth(state(T1))) == {"coder": False}
    assert _busy(berth(state(T2), counters=False)) == {"coder": True}
    assert _busy(berth(state(T2))) == {"coder": True}     # not swallowed by the fresh read
    assert _busy(berth(state(T2))) == {"coder": False}
    assert _busy(berth(state(T2, _load("chat")))) == {"coder": False, "chat": True}
    assert _busy(berth(_state())) == {}


def test_berth_tells_two_loads_of_one_alias_apart_by_id(berth):
    """After a workload's settings are edited, its old and new loads differ only by id."""
    def state(new_at=T2):
        return _state([_load("coder", id="old", names=[], last_request_at=T1),
                       _load("coder", id="new", names=["coding"], last_request_at=new_at)])

    assert [_busy(berth(state())) for _ in range(3)] == [{"coder": False}] * 3
    assert _busy(berth(state(T3))) == {"coder": True}
    assert _busy(berth(state(T3))) == {"coder": False}


def test_berth_load_keeps_its_id_when_it_has_loaded(berth):
    assert _busy(berth(_state(loading=[_load("coder", names=[])]))) == {"coder": False}
    assert _busy(berth(_state([_load("coder", names=["coding"])]))) == {"coder": False}
    assert _busy(berth(_state([_load("coder", last_request_at=T2)]))) == {"coder": True}


def test_berth_forgets_the_request_times_of_loads_no_longer_listed(berth):
    def known() -> dict:
        return adapters._LAST_REQUEST["berth"]

    berth(_state([_load("coder", id="1")], [_load("coder", id="2", last_request_at=T2)]))
    assert known() == {"1": T1, "2": T2}
    berth(_state([_load("coder", id="2", last_request_at=T2)]), counters=False)
    assert known() == {"1": T1, "2": T2}                  # the fresh read before a removal
    berth(_state([_load("coder", id="2", last_request_at=T2)]))
    assert known() == {"2": T2}
    berth(_state())
    assert known() == {}


def test_a_berth_state_that_cannot_be_read_forgets_nothing(berth):
    idle = _load("chat")
    berth(_state([_load("coder"), idle]))
    asked = _load("coder", last_request_at=T2)
    for unreadable in ((503, "starting"), _without("loading", _state()),
                       _state([asked, _without("id", idle)])):
        assert not berth(unreadable)["reachable"]
    assert _busy(berth(_state([asked, idle]))) == {"coder": True, "chat": False}


def test_berth_request_times_are_kept_per_engine_entry(monkeypatch, roots):
    monkeypatch.setenv("BERTH_TEST_TOKEN", "test-hook")

    def read(name: str, at: str) -> dict:
        return _busy(engines.read(engine("berth", name=name, key_env="BERTH_TEST_TOKEN"), roots,
                                  client({"/v1/state": _state([_load("m", last_request_at=at)])})))

    for _ in range(2):                                    # the same id behind both
        assert read("one", T1) == read("two", T2) == {"m": False}


def test_berth_load_that_was_never_asked_is_idle_until_it_is(berth):
    berth(_state())
    for at, busy in ((None, False), (T1, True), (None, False), (T1, False), (T2, True)):
        assert _busy(berth(_state([_load("coder", last_request_at=at)]))) == {"coder": busy}


def test_berth_load_shared_by_two_names_is_one_load(berth):
    def state(at, names):
        return _state([_load("coder", "draft", names=names, last_request_at=at)])

    assert _busy(berth(state(T1, ["coding", "coder"]))) == {"coder": False, "draft": False}
    assert _busy(berth(state(T2, ["coding", "coder"]))) == {"coder": True, "draft": True}
    assert _busy(berth(state(T2, ["coder"]))) == {"coder": False, "draft": False}


def test_berth_names_the_engine_each_load_runs_in(berth):
    out = berth(_state([_load("coder", "shared"), _load("chat", "shared", engine="omlx"),
                        _load("odd", engine=None)]))
    assert {m["alias"]: m["backend"] for m in out["models"]} == {
        "coder": "llama-server", "chat": "omlx", "shared": "llama-server, omlx", "odd": None}


def _counted(*loaded, since=T1, **counts) -> dict:
    """A state with Berth's request counts, by alias at revision `<alias>@1`."""
    return _state(loaded) | {"requests": {"since": since, "counts": [
        {"alias": a, "revision": f"{a}@1", "count": n} for a, n in counts.items()]}}


def _requests(report: dict) -> dict[str, tuple[bool, int]]:
    assert report["reachable"], report
    assert report["capabilities"]["can"]["requests"] is True
    return {m["alias"]: (m["loaded"], m["requests"]) for m in report["models"]}


def test_berth_request_counts_are_the_difference_since_the_last_read(berth):
    loaded = _load("coder")
    assert _requests(berth(_counted(loaded, coder=40))) == {"coder": (True, 0)}   # the baseline
    assert _requests(berth(_counted(loaded, coder=43))) == {"coder": (True, 3)}
    assert _requests(berth(_counted(loaded, coder=43))) == {"coder": (True, 0)}


def test_berth_counts_a_model_that_is_no_longer_loaded(berth):
    berth(_counted(coder=1))
    out = berth(_counted(coder=4, chat=2))       # `chat` had none before: all of it is new
    assert _requests(out) == {"coder": (False, 3), "chat": (False, 2)}
    assert {m["revision"] for m in out["models"]} == {"coder@1", "chat@1"}
    assert berth(_counted(coder=4, chat=2))["models"] == []


def test_berth_counts_begin_again_when_berth_restarts(berth):
    berth(_counted(coder=9))
    assert _requests(berth(_counted(since=T2, coder=12))) == {"coder": (False, 12)}


def test_berth_counts_are_not_swallowed_by_a_fresh_or_failed_read(berth):
    berth(_counted(coder=1))
    assert _requests(berth(_counted(coder=3), counters=False)) == {"coder": (False, 2)}
    assert not berth((503, "starting"))["reachable"]
    assert _requests(berth(_counted(coder=4))) == {"coder": (False, 3)}


@pytest.mark.parametrize("block", [
    None, [], {}, {"since": T1}, {"since": T1, "counts": {}}, {"counts": []},
    {"since": T1, "counts": [{"alias": "coder", "count": 1}]},
    {"since": T1, "counts": [{"alias": "coder", "revision": "coder@1", "count": "1"}]},
    {"since": T1, "counts": [{"alias": "coder", "revision": "coder@1", "count": -1}]},
])
def test_berth_without_readable_counts_keeps_the_estimate(berth, block):
    """An older Berth sends none. The counts are statistics: the guard does not need them."""
    state = _state([_load("coder", in_flight=1)])
    out = berth(state if block is None else state | {"requests": block})
    assert _busy(out) == {"coder": True}
    assert out["capabilities"]["can"]["requests"] is False


# ---------------------------------------------------------------- mlx-serve

def _mlx_serve(*rows, usage=None):
    """Rows as (id, state), or whole. Without `usage` it runs without --metrics."""
    data = [r if isinstance(r, dict) else
            {"id": r[0], "object": "model", "owned_by": "mlx-serve", "state": r[1],
             "loaded": r[1] == "ready"} for r in rows]
    counted = (503, {"error": {"message": "Metrics are not enabled on this server."}}) \
        if usage is None else {"requests_running": 0, "usage": usage}
    return {"/v1/models": {"object": "list", "data": data}, "/metrics.json": counted}


def test_mlx_serve_finds_a_model_below_its_folder(roots, monkeypatch):
    monkeypatch.setenv("IMAGE_KEY", "secret")
    e = engine("mlx-serve", key_env="IMAGE_KEY", model_dir=str(roots["mac-ssd"] / "hf"))
    seen = []
    r = engines.read(e, roots, client(_mlx_serve(
        ("o/flux", "ready"), ("o/other", "unloaded"), ("o/broken", "error")), seen))
    by = {m["model"]: m for m in r["models"]}
    assert (by["o/flux"]["tier"], by["o/flux"]["dir"], by["o/flux"]["file"]) == \
        ("mac-ssd", "hf/o/flux", None)
    assert by["o/flux"]["loaded"] and by["o/flux"]["backend"] == "mlx-serve"
    assert "loading" not in by["o/flux"] and "discovered" not in by["o/flux"]
    assert not by["o/other"]["loaded"] and not by["o/broken"]["loaded"]
    assert r["loads"] == "itself"
    assert engines.loaded_under([r], "mac-ssd", "hf/o/flux")
    assert not engines.loaded_under([r], "mac-ssd", "hf/o/other")
    # It only reads, and with the key.
    assert [(q.method, q.url.path) for q in seen] == [("GET", "/v1/models"),
                                                     ("GET", "/metrics.json")]
    assert all(q.headers["Authorization"] == "Bearer secret" for q in seen)


def test_mlx_serve_follows_the_links_of_its_folder(roots, tmp_path, monkeypatch):
    real, links = roots["mac-ssd"] / "hf" / "o" / "flux", tmp_path / "state" / "models"
    real.mkdir(parents=True)
    (links / "o").mkdir(parents=True)
    link = links / "o" / "flux"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Windows without Developer Mode cannot create unprivileged links.
        resolve = Path.resolve
        monkeypatch.setattr(Path, "resolve", lambda p, strict=False:
                            resolve(real if p == link else p, strict=strict))
    e = engine("mlx-serve", model_dir=str(links))
    r = engines.read(e, roots, client(_mlx_serve(("o/flux", "ready"), ("o/gone", "ready"))))
    by = {m["model"]: m for m in r["models"]}
    assert (by["o/flux"]["tier"], by["o/flux"]["dir"]) == ("mac-ssd", "hf/o/flux")
    assert by["o/gone"]["loaded"] and by["o/gone"]["dir"] is None   # unknown: guards the tier


@pytest.mark.parametrize("name", ["../../flash/hf/o/m", "o/../../m", "/etc", "..", ".",
                                  "o\\..\\..\\m"])
def test_an_mlx_serve_id_does_not_lead_out_of_its_folder(roots, name):
    e = engine("mlx-serve", model_dir=str(roots["mac-ssd"] / "hf"))
    m = only(engines.read(e, roots, client(_mlx_serve((name, "ready")))))
    assert m["loaded"] and m["tier"] is None and m["dir"] is None


def test_mlx_serve_without_its_folder_maps_ids_by_hand(roots):
    routes = _mlx_serve(("flux", "ready"))
    m = only(engines.read(engine("mlx-serve"), roots, client(routes)))
    assert m["loaded"] and m["dir"] is None
    e = engine("mlx-serve", models={"flux": "mac-ssd:hf/o/flux"})
    m = only(engines.read(e, roots, client(routes)))
    assert (m["tier"], m["dir"]) == ("mac-ssd", "hf/o/flux")


@pytest.mark.parametrize("row,loaded,loading", [
    ({"state": "ready", "loaded": True}, True, False),
    ({"state": "loading", "loaded": False}, True, True),
    ({"state": "evicting", "loaded": False}, True, False),    # its files are still open
    ({"state": "unloaded", "loaded": False}, False, False),
    ({"state": "error", "loaded": False}, False, False),
    ({"state": "warming", "loaded": False}, True, True),      # a word of a later version
    ({"loaded": True}, True, False),
    ({"loaded": False}, False, False),
    ({}, True, True),                                         # it does not say
])
def test_mlx_serve_states(roots, row, loaded, loading):
    m = only(engines.read(engine("mlx-serve"), roots, client(_mlx_serve({"id": "m", **row}))))
    assert (m["loaded"], m.get("loading", False)) == (loaded, loading)


def test_mlx_serve_models_of_other_machines_are_not_loaded_here(roots):
    m = only(engines.read(engine("mlx-serve"), roots, client(_mlx_serve(
        ("m", "unloaded"),
        {"id": "m@studio", "loaded": True, "state": "ready", "lan_peer": "studio"},
        {"id": "big@cloud", "loaded": True, "provider": "cloud"}))))
    assert m["model"] == "m"


def test_mlx_serve_counts_images_texts_and_embeddings(roots):
    e = engine("mlx-serve")
    rows = [("flux", "ready"), ("chat", "ready")]

    def read(*usage):
        found = engines.read(e, roots, client(_mlx_serve(*rows, usage=list(usage))))
        return {m["model"]: (m["requests"], m["tokens_in"], m["tokens_out"])
                for m in found["models"]}

    assert read() == {"flux": (0, 0, 0), "chat": (0, 0, 0)}     # no row before the first use
    flux = {"model": "flux", "requests": 0, "media_requests": 1, "media_ns": 9}
    chat = {"model": "chat", "requests": 2, "prompt_tokens": 70, "cached_tokens": 10,
            "generation_tokens": 30, "embedding_requests": 1, "embedding_tokens": 5}
    assert read(flux, chat) == {"flux": (1, 0, 0), "chat": (3, 75, 30)}
    assert read(flux, chat) == {"flux": (0, 0, 0), "chat": (0, 0, 0)}
    assert read({**flux, "media_requests": 3}, chat)["flux"] == (2, 0, 0)


@pytest.mark.parametrize("counted", [(503, {}), (404, {}), (401, {}), "not json", [], {}])
def test_mlx_serve_without_counters_still_says_what_is_loaded(roots, counted):
    routes = {**_mlx_serve(("m", "ready")), "/metrics.json": counted}
    m = only(engines.read(engine("mlx-serve"), roots, client(routes)))
    assert m["loaded"]
    assert (m["requests"], m["tokens_in"], m["tokens_out"]) == (None, 0, 0)


@pytest.mark.parametrize("listed", [
    (401, {"error": "no key"}), (503, {"error": "not ready"}), {}, [], {"data": None},
    {"data": [{"state": "ready"}]}])
def test_mlx_serve_that_cannot_say_what_it_has_loaded_is_not_reachable(roots, listed):
    routes = {**_mlx_serve(usage=[]), "/v1/models": listed}
    r = engines.read(engine("mlx-serve"), roots, client(routes))
    assert r["reachable"] is False and r["models"] == [] and r["error"]


# ---------------------------------------------------------------- capability reports

LLAMA_ROUTES = {"/props": {"model_path": "/x/m.gguf"}, "/slots": []}
ROUTER = {"/models": {"data": [{"id": "a", "status": {"value": "unloaded"}}]}}
LOADED_ROUTER = {"/models": {"data": [{"id": "a", "status": {"value": "loaded"}}]}}
OMLX_ROUTES = {"/admin/api/models": [{"id": "a", "loaded": True}]}


@pytest.mark.parametrize("kind,routes,can,cannot", [
    ("lm-studio", {"/api/v1/models": LMS_V1}, {"loaded"},
     {"busy", "requests", "tokens", "backend", "refresh"}),
    ("llama-server", LLAMA_ROUTES, {"loaded", "busy", "backend"},
     {"requests", "tokens", "refresh"}),
    ("llama-server", {**LLAMA_ROUTES, "/metrics": metrics(1, 1)},
     {"loaded", "busy", "backend", "tokens"}, {"requests", "refresh"}),
    ("llama-server", {"/props": {"model_path": "/x/m.gguf"}, "/slots": (501, {}),
                      "/metrics": metrics(1, 1, requests=1)},
     {"loaded", "busy", "backend", "tokens", "requests"}, {"refresh"}),
    ("llama-server", {"/props": {"model_path": "/x/m.gguf"}, "/slots": (501, {})},
     {"loaded", "backend"}, {"busy", "requests", "tokens", "refresh"}),
    # A router with nothing loaded cannot be asked about counters: not known, not "no".
    ("llama-server", ROUTER, {"loaded", "backend"}, {"refresh"}),
    ("llama-server", LOADED_ROUTER, {"loaded", "backend"},
     {"busy", "requests", "tokens", "refresh"}),
    ("llama-server", {**LOADED_ROUTER, "/metrics": metrics(1, 1)},
     {"loaded", "busy", "backend", "tokens"}, {"requests", "refresh"}),
    ("omlx", OMLX_ROUTES, {"loaded", "refresh"}, {"busy", "requests", "tokens", "backend"}),
    ("omlx", {**OMLX_ROUTES, "/admin/api/activity": {}, "/admin/api/stats": {
        "requests": 1, "prompt_tokens": 1}},
     {"loaded", "refresh", "busy", "requests", "tokens"}, {"backend"}),
    ("omlx", {"/admin/api/models": [], "/admin/api/activity": {}},     # no model to ask about
     {"loaded", "refresh", "busy"}, {"backend"}),
    ("splash", {"/v1/models": {"data": [{"id": "a"}]}}, {"backend"},
     {"loaded", "busy", "requests", "tokens", "refresh"}),
    ("basalt", _basalt("o/m"), {"loaded", "backend"},
     {"busy", "requests", "tokens", "refresh"}),
    ("basalt", _basalt("o/m", activeRequests=0, totalRequests=0, totalTokensGenerated=0),
     {"loaded", "backend", "busy", "requests", "tokens"}, {"refresh"}),
    ("mlx-serve", _mlx_serve(("m", "ready")), {"loaded", "backend"},
     {"busy", "requests", "tokens", "refresh"}),
    ("mlx-serve", _mlx_serve(("m", "ready"), usage=[]),
     {"loaded", "backend", "requests", "tokens"}, {"busy", "refresh"}),
    ("llama-swap", {"/running": []}, {"loaded"},
     {"busy", "requests", "tokens", "backend", "refresh"}),
    ("llama-swap", {"/running": [], "/api/metrics/activity": []},
     {"loaded", "requests", "tokens"}, {"busy", "backend", "refresh"}),
])
def test_an_engine_report_says_what_can_and_cannot_be_read(roots, kind, routes, can, cannot):
    r = engines.read(engine(kind), roots, client(routes))
    assert r["reachable"], r
    assert r["capabilities"]["version"] == 1
    said = r["capabilities"]["can"]
    assert {k for k, v in said.items() if v} == can
    assert {k for k, v in said.items() if not v} == cannot


def test_an_omlx_behind_berth_cannot_be_refreshed_from_here(roots):
    r = engines.read(engine("omlx", front_door="berth"), roots, client(OMLX_ROUTES))
    assert r["capabilities"]["can"]["refresh"] is False
    assert r["capabilities"]["can"]["loaded"] is True


def test_berth_says_what_can_and_cannot_be_read(berth):
    assert berth(_state())["capabilities"] == {"version": 1, "can": {
        "loaded": True, "busy": True, "requests": False, "tokens": False, "backend": True,
        "refresh": False}}


def test_an_engine_that_did_not_answer_says_nothing_of_its_capabilities(roots):
    assert "capabilities" not in engines.read(engine("omlx"), roots, down())
    assert "capabilities" not in engines.read(engine("unheard-of"), roots, down())


def test_the_backend_is_only_what_the_engine_shows(roots):
    """One process with one model runs it itself. oMLX and llama-swap may hand it to
    another engine and do not say so: not reported, never guessed from the type."""
    assert only(engines.read(engine("llama-server"), roots,
                             client(LLAMA_ROUTES)))["backend"] == "llama-server"
    assert only(engines.read(engine("splash"), roots, client(
        {"/v1/models": {"data": [{"id": "a"}]}})))["backend"] == "splash"
    assert only(engines.read(engine("omlx"), roots, client(OMLX_ROUTES)))["backend"] is None


# ---------------------------------------------------------------- still loading

def test_a_model_still_being_loaded_is_reported_so(roots):
    """It counts as loaded for the in-use guard, but it may still fail (issue 235)."""
    r = engines.read(engine("llama-server"), roots, client({"/models": {"data": [
        {"id": "up", "status": {"value": "loaded"}},
        {"id": "coming", "status": {"value": "loading"}},
        {"id": "down", "status": {"value": "unloaded"}}]}}))
    assert {m["model"]: (m["loaded"], m.get("loading", False)) for m in r["models"]} == {
        "up": (True, False), "coming": (True, True), "down": (False, False)}

    r = engines.read(engine("omlx"), roots, client({
        "/admin/api/models": {"models": [
            {"id": "up", "loaded": True}, {"id": "silent"}, {"id": "coming", "loaded": False},
            {"id": "asked", "loaded": False}, {"id": "flag", "is_loading": True, "loaded": True},
            {"id": "down", "loaded": False}]},
        "/admin/api/activity": {
            "requests": ["asked"], "active_models": {"models": [
                {"id": "up"}, {"id": "silent"}, {"id": "coming", "is_loading": True}]}}}))
    assert {m["model"]: (m["loaded"], m.get("loading", False)) for m in r["models"]} == {
        "up": (True, False), "silent": (True, False), "coming": (True, True),
        "asked": (True, True), "flag": (True, True), "down": (False, False)}
