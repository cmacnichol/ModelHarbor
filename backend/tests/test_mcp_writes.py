"""The MCP tools that write what only the user wrote before (issues 400, 401 and 403): notes,
tags, Hold revision, Protected, the update check and the approval of an engine refresh."""

from __future__ import annotations

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_automation import _add, _call, env  # noqa: F401
from test_downloads import REV2
from test_host_agent import mlx_copy, world  # noqa: F401
from test_mcp import _switch
from test_mcp_tools import hub  # noqa: F401

from modelharbor.mcp_server import build


def _tool(client, name: str, **args):
    return _call(build(client), name, **args)


def _refused(client, name: str, match: str, **args) -> None:
    with pytest.raises(ToolError, match=match):
        asyncio.run(build(client).call_tool(name, args))


def _model(client, alias: str = "m") -> dict:
    return next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)


def test_a_note_is_written_replaced_and_cleared(env):  # noqa: F811
    client, _, _ = env
    _add("m")
    assert _tool(client, "set_note", model="m", note="good at tests")["note"] == "good at tests"
    assert _tool(client, "set_note", model="m", note="")["note"] is None
    assert _model(client)["note"] is None


def test_tags_are_set_renamed_and_deleted(env):  # noqa: F811
    client, _, _ = env
    _add("m")
    assert _tool(client, "set_tags", model="m", tags=["code", "fast"])["tags"] == ["code", "fast"]
    assert _tool(client, "rename_tag", tag="fast", to="quick") == {"tag": "quick", "models": 1}
    assert _tool(client, "delete_tag", tag="code") == {"models": 1}
    assert _model(client)["tags"] == ["quick"]
    _refused(client, "delete_tag", "404", tag="code")


@pytest.mark.parametrize("tool, field, switch, new", [
    ("set_note", "note", "mcp_notes", ""),
    ("set_tags", "tags", "mcp_tags", ["other"]),
])
def test_what_the_client_may_not_read_is_not_replaced(env, tool, field, switch, new):  # noqa: F811
    client, _, _ = env
    _add("m")
    old = "mine" if field == "note" else ["mine"]
    assert client.patch(f"/api/catalog/artifacts/{_model(client)['id']}",
                        json={field: old}).status_code == 200
    _switch(client, **{switch: False})
    _refused(client, tool, "does not let MCP clients read", model="m", **{field: new})
    assert _model(client)[field] == old


def test_hold_and_protected_are_set_and_no_tool_clears_them(env):  # noqa: F811
    client, _, _ = env
    _add("m")
    assert _tool(client, "hold_revision", model="m")["held"] is True
    assert _tool(client, "protect_model", model="m")["protected"] is True
    assert (_model(client)["held"], _model(client)["protected"]) == (True, True)
    for tool in asyncio.run(build(client).list_tools()):
        if tool.name in ("hold_revision", "protect_model"):
            assert list(tool.input_schema["properties"]) == ["model"]


def test_the_update_check_reports_what_it_found(env, hub):  # noqa: F811
    client, _, _ = env
    _add("m")
    hub.rev = REV2
    for args in ({"model": "m"}, {}):
        out = _tool(client, "check_updates", **args)
        assert [c["alias"] for c in out["checked"]] == ["m"]
        assert out["checked"][0]["update"]["state"] and out["rate_limited"] is False


def test_a_refresh_needs_the_confirmation_and_one_that_is_waiting(mlx_copy):  # noqa: F811
    client, _, _ = mlx_copy
    host = client.get("/api/engines").json()["hosts"][0]
    args = {"host": host["host"], "engine": host["engines"][0]["name"]}
    _refused(client, "refresh_engine", "unloads every loaded model", **args)
    assert host["engines"][0]["pending_refresh"]["approved"] is False
    assert "approved the refresh" in _tool(client, "refresh_engine", confirm_unload=True, **args)
    now = client.get("/api/engines").json()["hosts"][0]["engines"][0]["pending_refresh"]
    assert now["approved"] is True
    _refused(client, "refresh_engine", "no engine nope", host=host["host"], engine="nope",
             confirm_unload=True)
