"""Download from the model page: registry entry -> download job -> local agent -> verified
copy. Driven through the HTTP API, with a fake source for the lock and a fake fetcher for
the bytes."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from front_door import FrontDoor
from sqlalchemy import select

from modelharbor.agent.local import Worker
from modelharbor.agent.transfer import TransferError
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Dependency,
    DependencyKind,
    JobState,
    TransferJob,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo

REV, REV2 = "a" * 40, "b" * 40
WEIGHTS, CONFIG, PROJECTOR = b"w" * 4096, b'{"a": 1}', b"p" * 512


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Hub:
    """One repo, two GGUF variants; Q4 needs a projector. Also serves the bytes."""

    def __init__(self) -> None:
        self.revision = REV
        self.canonical_repo: str | None = None
        self.content = {"m-Q4.gguf": WEIGHTS, "m-Q8.gguf": WEIGHTS * 2, "config.json": CONFIG,
                        "mmproj.gguf": PROJECTOR}
        self.fetched: list[str] = []
        self.fail: str | None = None     # path that raises once
        self.corrupt: str | None = None  # path served with wrong bytes
        self.lock_path: str | None = None  # replaces the Q4 weights path in the lock
        self.on_fetch = None
        self.over_report = False  # report every byte twice, as a two-bar source does

    def _file(self, path: str, hashed: bool = True) -> FileInfo:
        data = self.content[path]
        return FileInfo(path=path, size=len(data), sha256=sha(data) if hashed else None)

    def detail(self, repo, revision, memory_budget_gb):
        q4 = [self._file("m-Q4.gguf"), self._file("config.json", hashed=False)]
        if self.lock_path:
            q4[0] = FileInfo(path=self.lock_path, size=1, sha256=None)
        variants = [
            VariantInfo(key="Q4", format="gguf", quantization="Q4", fit="fits", files=q4,
                        dependencies=[self._file("mmproj.gguf")], include=["m-Q4.gguf"],
                        total_bytes=len(WEIGHTS) + len(CONFIG) + len(PROJECTOR)),
            VariantInfo(key="Q8", format="gguf", quantization="Q8", fit="fits",
                        files=[self._file("m-Q8.gguf")], dependencies=[], include=["m-Q8.gguf"],
                        total_bytes=len(WEIGHTS) * 2),
        ]
        return ModelDetail(summary=ModelSummary(repo=self.canonical_repo or repo),
                           revision=revision or self.revision,
                           license="mit", variants=variants)

    def fetch(self, repo: str, revision: str, path: str, directory: Path, progress) -> None:
        self.fetched.append(path)
        if self.on_fetch:
            self.on_fetch(path)
        if self.fail == path:
            self.fail = None
            raise TransferError(f"connection lost fetching {path}")
        data = b"x" * len(self.content[path]) if self.corrupt == path else self.content[path]
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        progress(len(data))
        if self.over_report:
            progress(len(data))


def _make(tmp_path, tiers, enabled: bool = True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    s = Settings(database_url=database_url(tmp_path), tiers=tiers)
    s.llm.enabled = False
    for t in s.tiers:   # the local agent works on this machine's tiers, not another host's
        t.local_agent = enabled and t.host == "local"
    hub = Hub()
    app = create_app(s)
    app.state.hf = hub
    return TestClient(app), Worker(s, fetch=hub.fetch), hub, tmp_path


def _tiers(tmp_path, budget_gb: float = 1, host: str = "local"):
    return [TierConfig(name=n, level=i, role=r, host=host, root=str(tmp_path / n),
                       budget_gb=budget_gb)
            for i, (n, r) in enumerate(
                (("ssd", "serving"), ("flash", "ready"), ("archive", "archive")), start=1)]


@pytest.fixture
def env(tmp_path):
    return _make(tmp_path, _tiers(tmp_path))


def _tier_id(client, name: str) -> int:
    return next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == name)


def _start(client, **body):
    return client.post("/api/downloads", json={"repo": "org/m-GGUF", "variant": "Q4"} | body)


def _jobs(client) -> list[tuple[str, str, str, str]]:
    return [(j["op"], j["tier"], j["rule"], j["state"])
            for j in reversed(client.get("/api/jobs").json()["jobs"])]


def _job(client, job_id: int) -> dict:
    return next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job_id)


def _artifact(client, alias: str) -> dict:
    return next(a for a in client.get("/api/catalog/artifacts").json() if a["label"] == alias)


def _copies(client, alias: str) -> dict[str, str]:
    return {c["tier"]: c["state"] for c in _artifact(client, alias)["copies"]}


FOLDER = ("hf", "org", "m-GGUF")


# ------------------------------------------------------------------ happy path
def test_download_uses_source_spelling_for_the_repository(env):
    client, worker, hub, root = env
    hub.canonical_repo = "org/m-GGUF"
    result = _start(client, repo="ORG/m-gguf", variant="Q8", alias="eight")
    assert result.status_code == 201, result.text
    assert result.json()["artifact"]["repo"] == "org/m-GGUF"
    worker.tick()
    assert (root / "flash" / "hf" / "org" / "m-GGUF" / "m-Q8.gguf").read_bytes() == WEIGHTS * 2

    duplicate = _start(client, repo="org/m-gguf", variant="Q8")
    assert duplicate.status_code == 409
    assert "eight already has a verified copy" in duplicate.json()["detail"]


def test_source_spelling_keeps_download_requests_subject_to_approval_and_hold(env):
    client, worker, hub, _ = env
    hub.canonical_repo = "org/m-GGUF"
    body = {"repo": "org/m-gguf", "variant": "Q4", "source": "mcp"}
    requested = client.post("/api/downloads/requests", json=body)
    assert requested.status_code == 201, requested.text
    assert requested.json()["artifact"]["repo"] == "org/m-GGUF"
    assert requested.json()["job"]["state"] == "proposed"
    worker.tick()
    assert not hub.fetched

    artifact_id = requested.json()["artifact"]["id"]
    hold = client.patch(f"/api/catalog/artifacts/{artifact_id}", json={"held": True})
    assert hold.status_code == 200, hold.text
    hub.revision = REV2
    other = client.post("/api/downloads/requests", json=body)
    assert other.status_code == 409 and "another commit" in other.json()["detail"]
    direct = _start(client, repo="org/m-gguf")
    assert direct.status_code == 409 and "held" in direct.json()["detail"]


def test_source_spelling_does_not_redirect_to_another_repository(env):
    client, _, hub, _ = env
    hub.canonical_repo = "another/m-GGUF"
    response = _start(client)
    assert response.status_code == 409
    assert "another/m-GGUF" in response.json()["detail"]
    assert not _jobs(client)


def test_download_adds_a_registry_entry_and_a_verified_copy(env):
    client, worker, hub, root = env
    r = _start(client)
    assert r.status_code == 201, r.text
    art, job = r.json()["artifact"], r.json()["job"]
    assert art["alias"] == "m-gguf-q4" and art["revision"] == REV and art["repo"] == "org/m-GGUF"
    assert art["quantization"] == "Q4" and art["assigned_tier"] is None
    assert (job["op"], job["tier"], job["state"], job["has_agent"]) == (
        "download", "flash", "queued", True)   # default: the hottest ready tier
    assert _copies(client, "m-gguf-q4") == {"flash": "transferring"}
    assert not (root / "flash").joinpath(*FOLDER).exists()   # the request fetched nothing

    worker.tick()
    done = _job(client, job["id"])
    assert done["state"] == "done" and done["bytes_done"] == done["bytes_total"] > 0
    # The same click approved the copy to the archive tier, which follows the download.
    assert _jobs(client)[1:] == [("copy", "archive", "download", "done")]
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    folder = (root / "flash").joinpath(*FOLDER)
    assert (folder / "m-Q4.gguf").read_bytes() == WEIGHTS
    assert (folder / "mmproj.gguf").read_bytes() == PROJECTOR   # the projector comes along
    assert sorted(hub.fetched) == ["config.json", "m-Q4.gguf", "mmproj.gguf"]
    assert not (root / "flash" / ".modelharbor-staging").exists()


def test_the_destination_tier_can_be_chosen(env):
    client, worker, _, root = env
    r = _start(client, tier_id=_tier_id(client, "ssd"))
    assert r.status_code == 201 and r.json()["job"]["tier"] == "ssd"
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"ssd": "verified", "archive": "verified"}
    assert (root / "ssd").joinpath(*FOLDER, "m-Q4.gguf").is_file()


def test_default_destination_is_the_serving_tier_when_no_tier_is_ready(tmp_path):
    client, worker, _, _ = _make(tmp_path, _tiers(tmp_path)[:1])
    assert _start(client).json()["job"]["tier"] == "ssd"


def test_unknown_tiers_are_refused(env):
    client, _, _, _ = env
    assert _start(client, tier_id=999).status_code == 404
    assert client.get("/api/catalog/artifacts").json() == []


def test_a_download_to_the_archive_tier_starts_the_artifact_retired(env):
    client, worker, _, root = env
    r = _start(client, tier_id=_tier_id(client, "archive"))
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["assigned_tier"] == "archive"
    worker.tick()
    assert _jobs(client) == [("download", "archive", "download", "done")]   # nothing follows
    assert _copies(client, "m-gguf-q4") == {"archive": "verified"}
    assert _artifact(client, "m-gguf-q4")["archive"] == {"state": "archived", "detail": None}
    assert (root / "archive").joinpath(*FOLDER, "m-Q4.gguf").is_file()


def test_the_model_is_usable_before_its_archive_copy_verifies(env):
    client, worker, _, _ = env
    archive = _tier_id(client, "archive")
    client.patch(f"/api/tiers/{archive}", json={"local_agent": False})   # no agent writes it
    _start(client)
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    assert _jobs(client)[1:] == [("copy", "archive", "download", "queued")]
    state = _artifact(client, "m-gguf-q4")["archive"]
    assert state["state"] == "waiting" and "archive" in state["detail"], state
    # A one-time move to the serving tier runs meanwhile.
    assert client.post("/api/moves", json={"artifact": "m-gguf-q4", "tier": "ssd"}).status_code \
        == 201
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "ssd": "verified"}


def test_a_legacy_nonportable_copy_is_flagged_and_not_archived(env):
    client, worker, _, root = env
    archive = _tier_id(client, "archive")
    client.patch(f"/api/tiers/{archive}", json={"local_agent": False})
    _start(client)
    worker.tick()
    with new_session() as session:  # a lock written by a previous version
        session.scalar(select(ArtifactFile).where(
            ArtifactFile.path == "mmproj.gguf")).path = "sub/mm:proj.gguf"
        session.commit()
    client.patch(f"/api/tiers/{archive}", json={"local_agent": True})
    worker.tick()
    [copy] = _artifact(client, "m-gguf-q4")["copies"]
    assert copy["state"] == "verified" and copy["tier"] == "flash"
    assert "sub/mm:proj.gguf" in copy["filename_problem"]
    assert "forbidden" in copy["filename_problem"]
    job = next(j for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "copy")
    assert job["state"] == "queued" and "sub/mm:proj.gguf" in job["detail"]
    # Refuse upfront instead of permanently marking an unremovable model "removing".
    art = _artifact(client, "m-gguf-q4")
    preview = client.get(f"/api/catalog/artifacts/{art['id']}/removal").json()
    assert not preview["allowed"] and "sub/mm:proj.gguf" in str(preview["refusals"])
    assert (root / "flash").joinpath(*FOLDER, "m-Q4.gguf").read_bytes() == WEIGHTS
    assert not (root / "archive").joinpath(*FOLDER).exists()


def test_cancelling_the_archive_copy_leaves_it_to_the_archive_rule(env):
    client, worker, _, _ = env
    archive = _tier_id(client, "archive")
    client.patch(f"/api/tiers/{archive}", json={"local_agent": False})
    _start(client)
    worker.tick()
    copy = next(j for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "copy")
    assert client.post(f"/api/jobs/{copy['id']}/cancel").status_code == 200
    worker.tick()   # not queued again: the archive rule may propose it after dismiss_days
    assert [j for j in _jobs(client) if j[0] == "copy"] == [
        ("copy", "archive", "download", "cancelled")]
    assert _artifact(client, "m-gguf-q4")["archive"]["state"] == "not archived yet"


def test_with_no_archive_tier_a_download_queues_nothing_more(tmp_path):
    client, worker, _, _ = _make(tmp_path, _tiers(tmp_path)[:2])
    _start(client)
    worker.tick()
    assert _jobs(client) == [("download", "flash", "download", "done")]
    assert _artifact(client, "m-gguf-q4")["archive"] is None


def test_unknown_variant_is_refused(env):
    client, _, _, _ = env
    assert _start(client, variant="Q2").status_code == 404


def test_files_without_a_source_hash_get_the_computed_one(env):
    client, worker, _, _ = env
    _start(client)
    worker.tick()
    files = {f["path"]: f["sha256"] for f in _artifact(client, "m-gguf-q4")["files"]}
    assert files["config.json"] == sha(CONFIG) and files["m-Q4.gguf"] == sha(WEIGHTS)


# ------------------------------------------------------------------ failures
def test_a_checksum_mismatch_fails_and_leaves_nothing_in_the_tier(env):
    client, worker, hub, root = env
    hub.corrupt = "m-Q4.gguf"
    job = _start(client).json()["job"]
    worker.tick()
    failed = _job(client, job["id"])
    assert failed["state"] == "failed" and "m-Q4.gguf" in failed["detail"]
    assert _copies(client, "m-gguf-q4") == {"flash": "partial"}
    assert not (root / "flash").joinpath(*FOLDER).exists()


def test_retry_resumes_the_files_already_fetched(env):
    client, worker, hub, _ = env
    hub.fail = "mmproj.gguf"   # fetched last: the lock's files, then its dependencies
    job = _start(client).json()["job"]
    worker.tick()
    assert _job(client, job["id"])["state"] == "failed"
    worker.tick()              # a failed job is not retried on its own
    assert _job(client, job["id"])["state"] == "failed"

    hub.fetched.clear()
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    assert _copies(client, "m-gguf-q4") == {"flash": "transferring"}
    worker.tick()
    assert _job(client, job["id"])["state"] == "done"
    assert hub.fetched == ["mmproj.gguf"]
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}


@pytest.mark.parametrize(("path", "reason"), [
    ("CON/Model-Q4_K_M.gguf", "reserved"),
    ("nul.Q3_K_M.gguf", "reserved"),
    ("sub/LpT9.bin", "reserved"),
    ("trail./Model-Q5_K_M.gguf", "trailing"),
    ("trail /Model-Q6_K.gguf", "trailing"),
    ("sub/Model:Q8_0.gguf", "forbidden"),
    ("sub/Model?.gguf", "forbidden"),
])
def test_nonportable_download_is_refused_before_registry_or_file_changes(env, path, reason):
    client, worker, hub, _ = env
    hub.lock_path = path
    response = _start(client)
    assert response.status_code == 422
    assert path in response.json()["detail"] and reason in response.json()["detail"]
    worker.tick()
    assert not hub.fetched and not _jobs(client)
    assert client.get("/api/catalog/artifacts").json() == []


def test_an_unsafe_path_in_the_lock_writes_nothing(env):
    client, worker, hub, root = env
    hub.lock_path = "../../escape.gguf"
    job = _start(client).json()["job"]
    worker.tick()
    failed = _job(client, job["id"])
    assert failed["state"] == "failed" and "unsafe" in failed["detail"]
    assert hub.fetched == [] and not (root / "escape.gguf").exists()


# ------------------------------------------------------------------ cancel
def test_cancelling_a_queued_download_removes_the_copy_record(env):
    client, worker, hub, _ = env
    job = _start(client).json()["job"]
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    worker.tick()
    assert _job(client, job["id"])["state"] == "cancelled" and hub.fetched == []
    assert _copies(client, "m-gguf-q4") == {}


def test_progress_never_runs_ahead_of_the_files_delivered(env):
    client, worker, hub, _ = env
    hub.over_report = True
    job = _start(client).json()["job"]
    sizes = {p: len(d) for p, d in hub.content.items()}
    seen: list[tuple[str, int, str]] = []
    hub.on_fetch = lambda path: seen.append(
        (path, _job(client, job["id"])["bytes_done"], _job(client, job["id"])["detail"]))
    worker.tick()

    order = [p for p, _, _ in seen]
    for n, (path, done, detail) in enumerate(seen):
        assert done == sum(sizes[p] for p in order[:n])  # only the files already whole
        assert detail == f"downloading file {n + 1} of 3: {path}"
    done = _job(client, job["id"])
    assert (done["state"], done["bytes_done"], done["detail"]) == (
        "done", done["bytes_total"], None)


def test_a_running_download_says_when_it_is_verifying(env, monkeypatch):
    client, worker, _, _ = env
    job = _start(client).json()["job"]
    from modelharbor.agent import transfer
    real, seen = transfer.sha256_of, []

    def hashing(path):
        seen.append(_job(client, job["id"])["detail"])
        return real(path)

    monkeypatch.setattr(transfer, "sha256_of", hashing)
    worker.tick()
    assert len(seen) == 3 and all(d.startswith("verifying file ") for d in seen)
    assert sorted(d.split(": ")[1] for d in seen) == ["config.json", "m-Q4.gguf", "mmproj.gguf"]


def test_cancelling_a_running_download_stops_it_and_clears_staging(env):
    client, worker, hub, root = env
    job = _start(client).json()["job"]

    def cancel_midway(path: str) -> None:
        if path == "config.json":
            assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200

    hub.on_fetch = cancel_midway
    worker.tick()
    assert _job(client, job["id"])["state"] == "cancelled"
    assert "mmproj.gguf" not in hub.fetched
    assert _copies(client, "m-gguf-q4") == {}
    assert not (root / "flash" / ".modelharbor-staging").exists()
    assert not (root / "flash").joinpath(*FOLDER).exists()


def test_a_failed_download_can_be_cancelled_and_started_again(env):
    client, worker, hub, root = env
    hub.fail = "m-Q4.gguf"
    job = _start(client).json()["job"]
    worker.tick()
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    worker.tick()
    assert not (root / "flash" / ".modelharbor-staging").exists()
    again = _start(client)
    assert again.status_code == 201 and again.json()["artifact"]["id"] == \
        _artifact(client, "m-gguf-q4")["id"]
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}


# ------------------------------------------------------------------ registry rules
def test_a_second_download_of_the_same_variant_conflicts(env):
    client, worker, _, _ = env
    assert _start(client).status_code == 201
    busy = _start(client)
    assert busy.status_code == 409 and "already downloading" in busy.json()["detail"]
    worker.tick()
    have = _start(client)
    assert have.status_code == 409 and "m-gguf-q4" in have.json()["detail"]


def test_an_artifact_in_the_registry_can_be_downloaded_to_another_tier(env):
    client, worker, _, _ = env
    _start(client)
    worker.tick()
    r = _start(client, tier_id=_tier_id(client, "ssd"))
    assert r.status_code == 201
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "ssd": "verified",
                                            "archive": "verified"}
    assert len(client.get("/api/catalog/artifacts").json()) == 1


def test_alias_can_be_chosen_and_a_taken_alias_conflicts(env):
    client, _, _, _ = env
    assert _start(client, alias="chat-small").json()["artifact"]["alias"] == "chat-small"
    taken = _start(client, variant="Q8", alias="chat-small")
    assert taken.status_code == 409 and "chat-small" in taken.json()["detail"]
    assert _start(client, alias="Not OK!").status_code == 422
    # The same variant under a second alias points back to the entry that exists.
    dup = _start(client, alias="other")
    assert dup.status_code == 409 and "chat-small" in dup.json()["detail"]


def test_a_newer_commit_supersedes_under_the_same_alias(env):
    client, worker, hub, root = env
    _start(client)
    worker.tick()
    hub.revision, hub.content["m-Q4.gguf"] = REV2, b"n" * 4096
    r = _start(client)
    assert r.status_code == 201 and r.json()["artifact"]["revision"] == REV2
    labels = sorted(a["label"] for a in client.get("/api/catalog/artifacts").json())
    assert labels == ["m-gguf-q4", f"m-gguf-q4@{REV[:8]}"]
    assert _start(client).status_code == 409   # one download per alias at a time

    # The new revision replaces the old one in the folder they share, on the archive tier
    # too.
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    for tier in ("flash", "archive"):
        assert (root / tier).joinpath(*FOLDER, "m-Q4.gguf").read_bytes() == b"n" * 4096
    assert _copies(client, f"m-gguf-q4@{REV[:8]}") == {}


def _target_with_draft(client, worker) -> None:
    """Q8 is a target whose draft is Q4; both have a verified copy on flash."""
    _start(client)
    _start(client, variant="Q8")
    worker.tick()
    with new_session() as session:
        arts = {a.alias: a for a in session.scalars(select(Artifact))}
        target, draft = arts["m-gguf-q8"], arts["m-gguf-q4"]
        draft.role = "draft"
        target.dependencies.append(Dependency(requires_id=draft.id, kind=DependencyKind.draft))
        target.personal_use, target.engines, target.purpose = True, ["splash"], ["coding"]
        session.commit()


def test_superseding_a_dependency_through_download_repoints_its_dependents(env):
    # Issue 12: the target must follow its draft to the new revision, or it can never be
    # promoted again (a superseded artifact is not promoted).
    client, worker, hub, root = env
    _target_with_draft(client, worker)
    hub.revision, hub.content["m-Q4.gguf"] = REV2, b"n" * 4096
    new = _start(client).json()["artifact"]
    assert new["revision"] == REV2
    with new_session() as session:
        assert session.get(Artifact, new["id"]).role == "draft"
    assert _artifact(client, "m-gguf-q8")["dependencies"] == ["m-gguf-q4"]
    worker.tick()

    target = _artifact(client, "m-gguf-q8")
    client.patch(f"/api/catalog/artifacts/{target['id']}",
                 json={"assigned_tier_id": _tier_id(client, "ssd")})
    worker.tick()
    assert client.get("/api/jobs").json()["waiting"] == []
    assert _copies(client, "m-gguf-q8")["ssd"] == "verified"
    assert _copies(client, "m-gguf-q4")["ssd"] == "verified"
    assert (root / "ssd").joinpath(*FOLDER, "m-Q4.gguf").read_bytes() == b"n" * 4096


def test_superseding_a_dependent_through_download_keeps_what_it_had(env):
    # Issue 12: dependencies, engines, purpose and the personal-use flag carry over.
    client, worker, hub, _ = env
    _target_with_draft(client, worker)
    hub.revision = REV2
    r = _start(client, variant="Q8")
    assert r.status_code == 201, r.text
    new = r.json()["artifact"]
    assert (new["revision"], new["personal_use"]) == (REV2, True)
    assert new["dependencies"] == ["m-gguf-q4"]
    with new_session() as session:
        a = session.get(Artifact, new["id"])
        assert (a.engines, a.purpose) == (["splash"], ["coding"])
    old = _artifact(client, f"m-gguf-q8@{REV[:8]}")
    assert old["dependencies"] == ["m-gguf-q4"] and old["personal_use"] is True


def test_superseding_takes_the_personal_use_flag_the_request_sends(env):
    client, worker, hub, _ = env
    _target_with_draft(client, worker)
    hub.revision = REV2
    new = _start(client, variant="Q8", personal_use=False).json()["artifact"]
    assert new["personal_use"] is False


def test_a_newer_commit_waits_while_the_older_revision_is_in_use(env, monkeypatch):
    client, worker, hub, _ = env
    _start(client)
    worker.tick()
    FrontDoor(monkeypatch, worker).report(("chat", "m-gguf-q4", None),
                                          loaded=(("m-gguf-q4", REV),))
    hub.revision = REV2
    job = _start(client).json()["job"]
    hub.fetched.clear()
    worker.tick()
    waiting = _job(client, job["id"])
    assert waiting["state"] == "queued" and "in use" in waiting["detail"]
    assert hub.fetched == []


def test_a_pinned_revision_is_locked_as_given(env):
    client, _, _, _ = env
    assert _start(client, revision=REV2).json()["artifact"]["revision"] == REV2


# ------------------------------------------------------------------ guards and agents
def test_a_download_over_the_tier_budget_waits_with_a_reason(tmp_path):
    client, worker, hub, _ = _make(tmp_path, _tiers(tmp_path, budget_gb=0.000004))  # 4 kB
    job = _start(client).json()["job"]
    worker.tick()
    waiting = _job(client, job["id"])
    assert waiting["state"] == "queued" and "budget" in waiting["detail"]
    assert hub.fetched == []

    tier = _tier_id(client, "flash")
    assert client.patch(f"/api/tiers/{tier}", json={"budget_gb": 1}).status_code == 200
    worker.tick()
    assert _job(client, job["id"])["state"] == "done"


Q4_BYTES = len(WEIGHTS) + len(CONFIG) + len(PROJECTOR)


def _archive_budget(tmp_path, budget_bytes: int):
    tiers = _tiers(tmp_path)
    tiers[2].budget_gb = budget_bytes / 1e9
    return _make(tmp_path, tiers)


def test_a_download_to_the_archive_may_fill_its_budget_past_the_high_water_mark(tmp_path):
    # 4.6 kB into an empty 5 kB archive: past its 90% mark, within its budget.
    client, worker, _, _ = _archive_budget(tmp_path, 5000)
    archive = next(t for t in client.get("/api/downloads/options").json()["tiers"]
                   if t["name"] == "archive")
    assert archive["free_bytes"] == 5000   # the panel shows the archive's own limit
    job = _start(client, tier_id=archive["id"]).json()["job"]
    worker.tick()
    assert _job(client, job["id"])["state"] == "done"
    assert _copies(client, "m-gguf-q4") == {"archive": "verified"}


def test_a_download_over_the_archive_budget_waits_with_the_archive_reason(tmp_path):
    client, worker, hub, _ = _archive_budget(tmp_path, 4000)
    job = _start(client, tier_id=_tier_id(client, "archive")).json()["job"]
    worker.tick()
    waiting = _job(client, job["id"])
    assert waiting["state"] == "queued" and hub.fetched == []
    assert waiting["detail"] == (f"waiting: does not fit on archive, 0.0 MB left in its budget "
                                 f"and {Q4_BYTES / 1e6:.1f} MB needed")


def test_a_download_to_the_archive_leaves_an_existing_models_assignment_alone(env):
    client, worker, _, root = env
    _start(client)   # automatic, verified on flash, then archived by the same click
    worker.tick()
    with new_session() as session:   # as if its archive copy had never been made
        from modelharbor.catalog.models import Copy
        session.query(Copy).filter(Copy.tier_id == _tier_id(client, "archive")).delete()
        session.commit()
    r = _start(client, tier_id=_tier_id(client, "archive"))   # no assignment sent
    assert r.status_code == 201 and r.json()["artifact"]["assigned_tier"] is None
    worker.tick()
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["assigned_tier"] is None
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    assert (root / "flash").joinpath(*FOLDER, "m-Q4.gguf").is_file()


def test_no_agent_for_the_host_leaves_the_download_queued(tmp_path):
    client, worker, hub, _ = _make(tmp_path, _tiers(tmp_path, host="nas"))
    job = _start(client).json()["job"]
    assert job["has_agent"] is False
    worker.tick()
    assert _job(client, job["id"])["state"] == "queued" and hub.fetched == []


def test_assignment_given_with_the_download_runs_after_it_verifies(env):
    client, worker, _, root = env
    r = _start(client, assignment=_tier_id(client, "ssd"))
    assert r.json()["artifact"]["assigned_tier"] == "ssd" and r.json()["job"]["tier"] == "flash"
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "ssd": "verified",
                                            "archive": "verified"}
    assert (root / "ssd").joinpath(*FOLDER, "mmproj.gguf").is_file()


def test_personal_use_is_recorded(env):
    client, _, _, _ = env
    assert _start(client, personal_use=True).json()["artifact"]["personal_use"] is True


def test_options_report_the_default_tier_and_free_budget(env):
    client, _, _, _ = env
    out = client.get("/api/downloads/options",
                     params={"repo": "org/m_GGUF", "quantization": "Q4_K_M"}).json()
    assert out["alias"] == "m-gguf-q4-k-m"
    assert out["default_tier_id"] == _tier_id(client, "flash")
    assert [t["name"] for t in out["tiers"]] == ["ssd", "flash", "archive"]
    assert out["tiers"][0]["free_bytes"] == 900_000_000 and out["tiers"][0]["has_agent"] is True


def test_a_cancelled_download_the_agent_never_saw_is_cleared_on_the_next_pass(env):
    client, worker, _, _ = env
    job = _start(client).json()["job"]
    with new_session() as session:   # the service stopped while the job was running
        row = session.get(TransferJob, job["id"])
        row.state = JobState.running
        session.commit()
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    assert _copies(client, "m-gguf-q4") == {"flash": "transferring"}
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {}


def test_the_local_agent_serves_another_hosts_tier_once_enabled_for_it(tmp_path):
    tiers = _tiers(tmp_path)
    tiers[1].host = "nas"   # the flash tier is a share mounted here
    client, worker, hub, root = _make(tmp_path, tiers)
    job = _start(client).json()["job"]
    assert job["tier"] == "flash" and job["has_agent"] is False
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "transferring"}   # waits for an agent

    # Ticking Local agent on the tier makes the service use its path itself.
    flash = next(t for t in client.get("/api/tiers").json() if t["name"] == "flash")
    r = client.patch(f"/api/tiers/{flash['id']}", json={"local_agent": True})
    assert r.status_code == 200 and r.json()["local_agent"] and r.json()["host"] == "nas"
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}


# ------------------------------------------------------------------ stored quantization labels
class DwqHub(Hub):
    """One MLX repository named with a bit width and a method."""

    def detail(self, repo, revision, memory_budget_gb):
        v = VariantInfo(key="default", format="mlx", quantization="4bit-dwq", fit="fits",
                        files=[self._file("config.json")], dependencies=[],
                        include=["config.json"], total_bytes=len(CONFIG))
        return ModelDetail(summary=ModelSummary(repo=repo), revision=revision or self.revision,
                           license="mit", variants=[v])


def test_an_artifact_stored_with_an_old_label_is_found_after_the_upgrade(tmp_path):
    from modelharbor.db import init_db

    client, _, _, _ = _make(tmp_path, _tiers(tmp_path))
    client.app.state.hf = DwqHub()
    repo, url = "org/M-MLX-4bit-DWQ", database_url(tmp_path)
    with new_session() as session:  # written by a version that labelled it "dwq"
        session.add_all([
            Artifact(alias="m-mlx-4bit-dwq", repo=repo, format="mlx", quantization="dwq",
                     revision=REV, files=[ArtifactFile(path="config.json", size=len(CONFIG),
                                                       sha256=sha(CONFIG))]),
            Artifact(alias="local-dwq", source="local", repo="Folder-4bit-DWQ", format="mlx",
                     quantization="dwq"),
            Artifact(alias="m-gguf", repo="org/M-4bit-DWQ-GGUF", format="gguf",
                     quantization="DWQ"),
        ])
        session.commit()

    init_db(url)   # the next start brings the label up to date
    init_db(url)   # and a start after it changes nothing more
    with new_session() as session:
        rows = {a.alias: a.quantization for a in session.scalars(select(Artifact))}
    assert rows == {"m-mlx-4bit-dwq": "4bit-dwq", "local-dwq": "dwq", "m-gguf": "DWQ"}

    r = client.post("/api/downloads", json={"repo": repo})
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["alias"] == "m-mlx-4bit-dwq"
    with new_session() as session:
        assert len(session.scalars(select(Artifact).where(Artifact.repo == repo)).all()) == 1
