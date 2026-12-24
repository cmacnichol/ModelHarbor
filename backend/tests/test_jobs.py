"""Tier assignment -> transfer jobs -> local agent, on real temp folders."""

from __future__ import annotations

import datetime as dt
import hashlib
import os

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from front_door import FrontDoor
from sqlalchemy import select

from modelharbor.agent.local import Worker, copy_dir
from modelharbor.agent.transfer import (
    FileSpec,
    TransferError,
    copy_verified,
    remove_files,
    safe_relative,
)
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Tier,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers.jobs import reconcile
from modelharbor.tiers.policy import ArtifactView, TierSpec, Trigger, evaluate

GB = 1_000_000_000


@pytest.fixture
def local(tmp_path):
    """A standalone install: three tiers in temp folders on this machine, local agent on."""
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=1)
               for i, (n, r) in enumerate(
                   (("ssd", "serving"), ("flash", "ready"), ("archive", "archive")), start=1)],
    )
    s.llm.enabled = False
    for t in s.tiers:   # the local agent does every tier's file work
        t.local_agent = True
    client = TestClient(create_app(s))  # no lifespan: the worker is ticked by hand
    # The archive rule would propose an archive copy of every artifact: off here.
    body = client.get("/api/automation").json()["settings"] | {"archive": "off"}
    assert client.put("/api/automation", json=body).status_code == 200
    return client, Worker(s), tmp_path


def _add(alias: str, on: str = "flash", files: dict[str, bytes] | None = None) -> int:
    """An artifact with real files and a verified copy on one tier."""
    files = files or {"model.safetensors": b"w" * 2048, "sub/config.json": b"{}"}
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == on)).one()
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision="a" * 40,
                       total_bytes=sum(len(b) for b in files.values()))
        for path, data in files.items():
            art.files.append(ArtifactFile(path=path, size=len(data),
                                          sha256=hashlib.sha256(data).hexdigest()))
            target = copy_dir(tier, art) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        session.add(Copy(artifact=art, tier=tier, path=str(copy_dir(tier, art)),
                         state=CopyState.verified))
        session.commit()
        return art.id


def _tier_id(client, name: str) -> int:
    return next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == name)


def _copies(client, alias: str) -> dict[str, str]:
    art = next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)
    return {c["tier"]: c["state"] for c in art["copies"]}


def _jobs(client) -> list[tuple[str, str, str, str]]:
    return [(j["op"], j["artifact"], j["tier"], j["state"])
            for j in reversed(client.get("/api/jobs").json()["jobs"])]


# ------------------------------------------------------------------ end to end
def _archive_proposal(client, worker):
    _add("m", on="ssd")
    settings = client.get("/api/automation").json()["settings"]
    settings.update(archive="propose", idle="off")
    assert client.put("/api/automation", json=settings).status_code == 200
    worker.tick()
    job, = client.get("/api/jobs").json()["jobs"]
    assert (job["source_tier"], job["tier"], job["state"]) == ("ssd", "archive", "proposed")
    return job["id"]


def _move_to_flash(client, worker):
    moved = client.post("/api/moves", json={"artifact": "m", "tier": "flash", "source": "ui"})
    assert moved.json()["state"] == "approved"
    worker.tick()
    assert _copies(client, "m") == {"flash": "verified"}


@pytest.mark.parametrize("automatic", [False, True])
def test_archive_proposal_follows_the_verified_copy_after_a_move(local, automatic):
    client, worker, root = local
    job_id = _archive_proposal(client, worker)
    _move_to_flash(client, worker)
    if automatic:
        settings = client.get("/api/automation").json()["settings"] | {"archive": "auto"}
        assert client.put("/api/automation", json=settings).status_code == 200
    else:
        approved = client.post(f"/api/jobs/{job_id}/approve").json()
        assert approved["source_tier"] == "flash"
    worker.tick()
    job = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job_id)
    assert (job["source_tier"], job["state"], job["attempts"]) == ("flash", "done", 1)
    assert (root / "archive/hf/org/m/model.safetensors").read_bytes() == b"w" * 2048


def test_retry_reselects_the_source_of_a_failed_copy(local):
    client, worker, root = local
    job_id = _archive_proposal(client, worker)
    source = root / "ssd/hf/org/m/model.safetensors"
    source.write_bytes(b"!" * 2048)
    client.post(f"/api/jobs/{job_id}/approve").raise_for_status()
    worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "failed")]

    failed = client.get("/api/jobs").json()["jobs"][0]
    started = dt.datetime.fromisoformat(failed["started"])
    failed_at = dt.datetime.fromisoformat(failed["finished"])
    assert started.tzinfo and started <= failed_at
    source.write_bytes(b"w" * 2048)
    _move_to_flash(client, worker)
    retry = client.post(f"/api/jobs/{job_id}/retry").json()
    assert (retry["source_tier"], retry["state"]) == ("flash", "queued")
    assert retry["started"] == failed["started"] and retry["finished"] is None
    worker.tick()
    done = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job_id)
    assert done["started"] == failed["started"] and done["state"] == "done"
    assert done["agent"] == "local"
    assert dt.datetime.fromisoformat(done["finished"]) >= failed_at
    assert _copies(client, "m") == {"flash": "verified", "archive": "verified"}


def _report_only_copy(state):
    # Simulate inventory loss and recovery outside the worker.
    with new_session() as session:
        session.scalars(select(Copy)).one().state = state
        session.commit()


def test_approved_copy_waits_for_verification_and_resumes_without_another_approval(local):
    client, worker, root = local
    job_id = _archive_proposal(client, worker)
    client.post(f"/api/jobs/{job_id}/approve").raise_for_status()
    _report_only_copy(CopyState.missing)
    worker.tick()
    job, = client.get("/api/jobs").json()["jobs"]
    assert (job["id"], job["state"], job["attempts"]) == (job_id, "queued", 0)
    assert "no verified source" in job["detail"]
    assert job["source_tier"] is None
    assert not (root / "archive/hf").exists()

    # Verification may take multiple passes. The in-progress copy is not a source.
    _report_only_copy(CopyState.transferring)
    with new_session() as session:
        reconcile(session)
        assert worker.agent.next_job(session) is None
    assert _jobs(client) == [("copy", "m", "archive", "queued")]
    _report_only_copy(CopyState.verified)
    worker.tick()
    job, = client.get("/api/jobs").json()["jobs"]
    assert (job["id"], job["state"], job["attempts"]) == (job_id, "done", 1)
    assert _copies(client, "m") == {"ssd": "verified", "archive": "verified"}


def test_copy_approval_while_missing_a_source_does_not_outlive_its_rule(local):
    client, worker, _ = local
    job_id = _archive_proposal(client, worker)
    _report_only_copy(CopyState.missing)
    approved = client.post(f"/api/jobs/{job_id}/approve").json()
    assert (approved["state"], approved["source_tier"]) == ("queued", None)
    with new_session() as session:
        assert worker.agent.next_job(session) is None
    settings = client.get("/api/automation").json()["settings"] | {"archive": "off"}
    client.put("/api/automation", json=settings).raise_for_status()
    worker.tick()
    _report_only_copy(CopyState.verified)
    worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "cancelled")]


def test_waiting_copy_cannot_use_a_new_revision_with_the_same_alias(local):
    from modelharbor.catalog.importer import supersede

    client, worker, root = local
    job_id = _archive_proposal(client, worker)
    client.post(f"/api/jobs/{job_id}/approve").raise_for_status()
    _report_only_copy(CopyState.missing)
    worker.tick()
    with new_session() as session:
        old = session.scalars(select(Artifact)).one()
        new = supersede(session, old)
        new.revision, new.total_bytes = "b" * 40, 3
        new.files.append(ArtifactFile(path="model.safetensors", size=3,
                                      sha256=hashlib.sha256(b"new").hexdigest()))
        flash = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        folder = copy_dir(flash, new)
        folder.mkdir(parents=True)
        (folder / "model.safetensors").write_bytes(b"new")
        session.add(Copy(artifact=new, tier=flash, path=str(folder), state=CopyState.verified))
        session.commit()
    worker.tick()
    proposed, old_job = client.get("/api/jobs").json()["jobs"]
    assert (old_job["id"], old_job["state"]) == (job_id, "cancelled")
    assert proposed["state"] == "proposed"
    assert proposed["artifact_id"] != old_job["artifact_id"]
    assert not (root / "archive/hf").exists()


def test_agent_claim_rechecks_the_source_after_approval_before_the_next_pass(local):
    client, worker, root = local
    job_id = _archive_proposal(client, worker)
    client.post(f"/api/jobs/{job_id}/approve").raise_for_status()

    # Inventory changes after the last policy pass, before the agent polls.
    with new_session() as session:
        row = session.scalars(select(Copy)).one()
        dest = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        folder = copy_dir(dest, row.artifact)
        folder.parent.mkdir(parents=True, exist_ok=True)
        (root / "ssd/hf/org/m").rename(folder)
        row.tier, row.path = dest, str(folder)
        session.commit()

    with new_session() as session:
        claimed = worker.agent.next_job(session)
        assert claimed is not None
        job, spec = claimed
        assert spec.source.tier == "flash"
        worker.agent.run_claimed(session, job, spec)
    assert _copies(client, "m") == {"flash": "verified", "archive": "verified"}


def test_assign_hotter_copies_and_keeps_the_colder_copy(local):
    client, worker, root = local
    art = _add("m")
    r = client.patch(f"/api/catalog/artifacts/{art}",
                     json={"assigned_tier_id": _tier_id(client, "ssd")})
    assert r.status_code == 200 and r.json()["storage_policy"] == "pinned"
    assert _jobs(client) == [("copy", "m", "ssd", "queued")]  # queued, not run by the request
    assert not (root / "ssd").exists()

    worker.tick()
    assert _jobs(client) == [("copy", "m", "ssd", "done")]
    assert _copies(client, "m") == {"flash": "verified", "ssd": "verified"}
    assert (root / "ssd/hf/org/m/sub/config.json").read_bytes() == b"{}"
    assert (root / "flash/hf/org/m/model.safetensors").exists()
    assert not (root / "ssd/.modelharbor-staging").exists()
    assert sorted(p.name for p in (root / "ssd").iterdir()) == [".modelharbor-tier", "hf"]


def test_assign_colder_copies_verifies_then_removes_the_hotter_copy(local):
    client, worker, root = local
    art = _add("m")
    client.patch(f"/api/catalog/artifacts/{art}",
                 json={"assigned_tier_id": _tier_id(client, "archive")})
    worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "done"), ("remove", "m", "flash", "done")]
    assert _copies(client, "m") == {"archive": "verified"}
    assert (root / "archive/hf/org/m/model.safetensors").exists()
    assert not (root / "flash/hf").exists()  # emptied folders are pruned
    assert (root / "flash").exists()         # the tier root stays


def test_assign_to_a_ready_tier_from_serving_and_archive_copies(local):
    # Issue 13: the serving copy stays until the copy on the assigned tier is verified.
    client, worker, root = local
    art = _add("m", on="archive")
    with new_session() as session:
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        a = session.get(Artifact, art)
        for f, data in (("model.safetensors", b"w" * 2048), ("sub/config.json", b"{}")):
            target = copy_dir(ssd, a) / f
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        session.add(Copy(artifact=a, tier=ssd, path=str(copy_dir(ssd, a)),
                         state=CopyState.verified))
        session.commit()

    client.patch(f"/api/catalog/artifacts/{art}",
                 json={"assigned_tier_id": _tier_id(client, "flash")})
    assert _jobs(client) == [("copy", "m", "flash", "queued")]
    worker.tick()
    assert _jobs(client) == [("copy", "m", "flash", "done"), ("remove", "m", "ssd", "done")]
    assert _copies(client, "m") == {"flash": "verified", "archive": "verified"}
    assert (root / "flash/hf/org/m/model.safetensors").exists()
    assert not (root / "ssd/hf").exists()


def test_in_use_copy_waits_and_moves_once_free(local, monkeypatch):
    client, worker, _ = local
    art = _add("m")
    with new_session() as session:
        ssd = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        a = session.get(Artifact, art)
        (copy_dir(ssd, a)).mkdir(parents=True)   # the copy's folder is there
        (copy_dir(ssd, a) / "model.safetensors").write_bytes(b"w" * 2048)
        session.add(Copy(artifact=a, tier=ssd, path=str(copy_dir(ssd, a)),
                         state=CopyState.verified))
        session.commit()
    door = FrontDoor(monkeypatch, worker)
    door.report(("w", "m", None))

    client.patch(f"/api/catalog/artifacts/{art}",
                 json={"assigned_tier_id": _tier_id(client, "flash")})
    worker.tick()
    out = client.get("/api/jobs").json()
    assert out["jobs"] == []
    assert out["waiting"] == [{"op": "remove", "artifact": "m", "tier": "ssd",
                               "reason": "in use"}]
    assert _copies(client, "m")["ssd"] == "verified"

    door.report()
    worker.tick()
    assert _jobs(client) == [("remove", "m", "ssd", "done")]
    assert _copies(client, "m") == {"flash": "verified"}


def test_back_to_automatic_cancels_a_queued_job(local):
    client, worker, _ = local
    art = _add("m")
    client.patch(f"/api/catalog/artifacts/{art}",
                 json={"assigned_tier_id": _tier_id(client, "ssd")})
    queued, = client.get("/api/jobs").json()["jobs"]
    assert queued["started"] is None and queued["finished"] is None
    r = client.patch(f"/api/catalog/artifacts/{art}", json={"assigned_tier_id": None})
    assert r.json()["assigned_tier"] is None and r.json()["storage_policy"] == "cached"
    assert _jobs(client) == [("copy", "m", "ssd", "cancelled")]
    cancelled, = client.get("/api/jobs").json()["jobs"]
    assert cancelled["started"] is None and cancelled["finished"]
    worker.tick()
    assert _copies(client, "m") == {"flash": "verified"}


def test_corrupt_source_fails_leaves_nothing_and_is_not_retried_in_a_loop(local):
    client, worker, root = local
    art = _add("m")
    (root / "flash/hf/org/m/model.safetensors").write_bytes(b"x" * 2048)  # same size, bad hash
    client.patch(f"/api/catalog/artifacts/{art}",
                 json={"assigned_tier_id": _tier_id(client, "ssd")})
    worker.tick()
    worker.tick()
    jobs = client.get("/api/jobs").json()["jobs"]
    assert [(j["state"], j["attempts"]) for j in jobs] == [("failed", 1)]
    assert "sha256 mismatch" in jobs[0]["detail"]
    assert _copies(client, "m") == {"flash": "verified"}
    assert not (root / "ssd/hf/org/m/model.safetensors").exists()

    # Fixed source + retry by the user.
    (root / "flash/hf/org/m/model.safetensors").write_bytes(b"w" * 2048)
    assert client.post(f"/api/jobs/{jobs[0]['id']}/retry").status_code == 200
    worker.tick()
    assert _copies(client, "m")["ssd"] == "verified"
    assert client.post(f"/api/jobs/{jobs[0]['id']}/cancel").status_code == 409


def test_other_hosts_jobs_are_left_for_their_agents(local):
    client, worker, root = local
    client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}",
                 json={"host": "ai-01", "local_agent": False})
    art = _add("m")
    client.patch(f"/api/catalog/artifacts/{art}",
                 json={"assigned_tier_id": _tier_id(client, "ssd")})
    worker.tick()
    job = client.get("/api/jobs").json()["jobs"][0]
    assert (job["state"], job["has_agent"]) == ("queued", False)
    assert not (root / "ssd").exists()


def test_assignment_never_evicts_other_models(local):
    client, worker, _ = local
    big = {"model.safetensors": b"w" * 2048}
    first, second = _add("first", files=big), _add("second", files=big)
    with new_session() as session:  # each model is 0.6 GB on paper; the ssd budget is 1 GB
        for a in session.scalars(select(Artifact)):
            a.total_bytes = int(0.6 * GB)
        session.commit()
    ssd = _tier_id(client, "ssd")
    client.patch(f"/api/catalog/artifacts/{first}", json={"assigned_tier_id": ssd})
    worker.tick()
    client.patch(f"/api/catalog/artifacts/{second}", json={"assigned_tier_id": ssd})
    worker.tick()
    assert _copies(client, "first")["ssd"] == "verified"
    assert "ssd" not in _copies(client, "second")
    waiting = client.get("/api/jobs").json()["waiting"]
    assert waiting[0]["artifact"] == "second" and "not enough room" in waiting[0]["reason"]


def test_assignment_api_errors(local):
    client, _, _ = local
    art = _add("m")
    assert client.patch("/api/catalog/artifacts/999", json={"protected": True}).status_code == 404
    r = client.patch(f"/api/catalog/artifacts/{art}", json={"assigned_tier_id": 999})
    assert r.status_code == 404
    r = client.patch(f"/api/catalog/artifacts/{art}", json={"protected": True})
    assert r.json()["protected"] is True and r.json()["assigned_tier"] is None


def test_import_places_new_artifacts_but_never_moves_assigned_ones(client):
    client.post("/api/catalog/import/registry")
    arts = {a["label"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert arts["big"]["assigned_tier"] == "mac-ssd"  # registry said pinned
    flash = next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == "nas-flash")
    client.patch(f"/api/catalog/artifacts/{arts['big']['id']}", json={"assigned_tier_id": flash})
    client.post("/api/catalog/import/registry")
    arts = {a["label"]: a for a in client.get("/api/catalog/artifacts").json()}
    assert arts["big"]["assigned_tier"] == "nas-flash"


# ------------------------------------------------------------------ policy and file ops
def test_ready_tier_assignment_rule():
    tiers = [TierSpec("ssd", 1, 100 * GB, role="serving"), TierSpec("fast", 2, 800 * GB),
             TierSpec("slow", 3, 800 * GB), TierSpec("cold", 4, None, role="archive")]
    a = ArtifactView("m", 10 * GB, "nas-only", {"fast": "verified"}, home="slow")
    p = evaluate(tiers, [a], Trigger("assignment"))
    assert [(x.op, x.tier, x.source_tier) for x in p.actions] == [("copy", "slow", "fast")]
    a.copies["slow"] = "verified"
    p = evaluate(tiers, [a], Trigger("assignment"))
    assert [(x.op, x.tier) for x in p.actions] == [("remove", "fast")]
    # Assigned hotter among ready tiers: the colder copy stays.
    b = ArtifactView("n", 10 * GB, "nas-only", {"fast": "verified", "slow": "verified"},
                     home="fast")
    assert evaluate(tiers, [b], Trigger("assignment")).actions == []


def test_assignment_trigger_ignores_idle_pressure_and_archive():
    tiers = [TierSpec("ssd", 1, 10 * GB, role="serving"), TierSpec("nas", 2, None),
             TierSpec("cold", 3, None, role="archive")]
    both = {"ssd": "verified", "nas": "verified"}
    arts = [ArtifactView("idle", 9 * GB, "cached", dict(both)),
            ArtifactView("own", 1 * GB, "cached", {"nas": "verified"}, protected=True)]
    assert evaluate(tiers, arts, Trigger("assignment")).actions == []
    assert sorted((a.rule, a.alias) for a in evaluate(tiers, arts, Trigger("schedule")).actions) \
        == [("archive", "idle"), ("archive", "own"), ("idle", "idle")]


def test_unsafe_lock_paths_are_refused(tmp_path):
    for bad in ("../x", "/etc/passwd", "a/../../b", "C:/x", ""):
        with pytest.raises(TransferError):
            safe_relative(bad)
    with pytest.raises(TransferError):
        copy_verified(tmp_path, tmp_path / "stage", tmp_path / "out", [FileSpec("../evil", 1)])
    with pytest.raises(TransferError, match="no locked file list"):
        copy_verified(tmp_path, tmp_path / "stage", tmp_path / "out", [])


# ------------------------------------------------------------------ staging (issue 14)
def _source(tmp_path) -> tuple[list[FileSpec], dict[str, bytes]]:
    data = {"model.safetensors": b"w" * 2048, "sub/config.json": b"{}"}
    for path, content in data.items():
        target = tmp_path / "src" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return [FileSpec(p, len(b), hashlib.sha256(b).hexdigest()) for p, b in data.items()], data


def test_a_copy_stages_outside_the_model_folder_and_arrives_in_one_step(tmp_path):
    specs, data = _source(tmp_path)
    staging, dst = tmp_path / "tier/.modelharbor-staging/job1", tmp_path / "tier/hf/org/m"
    seen = []

    def status(text: str) -> None:
        if text.startswith("moving"):   # every file is copied and verified by now
            seen.append((dst.exists(), (staging / "model.safetensors").is_file()))

    copy_verified(tmp_path / "src", staging, dst, specs, status=status)
    assert seen == [(False, True)]
    assert {p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file()} == set(data)
    assert not (tmp_path / "tier/.modelharbor-staging").exists()


def test_a_copy_that_fails_or_stops_while_placing_leaves_no_model_folder(tmp_path, monkeypatch):
    specs, _ = _source(tmp_path)
    staging, dst = tmp_path / "tier/.modelharbor-staging/job1", tmp_path / "tier/hf/org/m"
    (tmp_path / "src/model.safetensors").write_bytes(b"x" * 2048)   # same size, bad hash
    with pytest.raises(TransferError, match="sha256 mismatch"):
        copy_verified(tmp_path / "src", staging, dst, specs)
    assert not dst.exists() and not staging.exists()

    (tmp_path / "src/model.safetensors").write_bytes(b"w" * 2048)
    real, calls = os.replace, []

    def dies_on_the_second_file(a, b):
        calls.append(b)
        if len(calls) == 2:
            raise OSError("the disk went away")
        real(a, b)

    monkeypatch.setattr(os, "replace", dies_on_the_second_file)
    with pytest.raises(OSError, match="disk went away"):
        copy_verified(tmp_path / "src", staging, dst, specs)
    assert not dst.exists() and not staging.exists()


def _link(link, target) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"this platform cannot create a symlink here: {e}")


def _no_links(folder) -> bool:
    return not any(p.is_symlink() for p in folder.rglob("*"))


def test_a_link_at_a_copys_staging_name_never_changes_its_target(tmp_path):
    specs, data = _source(tmp_path)
    staging, dst = tmp_path / "tier/.modelharbor-staging/job1", tmp_path / "tier/hf/org/m"
    library = tmp_path / "tier/hf/org/other"            # another artifact's folder
    library.mkdir(parents=True)
    (library / "model.safetensors").write_bytes(b"keep")
    _link(staging, library)
    copy_verified(tmp_path / "src", staging, dst, specs)
    assert (library / "model.safetensors").read_bytes() == b"keep"
    assert (dst / "model.safetensors").read_bytes() == data["model.safetensors"]
    assert _no_links(dst) and not staging.exists() and not staging.is_symlink()


def test_a_link_left_in_a_downloads_staging_is_never_written_through_or_placed(tmp_path):
    from modelharbor.agent.transfer import download_verified

    data = {"model.gguf": b"w" * 64, "partial.gguf": b"p" * 64}
    specs = [FileSpec(p, len(b), hashlib.sha256(b).hexdigest()) for p, b in data.items()]
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "same.gguf").write_bytes(data["model.gguf"])    # what the lock asks for
    (outside / "other.gguf").write_bytes(b"other")
    staging, dst = tmp_path / "tier/.modelharbor-staging/job1", tmp_path / "tier/hf/org/m"
    _link(staging / "model.gguf", outside / "same.gguf")
    _link(staging / ".cache/partial.gguf.incomplete", outside / "other.gguf")

    def fetch(path, directory, progress):   # resumes a partial file, as the source does
        part = directory / ".cache" / f"{path}.incomplete"
        part.parent.mkdir(parents=True, exist_ok=True)
        with part.open("ab") as f:
            f.write(data[path])
        os.replace(part, directory / path)

    download_verified(fetch, staging, dst, specs)
    assert (outside / "same.gguf").read_bytes() == data["model.gguf"]
    assert (outside / "other.gguf").read_bytes() == b"other"
    assert _no_links(dst)
    assert {p.name: p.read_bytes() for p in dst.iterdir()} == data


@pytest.mark.parametrize("older, new", [
    ("Config.json", "config.json"),
    ("MLX-8bit/config.json", "mlx-8bit/config.json"),
    ("cafe\u0301.json", "caf\u00e9.json"),   # one name in two Unicode forms (macOS)
])
def test_removing_an_older_spelling_never_removes_the_placed_file(tmp_path, older, new):
    """Issue 324. Whether the two names are one file or two is the file system's to say."""
    folder = tmp_path / "tier" / "m"
    for name, data in ((older, b"old"), ("gone.json", b"old"), (new, b"new")):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    deleted = []
    remove_files(folder, [FileSpec(older, 0), FileSpec("gone.json", 0)], tmp_path / "tier",
                 deleted.append, placed=[folder / new])
    assert (folder / new).read_bytes() == b"new"
    assert [p for p in folder.rglob("*") if p.is_file()] == [next(folder.rglob("*.json"))]
    assert deleted[-1] == "gone.json"


def test_an_import_whose_file_differs_only_in_case_keeps_it(tmp_path):
    """Issue 324: moving a file to its own name in another case, then clearing where it was,
    must not delete it. The library folder is given in its other form (Windows only), since
    there two spellings of one path are equal and nothing would move."""
    from modelharbor.agent.transfer import import_verified, long_path

    folder, data = tmp_path / "tier" / "hf" / "org" / "m", b"w" * 64
    folder.mkdir(parents=True)
    (folder / "M-q4.gguf").write_bytes(data)
    import_verified(folder, long_path(folder), [FileSpec("m-Q4.gguf", 64)],
                    {"m-Q4.gguf": "M-q4.gguf"}, tmp_path / "tier")
    assert (folder / "m-Q4.gguf").read_bytes() == data
    assert [p.name.lower() for p in folder.iterdir()] == ["m-q4.gguf"]


def test_a_copy_into_a_folder_another_variant_uses_keeps_that_variants_files(tmp_path):
    specs, data = _source(tmp_path)
    staging, dst = tmp_path / "tier/.modelharbor-staging/job1", tmp_path / "tier/hf/org/m"
    dst.mkdir(parents=True)
    (dst / "other-Q8.gguf").write_bytes(b"other")
    copy_verified(tmp_path / "src", staging, dst, specs)
    assert (dst / "other-Q8.gguf").read_bytes() == b"other"
    assert (dst / "sub/config.json").read_bytes() == data["sub/config.json"]
    assert not staging.exists()
