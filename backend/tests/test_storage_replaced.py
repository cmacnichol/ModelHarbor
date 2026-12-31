"""A tier whose storage was replaced or emptied (issue 459; docs/tiering.md, "Storage that was
replaced")."""

from __future__ import annotations

import datetime as dt
import shutil

import pytest
from sqlalchemy import select
from test_access import _snapshot
from test_automation import _add, _copies, _set
from test_automation import env as env  # noqa: PLC0414  (a fixture)

from modelharbor.agent import executor
from modelharbor.agent.cli import cmd_init_tier
from modelharbor.catalog.models import (
    Artifact,
    Copy,
    CopyState,
    FoundModel,
    FoundState,
    JobState,
    Scan,
    ScanState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.engines import matching_copies


def _tier(name: str) -> int:
    with new_session() as session:
        return session.scalars(select(Tier.id).where(Tier.name == name)).one()


def _assign(alias: str, tier: str) -> None:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.alias == alias)).one()
        art.assign(session.get(Tier, _tier(tier)), by_user=True)
        session.commit()


def _job(alias: str, tier: str, op: str, state: JobState, source: str | None = None,
         **values) -> int:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.alias == alias)).one()
        job = TransferJob(op=op, artifact=art, tier_id=_tier(tier), state=state, rule="pinned",
                          source_tier_id=_tier(source) if source else None, reason="test",
                          **values)
        session.add(job)
        session.commit()
        return job.id


def _set_copy(alias: str, tier: str, **values) -> None:
    with new_session() as session:
        row = session.scalars(select(Copy).join(Artifact).where(
            Artifact.alias == alias, Copy.tier_id == _tier(tier))).one()
        for name, value in values.items():
            setattr(row, name, value)
        session.commit()


def _preview(client, tier: str) -> dict:
    before = _snapshot()
    r = client.get(f"/api/tiers/{_tier(tier)}/storage-replaced")
    assert r.status_code == 200, r.text
    assert _snapshot() == before
    return r.json()


def _confirm(client, tier: str, token: str | None = None):
    token = _preview(client, tier)["token"] if token is None else token
    return client.post(f"/api/tiers/{_tier(tier)}/storage-replaced",
                       json={"confirm": tier, "token": token})


def _replace(tmp_path, tier: str) -> None:
    """The drive is replaced: its folder is empty."""
    shutil.rmtree(tmp_path / tier)
    (tmp_path / tier).mkdir()


def _files(tmp_path) -> set[str]:
    return {p.relative_to(tmp_path).as_posix() for n in ("ssd", "flash", "archive")
            for p in (tmp_path / n).rglob("*") if p.is_file()}


def _states() -> list[tuple[str, str, str, str]]:
    with new_session() as session:
        return [(j.op, j.artifact.label, j.tier.name, j.state.value)
                for j in session.scalars(select(TransferJob).order_by(TransferJob.id))]


def test_the_models_are_put_back_as_the_preview_said(env):
    client, worker, tmp_path = env
    _add("pinned", on=("ssd", "flash"))
    _add("auto", on=("ssd", "archive"), size=1000)
    _add("only", on=("ssd",), size=500)
    _add("elsewhere", on=("flash",), size=300)
    _assign("pinned", "ssd")
    with new_session() as session:   # the marker was written on the old drive
        session.get(Tier, _tier("ssd")).marker_written = utcnow()
        session.commit()
    _replace(tmp_path, "ssd")
    files = _files(tmp_path)

    p = _preview(client, "ssd")
    assert p["allowed"] and p["bytes_back"] == 2048
    assert [(c["artifact"], c["others"], c["back"], c["source"]) for c in p["copies"]] == [
        ("only", [], None, None), ("auto", ["archive"], None, None),
        ("pinned", ["flash"], "now", "flash")]
    done = _confirm(client, "ssd", p["token"])
    assert done.status_code == 200, done.text
    assert done.json() == p
    assert _copies(client, "pinned") == {"ssd": "missing", "flash": "verified"}
    assert _copies(client, "auto") == {"ssd": "missing", "archive": "verified"}
    assert _copies(client, "only") == {"ssd": "missing"}
    assert _states() == [("copy", "pinned", "ssd", "queued")]
    assert _files(tmp_path) == files
    ssd = client.get("/api/tiers").json()[0]
    assert ssd["marker_written"] and ssd["copies"] == 0 and ssd["used_bytes"] == 0
    arts = {a["alias"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert arts["pinned"]["assigned_tier"] == "ssd"

    # No agent writes there until the marker is, which the empty folder now takes.
    worker.tick()
    assert _copies(client, "pinned").get("ssd") != "verified"
    marker = client.post(f"/api/tiers/{_tier('ssd')}/marker")
    assert marker.status_code == 200, marker.text
    with new_session() as session:
        for job in session.scalars(select(TransferJob)):
            job.not_before = None   # not the wait after a release
        session.commit()
    worker.tick()
    assert _copies(client, "pinned")["ssd"] == "verified"
    assert _copies(client, "auto")["ssd"] == "missing"


def test_a_second_run_changes_nothing(env):
    client, _, _ = env
    _add("m", on=("ssd", "flash"))
    assert _confirm(client, "ssd").status_code == 200
    before = _snapshot()
    p = _preview(client, "ssd")
    assert (p["copies"], p["jobs_ended"], p["bytes_back"]) == ([], [], 0)
    assert _confirm(client, "ssd", p["token"]).status_code == 200
    assert _snapshot() == before


def test_a_marker_that_was_never_recorded_is_required_afterwards(env):
    """Else the local agent would write it by itself, where a share may not be mounted."""
    client, worker, tmp_path = env
    _add("m", on=("ssd", "flash"))
    _assign("m", "ssd")
    _replace(tmp_path, "ssd")
    assert _confirm(client, "ssd").status_code == 200
    assert client.get("/api/tiers").json()[0]["marker_written"]
    worker.tick()
    assert not any((tmp_path / "ssd").rglob("*.safetensors"))
    assert not any((tmp_path / "ssd").rglob(executor.MARKER_FILE))


def test_write_marker_is_offered_again_once_the_local_agent_misses_it(env):
    client, _, _ = env
    _add("m", on=("ssd",))

    def lost() -> bool:
        return client.get("/api/tiers").json()[0]["marker_lost"]

    with new_session() as session:
        tier = session.get(Tier, _tier("ssd"))
        tier.marker_written = utcnow()
        tier.local_access = {"reached": False, "read": True, "why": "no marker"}
        session.commit()
    assert not lost()   # copies are listed: it may not be mounted
    assert _confirm(client, "ssd").status_code == 200
    assert lost()
    assert client.post(f"/api/tiers/{_tier('ssd')}/marker").status_code == 200
    assert not lost()


def test_init_tier_writes_a_new_marker_only_with_replace(tmp_path, env, capsys):
    client, _, _ = env
    _add("m", on=("ssd", "flash"))
    token = client.post("/api/agents", json={"name": "ai-01"}).json()["token"]
    from modelharbor.agent.client import ServiceClient
    from modelharbor.agent.config import load_config

    (tmp_path / "new").mkdir()
    path = tmp_path / "agent.yml"
    path.write_text("service: http://testserver\nallow_http: true\ntiers:\n"
                    f"  ssd: {{root: '{(tmp_path / 'new').as_posix()}'}}\n", encoding="utf-8")
    cfg = load_config(path)
    sc = ServiceClient("http://testserver", token, http=client)

    def init(**kw) -> int:
        return cmd_init_tier(cfg, None, "ssd", True, client=sc, **kw)

    assert init(replace=True) == 1   # verified copies are listed and none is there
    assert _confirm(client, "ssd").status_code == 200
    assert init() == 1
    assert "--replace" in capsys.readouterr().out
    assert init(replace=True) == 0
    assert any((tmp_path / "new").rglob(executor.MARKER_FILE))


@pytest.mark.parametrize("state", [JobState.running, JobState.cancelling])
@pytest.mark.parametrize("tier, source", [("flash", "archive"), ("archive", "flash")])
def test_a_running_job_on_the_tier_refuses_it(env, state, tier, source):
    client, _, _ = env
    _add("m", on=("flash",))
    _job("m", tier, "copy", state, source)
    before = _snapshot()
    p = _preview(client, "flash")
    assert not p["allowed"] and state.value in p["refusals"][0]
    r = _confirm(client, "flash", p["token"])
    assert r.status_code == 409 and state.value in r.json()["detail"]
    assert _snapshot() == before


def test_only_a_running_scan_refuses_it(env):
    client, _, _ = env
    _add("m", on=("ssd",))
    with new_session() as session:
        scan = Scan(tier_id=_tier("ssd"), state=ScanState.running.value)
        session.add(scan)
        session.commit()
        assert "scan" in _confirm(client, "ssd").json()["detail"]
        scan.state = ScanState.waiting.value
        session.commit()
        assert _confirm(client, "ssd").status_code == 200
        session.refresh(scan)
        assert scan.state == ScanState.waiting.value


def test_a_confirmation_of_something_else_is_refused(env):
    client, _, _ = env
    _add("m", on=("ssd",))
    old = _preview(client, "ssd")["token"]
    _add("n", on=("ssd",))
    before = _snapshot()
    r = _confirm(client, "ssd", old)
    assert r.status_code == 409 and "changed" in r.json()["detail"]
    r = client.post(f"/api/tiers/{_tier('ssd')}/storage-replaced",
                    json={"confirm": "flash", "token": old})
    assert r.status_code == 422
    assert _snapshot() == before


def test_every_kind_of_copy_is_marked_and_its_file_lists_are_cleared(env):
    client, _, _ = env
    new = _add("m", on=("ssd", "flash"))
    _add("old", on=("ssd",))
    _add("half", on=("ssd", "flash"))
    listed = [{"path": "model.safetensors", "size": 2048}]
    _set_copy("half", "ssd", state=CopyState.partial)
    _set_copy("m", "ssd", missing_files=listed, extra_files=listed, views={"made": True},
              discovery_id="x", path="/elsewhere/m", path_mismatch=True)
    with new_session() as session:
        old = session.scalars(select(Artifact).where(Artifact.alias == "old")).one()
        old.alias, old.repo, old.revision, old.superseded_by_id = "m", "org/m", "b" * 40, new
        session.commit()
    p = _preview(client, "ssd")
    assert {c["artifact"]: c["state"] for c in p["copies"]} == {
        "m": "verified", "m@bbbbbbbb": "verified", "half": "partial"}
    assert _confirm(client, "ssd", p["token"]).status_code == 200
    with new_session() as session:
        rows = session.scalars(select(Copy).where(Copy.tier_id == _tier("ssd"))).all()
        assert len(rows) == 3
        for c in rows:
            assert c.state == CopyState.missing and not c.path_mismatch
            assert (c.missing_files, c.extra_files, c.views, c.discovery_id) == (None,) * 4
            assert c.path == c.artifact.library_folder


def test_a_job_that_failed_there_does_not_keep_a_pinned_model_away(env):
    client, _, _ = env
    _add("m", on=("ssd", "flash"))
    _assign("m", "ssd")
    _set_copy("m", "ssd", state=CopyState.partial)
    _job("m", "ssd", "copy", JobState.failed, "flash", detail="input/output error")
    p = _preview(client, "ssd")
    assert p["jobs_ended"] == ["failed copy of m"]
    assert p["copies"][0]["back"] == "now" and p["bytes_back"] == 2048
    assert _confirm(client, "ssd", p["token"]).status_code == 200
    assert _states() == [("copy", "m", "ssd", "cancelled"), ("copy", "m", "ssd", "queued")]


def test_a_late_result_about_the_old_storage_is_not_taken(env):
    client, _, _ = env
    _add("m", on=("ssd", "flash"))
    job = _job("m", "ssd", "copy", JobState.failed, "flash", claim_id="abcd1234",
               detail=dispatch.LEASE_EXPIRED)
    assert _confirm(client, "ssd").status_code == 200
    with new_session() as session, pytest.raises(dispatch.Stale):
        dispatch.apply(session, session.get(TransferJob, job), "abcd1234",
                       executor.JobResult("done"), client.app.state.settings)


def test_a_queued_download_stays_on_its_way(env):
    client, _, _ = env
    _add("m", on=("ssd", "flash"))
    _set_copy("m", "ssd", state=CopyState.transferring)
    _job("m", "ssd", "download", JobState.queued)
    p = _preview(client, "ssd")
    assert p["copies"] == [] and p["jobs_ended"] == []
    assert _confirm(client, "ssd").status_code == 200
    assert _copies(client, "m")["ssd"] == "transferring"


def test_a_queued_import_ends_and_its_found_model_waits_again(env):
    client, _, _ = env
    art = _add("m", on=("ssd",))
    _set_copy("m", "ssd", state=CopyState.transferring)
    job = _job("m", "ssd", "import", JobState.queued)
    with new_session() as session:
        found = FoundModel(tier_id=_tier("ssd"), path="x", key="x", artifact_id=art,
                           state=FoundState.importing.value, layout="flat", format="mlx",
                           files=[], extras=[])
        session.add(found)
        session.commit()
        assert _confirm(client, "ssd").status_code == 200
        session.expire_all()
        assert found.state == FoundState.new.value
        assert session.get(TransferJob, job).state == JobState.cancelled
    assert _copies(client, "m") == {}


@pytest.mark.parametrize("state", [JobState.queued, JobState.failed])
def test_a_removal_pending_on_the_tier_finishes(env, state):
    client, _, _ = env
    art = _add("m", on=("flash",))
    with new_session() as session:
        session.get(Artifact, art).removed_at = utcnow()
        session.commit()
    _job("m", "flash", "remove", state)
    p = _preview(client, "flash")
    assert p["copies"][0]["removed"]
    assert _confirm(client, "flash", p["token"]).status_code == 200
    m = client.get("/api/catalog/artifacts").json()[0]
    assert m["removed"] == "removed" and m["copies"] == []
    assert _states() == [("remove", "m", "flash", "cancelled")]


def test_removing_a_model_later_does_not_wait_for_its_missing_copy(env):
    client, _, _ = env
    art = _add("m", on=("ssd", "flash"))
    assert _confirm(client, "ssd").status_code == 200
    url = f"/api/catalog/artifacts/{art}"
    going = client.get(f"{url}/removal").json()["going"]
    assert [c["tier"] for c in going[0]["copies"]] == ["flash"]
    assert client.post(f"{url}/remove", json={"confirm": "m"}).status_code == 200
    assert _copies(client, "m") == {"flash": "verified"}
    assert _states() == [("remove", "m", "flash", "queued")]


def test_a_removal_elsewhere_that_relied_on_the_lost_copy_is_withdrawn(env):
    client, _, _ = env
    _add("m", on=("ssd", "flash"))
    _set(client, idle="auto")
    _job("m", "ssd", "remove", JobState.queued)
    assert _confirm(client, "flash").status_code == 200
    assert ("remove", "m", "ssd", "cancelled") in _states()
    assert _copies(client, "m") == {"ssd": "verified", "flash": "missing"}


def test_the_archive_is_filled_again_by_the_mode_of_its_rule(env):
    client, _, _ = env
    _add("m", on=("flash", "archive"))
    for mode, back, size in (("propose", "approval", 0), ("auto", "now", 2048)):
        _set(client, archive=mode)
        p = _preview(client, "archive")
        assert (p["copies"][0]["back"], p["bytes_back"]) == (back, size)
    assert _confirm(client, "archive", p["token"]).status_code == 200
    assert _states() == [("copy", "m", "archive", "queued")]


def test_an_update_is_copied_where_the_older_revision_is_lost(env):
    """The older revision's lost files neither hold the copy nor are kept by it."""
    client, _, _ = env
    new, old = _add("m", on=("flash",)), _add("old", on=("ssd",))
    with new_session() as session:
        a = session.get(Artifact, old)
        a.alias, a.repo, a.revision, a.superseded_by_id = "m", "org/m", "b" * 40, new
        session.commit()
    shown = _preview(client, "ssd")
    assert _confirm(client, "ssd", shown["token"]).status_code == 200
    with new_session() as session:
        art = session.get(Artifact, new)
        job = TransferJob(op="copy", artifact=art, tier_id=_tier("ssd"), rule="pinned",
                          source_tier_id=_tier("flash"), reason="test")
        session.add(job)
        session.flush()
        assert dispatch.changed_copies(session, job) == []
        assert dispatch.stale_after(session, art, job.tier, art.library_folder) == []
        assert jobq.wait(session, job) is None


def test_a_missing_copy_does_not_make_a_loaded_model_ambiguous(env):
    client, _, _ = env
    a, b = _add("a", on=("ssd",)), _add("b", on=("ssd",))
    with new_session() as session:   # two variants of one repository share a folder
        session.get(Artifact, b).folder = folder = session.get(Artifact, a).library_folder
        for c in session.scalars(select(Copy)):
            c.path = folder
        session.commit()
        assert len(matching_copies(session, "ssd", folder)) == 2
        session.scalars(select(Copy).where(Copy.artifact_id == b)).one().state = CopyState.missing
        session.commit()
        assert [x.id for x in matching_copies(session, "ssd", folder)] == [a]


def test_an_engine_that_names_the_file_of_a_missing_copy_has_that_model(env):
    """It still has it loaded after the storage was replaced; the other variant is back."""
    a, b = _add("a", on=("ssd",)), _add("b", on=("ssd",))
    with new_session() as session:
        session.get(Artifact, b).folder = folder = session.get(Artifact, a).library_folder
        for art, name in ((a, "a.gguf"), (b, "b.gguf")):
            session.get(Artifact, art).files[0].path = name
        for c in session.scalars(select(Copy)):
            c.path = folder
            c.state = CopyState.missing if c.artifact_id == a else CopyState.verified
        session.commit()
        for name, art in (("a.gguf", a), ("b.gguf", b)):
            assert [x.id for x in matching_copies(session, "ssd", folder, name)] == [art]


def test_a_tier_with_only_missing_copies_can_be_removed(env):
    client, _, _ = env
    _add("m", on=("ssd", "flash"))
    assert _confirm(client, "flash").status_code == 200
    assert client.delete(f"/api/tiers/{_tier('flash')}").status_code == 204
    assert _copies(client, "m") == {"ssd": "verified"}


def test_the_preview_says_why_a_wanted_copy_waits(env):
    client, _, _ = env
    _add("m", on=("ssd",))
    _assign("m", "ssd")
    c = _preview(client, "ssd")["copies"][0]
    assert c["back"] == "waits" and "no verified source" in c["note"]


def test_ready_and_prepare_do_not_answer_from_a_missing_copy(tmp_path):
    from test_ready import _add as add
    from test_ready import _auth
    from test_ready import env as ready_env

    client, _, token, _ = next(gen := ready_env.__wrapped__(tmp_path))
    add("m", on=("ssd", "flash"))
    ask = {"alias": "m", "draft": None, "request_id": "1"}

    def answers() -> tuple[bool, str]:
        return (client.post("/api/agent/ready", json={"artifact": "m"},
                            headers=_auth(token)).json()["ready"],
                client.post("/api/agent/serving/prepare", json=ask,
                            headers=_auth(token)).json()["state"])

    assert answers()[0] is True
    assert _confirm(client, "ssd").status_code == 200
    ready, state = answers()
    assert ready is False and state == "preparing"
    gen.close()


def test_last_use_and_the_old_dates_stay(env):
    client, _, _ = env
    when = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    _add("m", on=("ssd",), hot_since=when)
    assert _confirm(client, "ssd").status_code == 200
    with new_session() as session:
        assert session.scalars(select(Copy)).one().verified_at == when
