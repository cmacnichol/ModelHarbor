"""What an MCP client is told when a request would remove copies, when the service gives no
answer, and when something else answers in its place."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from test_automation import _add, _call, _copies, _jobs, _move, _set, env  # noqa: F401

from modelharbor.mcp_server import build

ADMIN = "test-admin-token"
WRITES = {
    "request_move": {"model": "m", "tier": "ssd"},
    "request_download": {"repo": "org/m-GGUF"},
    "report_usage": {"model": "m"},
    "set_engine_support": {"model": "m", "engine": "omlx", "setting": "works"},
    "request_automatic": {"model": "m"},
    "withdraw_move": {"request": 1},
    "withdraw_download": {"job": 1},
    "set_note": {"model": "m", "note": "n"},
    "set_tags": {"model": "m", "tags": ["a"]},
    "rename_tag": {"tag": "a", "to": "b"},
    "delete_tag": {"tag": "a"},
    "hold_revision": {"model": "m"},
    "protect_model": {"model": "m"},
    "check_updates": {}, "link_speech_file": {"model": "m", "file": "c"},
    "unlink_speech_file": {"model": "m", "file": "c"},
    
}
READS = {
    "list_tiers": {}, "list_models": {}, "get_model": {"model": "m"}, "list_in_use": {},
    "list_engines": {}, "list_workloads": {}, "list_jobs": {}, "get_transfer_stats": {},
    "list_moves": {}, "search_models": {"query": "m"}, "get_source_model": {"repo": "org/m"},
    "list_agents": {}, "evaluate_tiers": {}, "get_automation": {},
    "list_speech_files": {"model": "m"},
}
TOOLS = sorted((READS | WRITES).items())


def _requests(client) -> dict[int, dict]:
    """The move requests, by id, as an MCP client reads them."""
    return {m["id"]: m for m in _call(build(client), "list_moves")["requests"]}


# ------------------------------------------------------------------ copies a request removes
@pytest.mark.parametrize("tier, left", [
    ("flash", {"flash": "verified"}),
    ("archive", {"archive": "verified"}),   # retired
])
def test_keeping_a_model_on_a_colder_tier_says_it_removes_the_hotter_copies(
        env, tier, left):  # noqa: F811
    client, worker, _ = env
    _add("m", on=("ssd", "flash"))
    req = _call(build(client), "request_move", model="m", tier=tier, keep=True)
    assert (req["state"], req["assign"], req["remove_hotter"]) == ("pending", True, True)
    assert _requests(client)[req["id"]]["remove_hotter"] is True   # what the user approves
    worker.tick()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}

    done = client.post(f"/api/moves/{req['id']}/approve").json()
    assert (done["state"], done["remove_hotter"]) == ("done", True)
    for _ in range(3):
        worker.tick()
    assert _copies(client, "m") == left
    assert _requests(client)[req["id"]]["remove_hotter"] is True   # as it was approved


def test_keeping_a_model_on_the_hottest_tier_removes_nothing(env):  # noqa: F811
    client, worker, _ = env
    _add("m")
    req = _call(build(client), "request_move", model="m", tier="ssd", keep=True)
    assert (req["assign"], req["remove_hotter"]) == (True, False)
    assert client.post(f"/api/moves/{req['id']}/approve").json()["remove_hotter"] is False
    worker.tick()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}


def test_a_waiting_assignment_follows_the_copies_there_are_now(env):  # noqa: F811
    """A model that reaches a hotter tier while the request waits loses that copy too."""
    client, worker, _ = env
    _add("m")
    _set(client, demand="auto", demand_uses=1)
    req = _call(build(client), "request_move", model="m", tier="flash", keep=True)
    assert req["remove_hotter"] is False
    assert client.post("/api/usage", json={"artifact": "m"}).status_code == 204
    worker.tick()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}
    assert _requests(client)[req["id"]]["remove_hotter"] is True
    assert client.post(f"/api/moves/{req['id']}/approve").json()["remove_hotter"] is True


def test_a_waiting_one_time_move_removes_only_what_it_said(env):  # noqa: F811
    client, worker, _ = env
    _add("m", on=("ssd",))
    req = _move(client, "m", "flash", source="mcp").json()
    assert (req["state"], req["remove_hotter"]) == ("pending", True)
    client.post(f"/api/moves/{req['id']}/approve")
    worker.tick()
    assert _jobs(client) == [("copy", "m", "flash", "request", "done"),
                             ("remove", "m", "ssd", "request", "done")]


# ------------------------------------------------------------------ no answer, or another's
def _error(answer, tool: str, args: dict) -> str:
    """The text the client gets from `tool` when `answer` is all the service gives."""
    client = httpx.Client(base_url="http://192.0.2.1:8765", headers={"X-Admin-Token": ADMIN},
                          transport=httpx.MockTransport(answer))
    with pytest.raises(ToolError) as failed:
        asyncio.run(build(client).call_tool(tool, args))
    # The SDK keeps the text of an unexpected error from the client.
    assert not isinstance(failed.value, UnexpectedToolError), failed.value
    text = str(failed.value)
    assert ADMIN not in text and "192.0.2.1" not in text
    return text


def _fails(error: type[httpx.RequestError], text: str = ""):
    def answer(request: httpx.Request) -> httpx.Response:
        raise error(text, request=request)
    return answer


def test_every_tool_is_covered_here():
    tools = asyncio.run(build(httpx.Client(base_url="http://192.0.2.1:8765")).list_tools())
    assert sorted(t.name for t in tools) == [name for name, _ in TOOLS]


@pytest.mark.parametrize("tool, args", TOOLS)
def test_a_service_that_is_down_is_named_as_that(tool, args):
    text = _error(_fails(httpx.ConnectError, "[Errno 111] Connection refused"), tool, args)
    assert "ModelHarbor did not answer: connection refused" in text
    assert "Nothing was asked of it" in text and "MODELHARBOR_URL" in text


@pytest.mark.parametrize("tool, args, unsure", [
    ("request_move", WRITES["request_move"], "look at list_moves before asking again"),
    ("request_download", WRITES["request_download"], "look at list_jobs before asking again"),
    ("report_usage", WRITES["report_usage"], "Whether the use was recorded is not known"),
    ("list_jobs", {}, "Nothing was read"),
])
@pytest.mark.parametrize("error, reason", [
    (httpx.ReadTimeout, "no answer came in time"),
    (httpx.RemoteProtocolError, "closed without an HTTP answer"),
])
def test_a_request_that_was_sent_may_have_been_carried_out(tool, args, unsure, error, reason):
    text = _error(_fails(error), tool, args)
    assert reason in text and unsure in text and "Nothing was asked of it" not in text


@pytest.mark.parametrize("body", [b"", b"Moved Permanently"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("tool, args", sorted(WRITES.items()))
def test_a_redirect_is_never_success(tool, args, status, body):
    where = {"Location": "https://login.example.lan/start"}
    text = _error(lambda r: httpx.Response(status, headers=where, content=body), tool, args)
    assert f"a redirect ({status}) came back" in text and "did not get the request" in text
    assert "login.example.lan" not in text


@pytest.mark.parametrize("tool, args", TOOLS)
@pytest.mark.parametrize("status, body", [(302, b""), (200, b"<html>Sign in</html>"), (200, b"")])
def test_an_answer_that_is_not_the_services_is_an_error_for_every_tool(tool, args, status, body):
    text = _error(lambda r: httpx.Response(status, content=body), tool, args)
    assert "a redirect (302)" in text if status == 302 else "is not ModelHarbor's" in text
    assert "Sign in" not in text


def test_an_engine_setting_that_got_no_answer_may_have_been_changed():
    """The read before the change answers; the change itself gets no answer."""
    row = {"type": "omlx", "state": "unknown", "works": False, "last_seen": None}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(200, json=[{"id": 1, "label": "m", "engine_support": [row]}])
    text = _error(answer, "set_engine_support", WRITES["set_engine_support"])
    assert "no answer came in time" in text and "look at get_model" in text


def test_a_model_card_behind_a_redirect_is_an_error():
    """The card is the one answer read as text, so nothing else would notice."""
    def answer(request: httpx.Request) -> httpx.Response:
        if "/card/" in request.url.path:
            return httpx.Response(302)
        return httpx.Response(200, json={"summary": {"repo": "org/m"}})
    assert "a redirect (302)" in _error(answer, "get_source_model", {"repo": "org/m"})


def test_what_the_service_refuses_still_reads_as_its_refusal():
    text = _error(lambda r: httpx.Response(409, json={"detail": "m is already on ssd"}),
                  "request_move", WRITES["request_move"])
    assert "ModelHarbor refused (409): m is already on ssd" in text
