"""Force Remove only forgets catalog records and preserves exact archive coverage."""

import pytest
from sqlalchemy import select

from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    MoveRequest,
    Scan,
    Tier,
    TransferJob,
)
from modelharbor.db import new_session


def force(client, tier_id, copies=0, name="nas-flash"):
    return client.delete(f"/api/tiers/{tier_id}", params={
        "force": True, "expected_name": name, "expected_copies": copies,
    })


def test_empty_tier_and_stale_confirmation(client):
    ssd, flash = client.get("/api/tiers").json()
    assert force(client, flash["id"], name="renamed").status_code == 409
    assert force(client, flash["id"], copies=1).status_code == 409
    assert force(client, flash["id"]).status_code == 204
    r = force(client, ssd["id"], name=ssd["name"])
    assert r.status_code == 409 and "at least one tier" in r.json()["detail"]


@pytest.mark.parametrize("coverage", ["none", "partial", "missing", "wrong revision",
                                      "wrong path", "ready", "verified"])
def test_exact_archive_coverage(client, tmp_path, coverage):
    path = tmp_path / "sentinel"
    path.write_text("unchanged")
    with new_session() as session:
        _, flash = session.scalars(select(Tier).order_by(Tier.level)).all()
        archive = Tier(level=3, role="archive", name="archive", host="nas")
        if coverage == "ready":
            archive.role = "ready"
        session.add(archive)
        for alias in ("a", "b"):
            art = Artifact(alias=alias, repo="o/a", format="mlx", revision="a" * 40)
            session.add(ArtifactFile(artifact=art, path="weights", size=4))
            session.add(Copy(artifact=art, tier=flash, path=str(path), state=CopyState.verified))
            state = CopyState.verified
            if alias == "b":
                if coverage == "none":
                    continue
                if coverage == "wrong revision":
                    art = Artifact(alias=alias, repo="o/a", format="mlx", revision="b" * 40,
                                   superseded_by=art)
                if coverage in ("partial", "missing"):
                    state = CopyState(coverage)
            session.add(Copy(artifact=art, tier=archive, path=alias, state=state,
                             path_mismatch=alias == "b" and coverage == "wrong path"))
        session.commit()
        fid, aid = flash.id, archive.id

    assert client.delete(f"/api/tiers/{fid}").status_code == 409
    assert force(client, aid, 1 if coverage == "none" else 2, "archive").status_code == 409
    result = force(client, fid, 2)
    ok = coverage == "verified"
    if ok:
        assert result.status_code == 204
    else:
        assert result.status_code == 409 and "archive" in result.json()["detail"]
    with new_session() as session:
        assert (session.get(Tier, fid) is None) == ok
        assert len(session.scalars(select(Copy).where(Copy.tier_id == fid)).all()) == (
            0 if ok else 2)
        assert len(session.scalars(select(Copy).where(Copy.tier_id == aid)).all()) == (
            1 if coverage == "none" else 2)
        assert len(session.scalars(select(ArtifactFile)).all()) == 2
        assert len(session.scalars(select(Artifact)).all()) == (
            3 if coverage == "wrong revision" else 2)
        assert session.scalar(select(TransferJob)) is None
    assert path.read_text() == "unchanged"


@pytest.mark.parametrize("blocker", ["assigned", "transfer", "scan", "move request"])
def test_force_does_not_bypass_existing_guards(client, blocker):
    with new_session() as session:
        ssd, flash = session.scalars(select(Tier).order_by(Tier.level)).all()
        art = Artifact(alias="a", repo="o/a", format="mlx")
        session.add(art)
        session.flush()
        if blocker == "assigned":
            art.assigned_tier_id = flash.id
        elif blocker == "transfer":
            session.add(TransferJob(op="copy", artifact_id=art.id, tier_id=ssd.id,
                                    source_tier_id=flash.id, state=JobState.queued,
                                    rule="user", reason="r"))
        elif blocker == "scan":
            session.add(Scan(tier_id=flash.id, state="queued"))
        else:
            session.add(MoveRequest(artifact_id=art.id, tier_id=flash.id, source="ui",
                                    state="pending"))
        session.commit()
        fid = flash.id
    r = force(client, fid)
    assert r.status_code == 409 and blocker in r.json()["detail"]
    with new_session() as session:
        assert session.get(Tier, fid)
