"""Provider setup for the assistant's LLM calls (issue 138): values saved in Settings override
harbor.yml (ADR 0005), Reset goes back to the file, the key is only ever an environment
variable, and the Test button names its failures."""

from __future__ import annotations

import json

import httpx
import pytest

from modelharbor.config import LLMConfig
from modelharbor.llm.client import LLMClient

TOKEN = "not-a-real-admin-token"   # an obviously fake token
KEY = "not-a-real-llm-key"
FILE_URL = "http://gateway.example.lan:4000/v1"
SAVED = {"base_url": "http://192.0.2.10:4000/v1", "model": "coding-default", "timeout_s": 30}


def gateway(seen: list[httpx.Request], models=("automation-fast", "coding-default"),
            status: int = 200, body=None):
    """A mocked OpenAI-compatible gateway: lists `models`, answers any chat."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/models"):
            if status != 200:
                return httpx.Response(status, json={"error": "no"})
            return httpx.Response(200, json=body if body is not None else {
                "object": "list", "data": [{"id": m, "object": "model"} for m in models]})
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '{"query":"q","formats":[],"sort":"best","max_gb":null}'}}]})

    return httpx.MockTransport(handler)


@pytest.fixture
def app_llm(client):
    """Install a client built from the file's values, with a key, on a mocked gateway."""
    seen: list[httpx.Request] = []

    def install(**kw) -> list[httpx.Request]:
        client.app.state.llm = LLMClient(LLMConfig(base_url=FILE_URL), KEY,
                                         gateway(seen, **kw))
        return seen

    return install


# ------------------------------------------------------------------ precedence
def test_without_a_saved_value_the_file_is_in_force(client, app_llm):
    seen = app_llm()
    llm = client.get("/api/settings").json()["llm"]
    assert llm["source"] == "config"
    assert (llm["base_url"], llm["model"], llm["timeout_s"]) == (FILE_URL, "automation-fast", 60)
    assert llm["file"] == {"base_url": FILE_URL, "model": "automation-fast", "timeout_s": 60}
    client.post("/api/assistant/search", json={"text": "x"})
    assert str(seen[-1].url) == FILE_URL + "/chat/completions"
    assert json.loads(seen[-1].content)["model"] == "automation-fast"


def test_a_saved_value_overrides_the_file_and_the_assistant_uses_it(client, app_llm):
    seen = app_llm()
    r = client.put("/api/settings/llm", json=SAVED)
    assert r.status_code == 200
    assert r.json()["source"] == "manual" and r.json()["base_url"] == SAVED["base_url"]
    llm = client.get("/api/settings").json()["llm"]
    assert (llm["source"], llm["model"], llm["timeout_s"]) == ("manual", "coding-default", 30)
    assert llm["file"]["base_url"] == FILE_URL   # what Reset goes back to
    assert client.post("/api/assistant/search", json={"text": "x"}).status_code == 200
    assert str(seen[-1].url) == SAVED["base_url"] + "/chat/completions"
    assert json.loads(seen[-1].content)["model"] == "coding-default"
    assert seen[-1].headers["authorization"] == f"Bearer {KEY}"   # the key still comes along


def test_reset_goes_back_to_the_file_value(client, app_llm):
    seen = app_llm()
    client.put("/api/settings/llm", json=SAVED)
    r = client.delete("/api/settings/llm")
    assert r.status_code == 200 and r.json()["source"] == "config"
    assert r.json()["base_url"] == FILE_URL
    client.post("/api/assistant/search", json={"text": "x"})
    assert str(seen[-1].url) == FILE_URL + "/chat/completions"
    # Resetting again changes nothing.
    assert client.delete("/api/settings/llm").json()["source"] == "config"


def test_saving_again_replaces_the_saved_values(client, app_llm):
    seen = app_llm()
    client.put("/api/settings/llm", json=SAVED)
    client.post("/api/assistant/search", json={"text": "x"})
    client.put("/api/settings/llm", json={**SAVED, "model": "writing-quality"})
    client.post("/api/assistant/search", json={"text": "x"})
    assert json.loads(seen[-1].content)["model"] == "writing-quality"


@pytest.mark.parametrize("body", [
    {**SAVED, "base_url": "gateway.example.lan:4000/v1"},       # no scheme
    {**SAVED, "base_url": "ftp://gateway.example.lan/v1"},
    {**SAVED, "base_url": "http://user:pw@gateway.example.lan/v1"},  # a secret in the URL
    {**SAVED, "base_url": "http://gateway.example.lan:abc/v1"},      # a port httpx refuses
    {**SAVED, "base_url": "http:///v1"},                              # no host
    {**SAVED, "model": "  "},
    {**SAVED, "timeout_s": 0},
    {**SAVED, "timeout_s": 601},
])
def test_bad_values_are_refused_and_nothing_is_saved(client, app_llm, body):
    app_llm()
    assert client.put("/api/settings/llm", json=body).status_code == 422
    assert client.get("/api/settings").json()["llm"]["source"] == "config"


# ------------------------------------------------------------------ the key
def test_the_key_is_named_never_stored_or_echoed(client, app_llm, monkeypatch):
    app_llm()
    llm = client.get("/api/settings").json()["llm"]
    assert llm["key_env"] == "MODELHARBOR_LLM_API_KEY" and llm["key_set"] is True
    r = client.put("/api/settings/llm", json={**SAVED, "api_key": "sneaky"})
    assert r.status_code == 200   # an unknown field is ignored, never stored
    for text in (r.text, client.get("/api/settings").text,
                 client.post("/api/settings/llm/test").text):
        assert KEY not in text and "sneaky" not in text
    from modelharbor.catalog.models import Setting
    from modelharbor.db import new_session
    with new_session() as session:
        stored = json.dumps([s.value for s in session.query(Setting).all()])
    assert KEY not in stored and "sneaky" not in stored and "api_key" not in stored


def test_key_set_is_false_without_the_variable(client):
    # The fixture's settings have no key (MODELHARBOR_LLM_API_KEY unset in tests).
    client.app.state.llm = LLMClient(LLMConfig(), None)
    assert client.get("/api/settings").json()["llm"]["key_set"] is False


# ------------------------------------------------------------------ admin token
def test_saving_resetting_and_testing_need_the_admin_token_when_set(client, app_llm,
                                                                    monkeypatch):
    app_llm()
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    for method, path, body in (("PUT", "/api/settings/llm", SAVED),
                               ("DELETE", "/api/settings/llm", None),
                               ("POST", "/api/settings/llm/test", None)):
        r = client.request(method, path, json=body)
        assert r.status_code == 401 and r.json()["detail"] == "this needs the admin token"
    assert client.get("/api/settings").json()["llm"]["source"] == "config"   # nothing saved
    h = {"X-Admin-Token": TOKEN}
    assert client.put("/api/settings/llm", json=SAVED, headers=h).json()["source"] == "manual"
    assert client.post("/api/settings/llm/test", headers=h).status_code == 200
    assert client.delete("/api/settings/llm", headers=h).json()["source"] == "config"


# ------------------------------------------------------------------ Test button
def test_test_passes_when_the_model_is_listed(client, app_llm):
    seen = app_llm()
    out = client.post("/api/settings/llm/test").json()
    assert out["ok"] is True and out["result"] == "ok"
    assert out["models"] == ["automation-fast", "coding-default"]
    # One GET /models, no completion request.
    assert [(r.method, str(r.url)) for r in seen] == [("GET", FILE_URL + "/models")]


def test_test_uses_the_saved_values(client, app_llm):
    seen = app_llm(models=("coding-default",))
    client.put("/api/settings/llm", json=SAVED)
    out = client.post("/api/settings/llm/test").json()
    assert out["result"] == "ok" and out["base_url"] == SAVED["base_url"]
    assert str(seen[-1].url) == SAVED["base_url"] + "/models"


def test_test_names_a_model_that_is_not_listed(client, app_llm):
    app_llm(models=("something-else",))
    out = client.post("/api/settings/llm/test").json()
    assert out["ok"] is False and out["result"] == "model_not_listed"
    assert "automation-fast" in out["message"] and out["models"] == ["something-else"]


def test_test_names_a_refused_key(client, app_llm):
    app_llm(status=401)
    out = client.post("/api/settings/llm/test").json()
    assert out["ok"] is False and out["result"] == "unauthorized"
    assert "401" in out["message"] and "MODELHARBOR_LLM_API_KEY is set" in out["message"]


def test_test_names_an_unreachable_provider(client):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client.app.state.llm = LLMClient(LLMConfig(base_url=FILE_URL), None,
                                     httpx.MockTransport(refuse))
    out = client.post("/api/settings/llm/test").json()
    assert out["ok"] is False and out["result"] == "unreachable"
    assert FILE_URL in out["message"]


def test_test_names_other_failures(client, app_llm):
    app_llm(status=500)
    assert client.post("/api/settings/llm/test").json()["result"] == "error"
    app_llm(body={"not": "a list"})
    out = client.post("/api/settings/llm/test").json()
    assert out["result"] == "error" and "model list" in out["message"]


def test_test_never_sends_a_completion_even_when_llm_calls_are_disabled(client):
    # The fixture disables llm.enabled; the Test still only lists models.
    seen: list[httpx.Request] = []
    client.app.state.llm = LLMClient(LLMConfig(enabled=False), None, gateway(seen))
    assert client.get("/api/settings").json()["llm"]["enabled"] is False
    client.post("/api/settings/llm/test")
    assert [r.method for r in seen] == ["GET"]
