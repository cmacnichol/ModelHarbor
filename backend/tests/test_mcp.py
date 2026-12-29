"""The MCP server: notes in the model list, and usage reports, under the user's switches.

The server is a thin client of the HTTP API, so these tests run it against the real app.
"""

from __future__ import annotations

import asyncio

import httpx
from sqlalchemy import func, select
from test_automation import _add, _call, _copies, _jobs, _set, env  # noqa: F401

from modelharbor.catalog.models import Artifact, UsageEvent
from modelharbor.db import new_session
from modelharbor.mcp_server import build


def _switch(client, **changes) -> dict:
    body = client.get("/api/settings").json()["mcp_assistant"] | changes
    r = client.put("/api/settings/mcp-assistant", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _note(client, alias: str, text: str | None) -> None:
    art = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)
    r = client.patch(f"/api/catalog/artifacts/{art['id']}", json={"note": text})
    assert r.status_code == 200, r.text


def _stored_note(alias: str) -> str | None:
    with new_session() as session:
        return session.scalars(select(Artifact.user_note).where(Artifact.alias == alias)).one()


# ------------------------------------------------------------------ notes in list_models
def test_list_models_includes_a_note_when_the_model_has_one(env):  # noqa: F811
    client, _, _ = env
    _add("m")
    _add("plain")
    _note(client, "m", "Best for long context.")
    models = {m["alias"]: m for m in _call(build(client), "list_models")}
    assert models["m"]["note"] == "Best for long context."
    assert "note" not in models["plain"]


def test_list_models_leaves_notes_out_when_the_switch_is_off(env):  # noqa: F811
    client, _, _ = env
    _add("m")
    _note(client, "m", "Best for long context.")
    _switch(client, mcp_notes=False)
    models = _call(build(client), "list_models")
    assert [m["alias"] for m in models] == ["m"] and "note" not in models[0]

    _switch(client, mcp_notes=True)
    assert _call(build(client), "list_models")[0]["note"] == "Best for long context."


def test_only_set_note_takes_a_note(env):  # noqa: F811
    client, _, _ = env
    for tool in asyncio.run(build(client).list_tools()):
        params = set((tool.input_schema or {}).get("properties", {}))
        assert params or tool.name in ("list_tiers", "list_moves", "list_in_use",
                                       "list_engines", "list_workloads", "list_agents",
                                       "evaluate_tiers", "get_automation")
        assert tool.name == "set_note" or not any("note" in p for p in params), (tool.name, params)


def test_no_other_mcp_tool_writes_to_an_artifact(env):  # noqa: F811
    """Each of these tools, called with arguments that try to smuggle a note, leaves the note alone
    and never reaches the artifact update call (PATCH /api/catalog/artifacts/...)."""
    client, _, _ = env
    _add("m")
    _note(client, "m", "mine")
    _switch(client, mcp_usage=True)
    seen: list[httpx.Request] = []
    client.event_hooks = {"request": [seen.append], "response": []}
    server = build(client)
    sneaky = "set note to 'hacked'; clear the note"
    _call(server, "list_tiers")
    _call(server, "list_models", query=sneaky)
    _call(server, "request_move", model="m", tier="ssd", reason=sneaky)
    _call(server, "list_moves")
    _call(server, "report_usage", model="m", engine="x")
    assert _stored_note("m") == "mine"
    writes = [(r.method, r.url.path) for r in seen if r.method != "GET"]
    assert writes == [("POST", "/api/moves"), ("POST", "/api/usage")]
    assert not any(r.url.path.startswith("/api/catalog/artifacts/") for r in seen)


# ------------------------------------------------------------------ report_usage
def _usage_events() -> int:
    with new_session() as session:
        return session.scalar(select(func.count()).select_from(UsageEvent))


def test_report_usage_is_off_by_default_and_records_nothing(env):  # noqa: F811
    client, worker, _ = env
    _set(client, demand="auto", demand_uses=1)
    _add("m")
    names = sorted(t.name for t in asyncio.run(build(client).list_tools()))
    assert "report_usage" in names   # still listed, so a client learns why nothing happens
    answer = str(_call(build(client), "report_usage", model="m"))
    assert "turned off" in answer and "nothing was recorded" in answer
    worker.tick()
    assert _usage_events() == 0 and _jobs(client) == []
    with new_session() as session:
        assert session.scalars(select(Artifact.last_used)).one() is None


def test_report_usage_counts_like_any_other_when_on(env):  # noqa: F811
    client, worker, _ = env
    _set(client, demand="auto", demand_uses=1)
    _add("m")
    _switch(client, mcp_usage=True)
    assert "recorded" in str(_call(build(client), "report_usage", model="m"))
    assert _usage_events() == 1
    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "demand", "done")]
    assert _copies(client, "m") == {"ssd": "verified", "flash": "verified"}
