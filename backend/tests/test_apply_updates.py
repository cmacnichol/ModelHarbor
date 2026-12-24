"""Applying updates (issue 111, slice 3; docs/tiering.md, "Updates", "Applying an update",
rules 11 and 12): the Update route, Download of another commit, the update rule in each
mode, and the copies that replace the older revision on every tier. Driven through the HTTP
API with a fake source that keeps each commit's files and serves their bytes, and the local
agent working on temp folders."""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path

import pytest
from databases import database_url
from fastapi.testclient import TestClient
from front_door import FrontDoor, load_elsewhere, unload_elsewhere
from sqlalchemy import select

from modelharbor.agent.local import Worker, copy_dir
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    Setting,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo
from modelharbor.tiers import apply_update
from modelharbor.tiers.automation import HOUSEKEEPING, RULES, Automation

REPO = "org/m-GGUF"
REV, REV2 = "a" * 40, "b" * 40
OLD, NEW = b"o" * 3000, b"n" * 3000
CONFIG = b'{"a": 1}'


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Hub:
    """One repository, one GGUF variant (Q4: weights and a configuration file), its files at
    each commit; the last commit added is the latest. Also serves the bytes."""

    name = "fake"

    def __init__(self) -> None:
        self.commits: dict[str, dict[str, bytes]] = {
            REV: {"m-Q4.gguf": OLD, "config.json": CONFIG}}
        self.on_fetch = None   # called before each file is served

    def commit(self, rev: str, weights: bytes = NEW) -> None:
        """A new latest commit whose weights changed."""
        self.commits[rev] = dict(list(self.commits.values())[-1]) | {"m-Q4.gguf": weights}

    def _detail(self, repo: str, revision: str | None) -> ModelDetail:
        rev = revision or list(self.commits)[-1]
        content = self.commits[rev]
        files = [FileInfo(path="m-Q4.gguf", size=len(content["m-Q4.gguf"]),
                          sha256=sha(content["m-Q4.gguf"])),
                 FileInfo(path="config.json", size=len(content["config.json"]),
                          blob_id=hashlib.sha1(content["config.json"]).hexdigest())]
        v = VariantInfo(key="Q4", format="gguf", quantization="Q4", fit="fits", files=files,
                        dependencies=[], include=["m-Q4.gguf"],
                        total_bytes=sum(len(b) for b in content.values()))
        return ModelDetail(summary=ModelSummary(repo=repo), revision=rev, license="mit",
                           variants=[v])

    def detail(self, repo, revision, memory_budget_gb):
        return self._detail(repo, revision)

    def repo_detail(self, repo, revision, memory_budget_gb):
        return self._detail(repo, revision)

    def revisions(self, repo, limit=None):
        return list(reversed(self.commits))[:limit]

    def card(self, repo, revision):
        return ""

    def search(self, query, fmts, sort, limit, max_gb=None):
        return []

    def fetch(self, repo: str, revision: str, path: str, directory: Path, progress) -> None:
        if self.on_fetch is not None:
            self.on_fetch()
        data = self.commits[revision][path]
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        progress(len(data))


TIERS4 = (("ssd", "serving"), ("fast", "ready"), ("flash", "ready"), ("archive", "archive"))


def _make(tmp_path, tiers=TIERS4):
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=1)
               for i, (n, r) in enumerate(tiers, start=1)],
    )
    s.llm.enabled = False
    for t in s.tiers:
        t.local_agent = True
    hub = Hub()
    app = create_app(s)
    app.state.hf = hub
    client = TestClient(app)
    # The archive rule would propose an archive copy of everything; rule 9 still runs. The
    # update rule is off unless a test switches it on: the Update click is tested first.
    _set(client, archive="off", update="off")
    return client, Worker(s, fetch=hub.fetch, source=hub), hub, tmp_path


@pytest.fixture
def env(tmp_path):
    return _make(tmp_path)


def _set(client, **changes):
    body = client.get("/api/automation").json()["settings"] | changes
    r = client.put("/api/automation", json=body)
    assert r.status_code == 200, r.text
    return r.json()["settings"]


def _tier(session, name: str) -> Tier:
    return session.scalars(select(Tier).where(Tier.name == name)).one()


def _install(hub: Hub, on: tuple[str, ...], alias: str = "m", rev: str = REV,
             **fields) -> int:
    """The variant at `rev` in the library, with real files and a verified copy on each
    tier in `on`, as a download and copies leave it."""
    content = hub.commits[rev]
    with new_session() as session:
        art = Artifact(alias=alias, repo=REPO, format="gguf", quantization="Q4", revision=rev,
                       total_bytes=sum(len(b) for b in content.values()),
                       include=["m-Q4.gguf"], **fields)
        for path, data in content.items():
            art.files.append(ArtifactFile(path=path, size=len(data), sha256=sha(data),
                                          blob_id=hashlib.sha1(data).hexdigest()
                                          if path == "config.json" else None))
        session.add(art)
        session.flush()
        for name in on:
            tier = _tier(session, name)
            folder = copy_dir(tier, art)
            folder.mkdir(parents=True, exist_ok=True)
            for path, data in content.items():
                (folder / path).write_bytes(data)
            session.add(Copy(artifact=art, tier=tier, path=art.library_folder,
                             state=CopyState.verified, verified_at=utcnow()))
        session.commit()
        return art.id


def _check(client) -> None:
    assert client.post("/api/catalog/updates/check").status_code == 200


def _current(client) -> dict:
    return next(a for a in client.get("/api/catalog/artifacts").json()
                if a["alias"] == "m" and not a["superseded"])


def _copies(client) -> dict[str, dict[str, str]]:
    """label -> tier -> copy state, for every artifact that has a copy."""
    return {a["label"]: {c["tier"]: c["state"] for c in a["copies"]}
            for a in client.get("/api/catalog/artifacts").json() if a["copies"]}


def _jobs(client) -> list[tuple[str, str, str, str, str]]:
    return [(j["op"], j["artifact"], j["tier"], j["rule"], j["state"])
            for j in reversed(client.get("/api/jobs").json()["jobs"])]


def _served(root: Path, tier: str) -> bytes:
    return (root / tier / "hf" / "org" / "m-GGUF" / "m-Q4.gguf").read_bytes()


def _run(worker: Worker, times: int = 3) -> None:
    for _ in range(times):
        worker.tick()


# ------------------------------------------------------------------ the Update route
def test_update_replaces_the_older_revision_on_every_tier(env):
    client, worker, hub, root = env
    old = _install(hub, ("ssd", "flash", "archive"))
    hub.commit(REV2)
    _check(client)
    assert _current(client)["update"]["state"] == "available"

    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 201, r.text
    new = r.json()["artifact"]
    assert (new["revision"], new["superseded"]) == (REV2, False)
    assert new["update"]["state"] == "current"
    history = client.get(f"/api/catalog/artifacts/{old}/history").json()
    assert [row["revision"] for row in history] == [REV2, REV]
    assert history[0]["became_current"]
    assert history[1]["became_current"] is None  # installed before event tracking
    # Lands on the hottest ready tier holding the older revision (flash), not the default
    # download tier (fast), and not the serving tier first.
    assert (r.json()["job"]["op"], r.json()["job"]["tier"], r.json()["job"]["rule"]) == \
        ("download", "flash", "update")
    with new_session() as session:
        art = session.get(Artifact, new["id"])
        assert (art.update_approved, art.archive_approved) == (True, True)
        assert session.get(Artifact, old).superseded_by_id == art.id

    _run(worker)
    old_label = f"m@{REV[:8]}"
    copies = _copies(client)
    assert copies["m"] == {"ssd": "verified", "flash": "verified", "archive": "verified"}
    assert client.get(f"/api/catalog/artifacts/{new['id']}/history").json() == history
    assert old_label not in copies   # each older copy went when the new one verified there
    for tier in ("ssd", "flash", "archive"):
        assert _served(root, tier) == NEW
    assert not (root / "fast" / "hf").exists()   # no tier without the older revision
    rules = {(op, tier): rule for op, _, tier, rule, _ in _jobs(client)}
    assert rules[("copy", "ssd")] == "update-copy"
    assert rules[("copy", "archive")] in ("download", "update-copy")


def _respell(root: Path, artifact: int, tiers: tuple[str, ...], name: str, older: str) -> None:
    """The older revision spells `name` as `older`, in its lock and on each tier in `tiers`."""
    with new_session() as session:
        next(f for f in session.get(Artifact, artifact).files if f.path == name).path = older
        session.commit()
    for tier in tiers:
        folder = root / tier / "hf" / "org" / "m-GGUF"
        (folder / name).rename(folder / older)


@pytest.mark.parametrize("name, older", [("m-Q4.gguf", "M-q4.gguf"),
                                         ("config.json", "Config.json")])
def test_an_update_that_renames_a_file_only_in_case_keeps_it(env, name, older):
    """Issue 324: where the file system ignores case, the older spelling is the new file."""
    client, worker, hub, root = env
    tiers = ("ssd", "flash", "archive")
    old = _install(hub, tiers)
    _respell(root, old, tiers, name, older)
    hub.commit(REV2)
    _check(client)
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 201
    _run(worker)
    assert _copies(client) == {"m": dict.fromkeys(tiers, "verified")}
    for tier in tiers:
        folder = root / tier / "hf" / "org" / "m-GGUF"
        assert (folder / "m-Q4.gguf").read_bytes() == NEW
        assert (folder / "config.json").read_bytes() == CONFIG
        # One file each: a file system that tells the spellings apart has lost the older one.
        assert sorted(p.name.lower() for p in folder.iterdir()) == ["config.json", "m-q4.gguf"]


def test_update_lands_on_the_default_tier_without_a_ready_copy(env):
    client, _, hub, _ = env
    old = _install(hub, ("ssd",))
    hub.commit(REV2)
    _check(client)
    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 201, r.text
    assert r.json()["job"]["tier"] == "fast"   # the hottest ready tier


def test_a_retired_artifact_updates_on_the_archive_tier(env):
    client, worker, hub, root = env
    with new_session() as session:
        archive_id = _tier(session, "archive").id
    old = _install(hub, ("archive",), assigned_tier_id=archive_id)
    hub.commit(REV2)
    _check(client)
    assert _current(client)["update"]["state"] == "retired"
    _set(client, update="auto")
    worker.tick()   # the rule leaves a retired artifact alone
    assert _current(client)["revision"] == REV and _jobs(client) == []

    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 201, r.text
    assert r.json()["job"]["tier"] == "archive"
    assert r.json()["artifact"]["assigned_tier"] == "archive"
    _run(worker)
    assert _copies(client) == {"m": {"archive": "verified"}}
    assert _served(root, "archive") == NEW


def test_a_held_artifact_is_refused_with_the_held_payload(env):
    client, _, hub, _ = env
    old = _install(hub, ("flash",), held=True)
    hub.commit(REV2)
    _check(client)
    assert _current(client)["update"]["state"] == "held"
    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 409
    held = r.json()["detail"]["held"]
    assert held == {"alias": "m", "revision": REV, "requested": REV2,
                    "suggested_alias": f"m-{REV2[:8]}"}
    assert _current(client)["revision"] == REV and _jobs(client) == []


def test_nothing_to_apply_is_refused(env):
    client, _, hub, _ = env
    old = _install(hub, ("flash",))
    r = client.post(f"/api/catalog/artifacts/{old}/update")   # never checked
    assert r.status_code == 409 and "no update" in r.json()["detail"]
    _check(client)   # the same commit: current
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 409
    assert client.post("/api/catalog/artifacts/999/update").status_code == 404
    hub.commit(REV2)
    _check(client)
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 201
    # The older revision is superseded now: only the current artifact is updated.
    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 409 and "superseded" in r.json()["detail"]


def test_the_update_route_needs_the_admin_token(env, monkeypatch):
    client, _, hub, _ = env
    old = _install(hub, ("flash",))
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", "not-a-real-admin-token")
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 401


# ------------------------------------------------------------------ Download of another commit
def _download(client, **body):
    return client.post("/api/downloads", json={"repo": REPO, "variant": "Q4"} | body)


def test_a_download_of_another_commit_approves_the_update_copies(env):
    client, worker, hub, root = env
    _install(hub, ("ssd", "flash"))
    hub.commit(REV2)
    r = _download(client, tier_id=client.get("/api/downloads/options").json()[
        "default_tier_id"])
    assert r.status_code == 201, r.text
    with new_session() as session:
        assert session.get(Artifact, r.json()["artifact"]["id"]).update_approved is True
    _run(worker)
    copies = _copies(client)
    # Downloaded to fast; then copied to every tier with the older revision: ssd, flash and
    # (rule 9) the archive.
    assert copies["m"] == {"ssd": "verified", "fast": "verified", "flash": "verified",
                           "archive": "verified"}
    assert f"m@{REV[:8]}" not in copies
    assert _served(root, "ssd") == NEW


def test_a_new_entry_does_not_approve_update_copies(env):
    client, _, _, _ = env
    r = _download(client)
    assert r.status_code == 201, r.text
    with new_session() as session:
        assert not session.get(Artifact, r.json()["artifact"]["id"]).update_approved


# ------------------------------------------------------------------ rule 12 and the in-use guard
# A workload names the alias, so it follows an update; the older revision is in use only while
# it is loaded. One that only the front door has loaded does not hold back the user's own
# update (test_release_loaded.py), so here an engine beside the front door has it.
CHAT = ("chat", "m", None)
OLD_LOADED = (("m", REV),)


@pytest.fixture
def door(env, monkeypatch) -> FrontDoor:
    return FrontDoor(monkeypatch, env[1])


def _job(client, op: str, tier: str) -> dict:
    return next(j for j in client.get("/api/jobs").json()["jobs"]
                if (j["op"], j["tier"]) == (op, tier))


def test_every_replacement_waits_while_the_older_revision_is_in_use(env):
    client, worker, hub, root = env
    old = _install(hub, ("ssd", "flash"))
    load_elsewhere(old)
    hub.commit(REV2)
    _check(client)
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 201
    _run(worker)
    job = _job(client, "download", "flash")   # the download replaces it in place too
    assert job["state"] == "queued" and "in use" in job["detail"]
    assert _served(root, "flash") == OLD

    unload_elsewhere()
    # In use again while the download runs.
    hub.on_fetch = lambda: load_elsewhere(old)
    _run(worker)
    assert _job(client, "download", "flash")["state"] == "done"
    job = _job(client, "copy", "ssd")
    assert (job["rule"], job["state"]) == ("update-copy", "queued")
    assert "in use" in job["detail"]
    assert _served(root, "ssd") == OLD   # the engine keeps reading the older files

    hub.on_fetch = None
    unload_elsewhere()
    _run(worker)
    assert _copies(client)["m"]["ssd"] == "verified"
    assert _served(root, "ssd") == NEW
    assert f"m@{REV[:8]}" not in _copies(client)


def test_a_load_only_the_front_door_has_does_not_hold_back_the_users_update(env, door):
    client, worker, hub, root = env
    old = _install(hub, ("ssd", "flash"))
    door.report(CHAT, loaded=OLD_LOADED)
    hub.commit(REV2)
    _check(client)
    assert client.post(f"/api/catalog/artifacts/{old}/update").status_code == 201
    _run(worker)   # no engine reads the ready tier
    assert _job(client, "download", "flash")["state"] == "done"
    assert _served(root, "flash") == NEW


def test_cancelling_an_update_copy_withdraws_the_approval(env):
    client, worker, hub, _ = env
    old = _install(hub, ("ssd", "flash"))
    hub.commit(REV2)
    _check(client)
    new = client.post(f"/api/catalog/artifacts/{old}/update").json()["artifact"]["id"]
    # In use: its copy waits, so it can be cancelled.
    hub.on_fetch = lambda: load_elsewhere(old)
    _run(worker)
    job = _job(client, "copy", "ssd")
    assert (job["rule"], job["state"]) == ("update-copy", "queued")
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    with new_session() as session:
        assert not session.get(Artifact, new).update_approved
    unload_elsewhere()
    _run(worker)
    assert [j for j in _jobs(client) if j[3] == "update-copy" and j[4] == "queued"] == []
    assert _copies(client)[f"m@{REV[:8]}"] == {"ssd": "verified"}   # the older one stays


# ------------------------------------------------------------------ rule 11
LOCAL_NOON = dt.datetime(2026, 12, 13, 12, 0)
LOCAL_NIGHT = dt.datetime(2026, 12, 13, 2, 30)


def _rule(hub: Hub, clock: dt.datetime | None = None) -> list[TransferJob]:
    with new_session() as session:
        out = apply_update.run(session, hub, clock=clock)
        return [(j.op, j.rule, j.state.value) for j in out]


def test_the_automatic_rule_updates_only_inside_the_window(env):
    client, _, hub, _ = env
    _install(hub, ("flash",))
    hub.commit(REV2)
    _check(client)
    _set(client, update="auto", window_start="01:00", window_end="05:00")
    assert _rule(hub, LOCAL_NOON) == []
    assert _current(client)["revision"] == REV
    assert _rule(hub, LOCAL_NIGHT) == [("download", "update", "queued")]
    cur = _current(client)
    assert cur["revision"] == REV2
    with new_session() as session:
        assert session.get(Artifact, cur["id"]).update_approved is True
    assert _rule(hub, LOCAL_NIGHT) == []   # no second download of the alias
    history = client.get(f"/api/catalog/artifacts/{cur['id']}/history").json()
    assert [row["revision"] for row in history] == [REV2, REV]
    assert history[0]["became_current"]


def test_update_copies_of_an_automatic_update_wait_for_the_window():
    auto = Automation(update="auto", window_start="01:00", window_end="05:00")
    assert auto.decide("update-copy", LOCAL_NOON) == "hold"
    assert auto.decide("update-copy", LOCAL_NIGHT) == "queue"
    assert auto.decide("update", LOCAL_NOON) == "hold"
    # Not automatic: the update was a click or an approval, and its copies start at once.
    clicked = Automation(update="propose", window_start="01:00", window_end="05:00")
    assert clicked.decide("update-copy", LOCAL_NOON) == "queue"
    assert clicked.decide("update", LOCAL_NOON) == "propose"


def test_the_default_rule_applies_updates_on_a_worker_pass(env):
    client, worker, hub, root = env
    _install(hub, ("ssd", "flash"))
    _set(client, update="auto")
    hub.commit(REV2)
    _run(worker)   # checks (never checked: due), applies, downloads, copies
    assert _current(client)["revision"] == REV2
    assert _copies(client)["m"] == {"ssd": "verified", "flash": "verified",
                                    "archive": "verified"}
    assert _served(root, "ssd") == NEW


def test_propose_leaves_a_proposal_that_moves_no_alias(env):
    client, worker, hub, root = env
    old = _install(hub, ("flash",))
    hub.commit(REV2)
    _check(client)
    _set(client, update="propose")
    assert _rule(hub) == [("download", "update", "proposed")]
    assert _rule(hub) == []   # not proposed twice
    cur = _current(client)
    assert (cur["id"], cur["revision"]) == (old, REV)   # the alias has not moved
    assert _jobs(client) == [("download", "m", "flash", "update", "proposed")]
    assert client.get(f"/api/catalog/artifacts/{old}/history").json() == [
        {"revision": REV, "became_current": None}
    ]
    worker.tick()   # reconcile leaves the proposal alone
    assert _jobs(client) == [("download", "m", "flash", "update", "proposed")]
    assert _copies(client) == {"m": {"flash": "verified"}}

    job = client.get("/api/jobs").json()["jobs"][0]
    r = client.post(f"/api/jobs/{job['id']}/approve")
    assert r.status_code == 200, r.text
    assert (r.json()["state"], r.json()["artifact"]) == ("queued", "m")
    cur = _current(client)
    assert cur["revision"] == REV2 and cur["id"] != old
    with new_session() as session:
        assert session.get(Artifact, cur["id"]).update_approved is True
    _run(worker)
    assert _copies(client)["m"] == {"flash": "verified", "archive": "verified"}
    assert _served(root, "flash") == NEW


def test_a_dismissed_update_is_quiet_for_dismiss_days(env):
    client, _, hub, _ = env
    old = _install(hub, ("flash",))
    hub.commit(REV2)
    _check(client)
    _set(client, update="propose", dismiss_days=7)
    _rule(hub)
    job = client.get("/api/jobs").json()["jobs"][0]
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["state"] == "cancelled"
    with new_session() as session:   # dismissing touches nothing but the proposal
        art = session.get(Artifact, old)
        assert (art.superseded, art.archive_approved) == (False, None)
    assert _rule(hub) == []
    # Switched to automatic, it is still quiet for that commit.
    _set(client, update="auto")
    assert _rule(hub) == []
    with new_session() as session:
        row = session.get(TransferJob, job["id"])
        row.finished = utcnow() - dt.timedelta(days=8)
        session.commit()
    assert _rule(hub) == [("download", "update", "queued")]


def test_a_failed_update_is_not_raised_again_while_its_job_exists(env):
    client, _, hub, _ = env
    old = _install(hub, ("flash",))
    hub.commit(REV2)
    _check(client)
    _set(client, update="propose")
    _rule(hub)
    with new_session() as session:
        job = session.scalars(select(TransferJob)).one()
        job.state = JobState.failed
        session.commit()
    assert _rule(hub) == []
    assert _current(client)["id"] == old


def test_a_proposal_is_withdrawn_when_the_rule_is_switched_off(env):
    client, _, hub, _ = env
    _install(hub, ("flash",))
    hub.commit(REV2)
    _check(client)
    _set(client, update="propose")
    _rule(hub)
    _set(client, update="off")
    _rule(hub)
    assert _jobs(client) == [("download", "m", "flash", "update", "cancelled")]


def test_the_rule_leaves_held_and_busy_artifacts_alone(env):
    client, _, hub, _ = env
    held = _install(hub, ("flash",), held=True)
    hub.commit(REV2)
    _check(client)
    _set(client, update="auto")
    assert _rule(hub) == []
    with new_session() as session:   # unheld, but another download of the alias is open
        art = session.get(Artifact, held)
        art.held, art.update_state = False, "available"
        session.add(TransferJob(op="download", artifact=art, tier=_tier(session, "fast"),
                                rule="download", reason="r", state=JobState.queued))
        session.commit()
    assert _rule(hub) == []


# ------------------------------------------------------------------ settings
def test_update_is_a_switched_housekeeping_rule():
    assert "update" in RULES and "update" in HOUSEKEEPING
    assert "update" in Automation().enabled()   # it starts automatic
    assert "update" not in Automation(update="off").enabled()


def test_the_update_rule_round_trips_and_old_settings_load(env):
    client, _, _, _ = env
    assert _set(client, update="propose")["update"] == "propose"
    assert client.get("/api/automation").json()["settings"]["update"] == "propose"
    with new_session() as session:   # a blob saved before the update rule existed
        session.get(Setting, "automation").value = {"demand": "auto", "idle": "off",
                                                    "pressure": "propose",
                                                    "archive": "propose"}
        session.commit()
    got = client.get("/api/automation").json()["settings"]
    assert (got["demand"], got["update"]) == ("auto", "auto")


def test_an_older_database_gets_the_job_revision_column(env, tmp_path):
    from sqlalchemy import inspect, text

    client, _, _, _ = env
    with new_session() as session:
        session.execute(text("ALTER TABLE transfer_job DROP COLUMN revision"))
        session.commit()
    TestClient(create_app(client.app.state.settings))
    with new_session() as session:
        have = {c["name"] for c in inspect(session.get_bind()).get_columns("transfer_job")}
        assert "revision" in have


def test_an_update_keeps_an_imported_include_filter(env):
    client, _, hub, _ = env
    old = _install(hub, ("flash",))
    with new_session() as session:   # as a registry import with a pattern include leaves it
        art = session.get(Artifact, old)
        art.include = ["*.gguf"]
        for f in [f for f in art.files if f.path == "config.json"]:
            art.files.remove(f)
        art.total_bytes = len(OLD)
        session.commit()
    hub.commit(REV2)
    _check(client)
    r = client.post(f"/api/catalog/artifacts/{old}/update")
    assert r.status_code == 201, r.text
    with new_session() as session:
        new = session.get(Artifact, r.json()["artifact"]["id"])
        assert ([f.path for f in new.files], new.include) == (["m-Q4.gguf"], ["*.gguf"])
        assert new.total_bytes == len(NEW)


def test_a_rate_limited_automatic_update_waits_out_the_rest_then_applies(env, monkeypatch):
    """Issue 155 review: applying an update reads the source; a 429 there does not wait in
    the pass, rests the source, records nothing as failed, and the update applies after."""
    from modelharbor.agent import local
    from modelharbor.sources.base import SourceRateLimited, waits_on_rate_limit

    client, worker, hub, _ = env
    _install(hub, ("flash",))
    hub.commit(REV2)
    _check(client)
    _set(client, update="auto")
    clock = [1000.0]
    monkeypatch.setattr(local.time, "monotonic", lambda: clock[0])
    reads: list[bool] = []
    real = hub.repo_detail

    def limited(repo, revision, memory_budget_gb):
        reads.append(waits_on_rate_limit())
        raise SourceRateLimited("the source answered 429", 60)

    hub.repo_detail = limited
    jobs_looked_for: list[bool] = []
    next_job = worker.agent.next_job
    monkeypatch.setattr(worker.agent, "next_job",
                        lambda session: jobs_looked_for.append(True) or next_job(session))
    worker.tick()
    assert reads == [False] and worker.source_resting() and jobs_looked_for
    cur = _current(client)
    assert cur["revision"] == REV and cur["update"]["state"] == "available"
    assert _jobs(client) == []
    worker.tick()   # resting: the source is not read again
    assert reads == [False]
    clock[0] += 61
    hub.repo_detail = real
    worker.tick()
    assert _current(client)["revision"] == REV2


def test_a_rate_limited_update_check_records_nothing_and_resumes_after_the_rest(
        env, monkeypatch):
    """Issue 155: the worker's update check reads without waiting. A 429 records nothing
    for that artifact, rests the source and ends the check for the pass; artifacts checked
    before it keep their results, and it is checked after the rest."""
    from modelharbor.agent import local
    from modelharbor.sources.base import SourceRateLimited, waits_on_rate_limit

    client, worker, hub, _ = env
    first = _install(hub, ("flash",))
    second = _install(hub, ("flash",), alias="other")
    with new_session() as session:
        session.get(Artifact, second).repo = "org/other-GGUF"
        session.commit()
        before = session.get(Artifact, second).update_state
    hub.commit(REV2)
    clock = [1000.0]
    monkeypatch.setattr(local.time, "monotonic", lambda: clock[0])
    reads: list[tuple[str, bool]] = []
    real = hub.repo_detail

    def limited(repo, revision, memory_budget_gb):
        reads.append((repo, waits_on_rate_limit()))
        if repo == "org/other-GGUF":
            raise SourceRateLimited("the source answered 429", 60)
        return real(repo, revision, memory_budget_gb)

    hub.repo_detail = limited
    jobs_looked_for: list[bool] = []
    next_job = worker.agent.next_job
    monkeypatch.setattr(worker.agent, "next_job",
                        lambda session: jobs_looked_for.append(True) or next_job(session))
    worker.tick()
    assert reads[:2] == [(REPO, False), ("org/other-GGUF", False)]
    assert worker.source_resting() and jobs_looked_for
    with new_session() as session:
        a, b = session.get(Artifact, first), session.get(Artifact, second)
        assert a.update_checked_at is not None and a.update_state == "available"
        assert (b.update_checked_at, b.update_state, b.update_error) == (None, before, None)
    n = len(reads)
    worker.tick()   # resting: no check
    assert len(reads) == n
    clock[0] += 61
    hub.repo_detail = real
    worker.tick()
    with new_session() as session:
        assert session.get(Artifact, second).update_checked_at is not None
