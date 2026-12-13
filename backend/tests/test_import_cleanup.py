"""An import that does not end with a copy leaves no registry entry it wrote (issue 113);
a failed import can be dismissed, after which Remove model is allowed (issue 103); and no
new registry entry gets a library folder that differs from another's only in case
(issue 120)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from test_downloads import REV, REV2, _artifact, _copies, _start, _tier_id
from test_import import Q4, REPO, _found, _import, _make, _one, _put, _state
from test_remove import _remove

from modelharbor.agent import executor
from modelharbor.agent.transfer import TransferError
from modelharbor.catalog.folders import case_clash, folder_key
from modelharbor.catalog.models import Artifact, FoundModel, JobState, TransferJob
from modelharbor.db import new_session
from modelharbor.tiers import jobs as jobq


@pytest.fixture
def env(tmp_path):
    return _make(tmp_path)


def _labels(client) -> list[str]:
    return sorted(a["label"] for a in client.get("/api/catalog/artifacts").json())


def _job_ids(client) -> set[int]:
    return {j["id"] for j in client.get("/api/jobs").json()["jobs"]}


def _refuse(monkeypatch, reason: str = "m-Q4.gguf resolves outside the tier root") -> None:
    """The agent refuses every import, as it does a link out of the tier root."""
    def refuse(*args, **kwargs):
        raise TransferError(reason)
    monkeypatch.setattr(executor, "import_verified", refuse)


def _one_found(client, found_id: int) -> dict:
    return next(x for x in _found(client) if x["id"] == found_id)


# ------------------------------------------------------------------ issue 113
def test_a_refused_local_import_leaves_no_entry_and_the_name_is_free(env, monkeypatch):
    client, worker, _, root = env
    _put(root, "flash", "me/tuned", {"tuned-Q4.gguf": b"t" * 64})
    f = _one(client, worker)
    _refuse(monkeypatch)
    r = _import(client, f["id"], local=True, name="tuned")
    assert r.status_code == 201, r.text
    job = r.json()["job"]["id"]
    worker.tick()
    assert _labels(client) == [] and job not in _job_ids(client)
    after = _one_found(client, f["id"])
    assert (after["state"], after["artifact_id"]) == ("new", None)
    assert after["import_error"] == "m-Q4.gguf resolves outside the tier root"

    monkeypatch.undo()   # the same name imports once the files can be read
    r = _import(client, f["id"], local=True, name="tuned")
    assert r.status_code == 201, r.text
    assert _one_found(client, f["id"])["import_error"] is None
    worker.tick()
    assert _copies(client, "tuned-q4") == {"flash": "verified"}


def test_a_failed_matched_import_leaves_no_entry(env, monkeypatch):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    _refuse(monkeypatch, "cannot read m-Q4.gguf")
    assert _import(client, f["id"], alias="mine").status_code == 201
    worker.tick()
    assert _labels(client) == []
    assert _one_found(client, f["id"])["import_error"] == "cannot read m-Q4.gguf"
    monkeypatch.undo()
    assert _import(client, f["id"], alias="mine").status_code == 201


def test_a_hash_mismatch_drops_the_entry_and_keeps_the_hashes_for_the_search(env):
    """The search for the files' commit reads the found model, not the entry: the entry the
    failed import wrote goes, and the import after the search writes the right one."""
    client, worker, hub, root = env
    old = Q4 | {"m-Q4.gguf": b"s" * len(Q4["m-Q4.gguf"])}
    hub.history, hub.at = [REV, REV2], {REV2: hub.content | old}
    _put(root, "flash", REPO, old)
    f = _one(client, worker)
    assert _import(client, f["id"]).status_code == 201
    worker.tick()   # fails on the mismatch, then the worker searches
    assert _labels(client) == []
    after = _one_found(client, f["id"])
    assert "sha256 mismatch for m-Q4.gguf" in after["import_error"]
    assert after["hash_check"]["state"] in ("searching", "found")
    worker.tick()
    assert _one_found(client, f["id"])["match"]["revision"] == REV2
    r = _import(client, f["id"])
    assert r.status_code == 201 and r.json()["artifact"]["revision"] == REV2
    worker.tick()
    assert _labels(client) == ["m-gguf-q4"]
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}


def test_cancelling_a_queued_import_drops_the_entry_it_wrote(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    job = _import(client, f["id"]).json()["job"]["id"]
    r = client.post(f"/api/jobs/{job}/cancel")
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["state"]) == (job, "cancelled")
    assert _labels(client) == [] and job not in _job_ids(client)
    assert _state(client, f["id"]) == "new"
    assert _one_found(client, f["id"])["import_error"] is None   # the user's own cancel


def test_an_entry_that_was_in_the_registry_before_is_never_dropped(env, monkeypatch):
    client, worker, _, root = env
    entry = _start(client, alias="chat-small").json()
    client.post(f"/api/jobs/{entry['job']['id']}/cancel")
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    _refuse(monkeypatch)
    job = _import(client, f["id"]).json()["job"]["id"]
    worker.tick()
    assert _labels(client) == ["chat-small"] and job in _job_ids(client)


def test_an_entry_something_else_points_to_is_kept(env, monkeypatch):
    """A newer commit moved the alias, so the older revision points to the new row: it
    stays when the import fails."""
    client, worker, hub, root = env
    _start(client)
    client.post(f"/api/jobs/{client.get('/api/jobs').json()['jobs'][0]['id']}/cancel")
    new = Q4 | {"m-Q4.gguf": b"n" * 1000}
    hub.history, hub.at, hub.revision = [REV2, REV], {REV: dict(hub.content)}, REV2
    hub.content = hub.content | new
    _put(root, "flash", f"hf/{REPO}", new)
    f = _one(client, worker)
    _refuse(monkeypatch)
    assert _import(client, f["id"]).status_code == 201
    worker.tick()
    assert _labels(client) == ["m-gguf-q4", f"m-gguf-q4@{REV[:8]}"]


def test_an_import_interrupted_by_a_stop_drops_the_entry(env):
    client, worker, _, root = env
    _put(root, "flash", f"hf/{REPO}", Q4)
    f = _one(client, worker)
    job_id = _import(client, f["id"]).json()["job"]["id"]
    with new_session() as session:
        session.get(TransferJob, job_id).state = JobState.running
        session.commit()
        assert jobq.fail_interrupted(session) == 1
    assert _labels(client) == [] and _state(client, f["id"]) == "new"
    assert "interrupted" in _one_found(client, f["id"])["import_error"]


def test_a_failed_import_of_a_restored_local_artifact_can_be_tried_again(env, monkeypatch):
    """Not an entry this import wrote, so it stays; the next import of the same files
    under the same name goes to it rather than answering that the name is taken."""
    client, worker, _, root = env
    _put(root, "flash", "me/tuned", {"tuned-Q4.gguf": b"t" * 64})
    f = _one(client, worker)
    assert _import(client, f["id"], local=True, name="tuned").status_code == 201
    _refuse(monkeypatch)
    with new_session() as session:   # as if the import had restored a removed entry
        art_id = session.scalars(select(Artifact)).one().id
        session.scalars(select(TransferJob)).one().wrote_entry = False
        session.commit()
    worker.tick()
    assert _labels(client) == ["tuned-q4"]
    with new_session() as session:
        assert session.get(FoundModel, f["id"]).artifact_id == art_id
    monkeypatch.undo()
    r = _import(client, f["id"], local=True, name="tuned")
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["id"] == art_id


# ------------------------------------------------------------------ issue 103
def test_a_failed_import_can_be_cancelled_and_the_model_then_removed(env, monkeypatch):
    client, worker, _, root = env
    _start(client, alias="chat-small")
    worker.tick()   # downloaded to the default tier
    assert _copies(client, "chat-small")["flash"] == "verified"
    _put(root, "ssd", "elsewhere/m-GGUF", Q4)
    worker.tick()
    r = client.post("/api/scans", json={"tier_id": _tier_id(client, "ssd")})
    assert r.status_code == 201
    worker.tick()
    f = _found(client, state="new")[0]
    client.post(f"/api/found/{f['id']}/match", json={"repo": REPO})
    _refuse(monkeypatch, "sha256 mismatch for m-Q4.gguf")
    job = _import(client, f["id"]).json()["job"]["id"]
    worker.tick()
    failed = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job)
    assert failed["state"] == "failed"

    refused = _remove(client, "chat-small")
    assert refused.status_code == 409
    assert "an import of chat-small to ssd is failed: cancel it first" in refused.text
    assert client.post(f"/api/jobs/{job}/retry").status_code == 409
    r = client.post(f"/api/jobs/{job}/cancel")
    assert r.status_code == 200 and r.json()["state"] == "cancelled", r.text
    assert _labels(client) == ["chat-small"]          # it was there before the import
    assert _remove(client, "chat-small").status_code == 200


# ------------------------------------------------------------------ issue 120
@pytest.mark.parametrize(("folder", "others", "clash"), [
    ("hf/local/LOOSE-LOCAL", ["hf/local/loose-local"], "hf/local/loose-local"),
    ("hf/local/loose-local", ["hf/local/loose-local"], None),          # the same folder
    ("hf/org/m-GGUF", ["hf/org/m-GGUF", "hf/Org/M-gguf"], "hf/Org/M-gguf"),
    ("hf/org/a", ["hf/org/b", "hf/org/a@12345678"], None),
    ("hf/local/Straße", ["hf/local/STRASSE"], "hf/local/STRASSE"),  # casefold
    ("hf/local/café", ["hf/local/CAFÉ"], "hf/local/CAFÉ"),  # NFC vs NFD
    ("hf/local/x", [], None),
])
def test_case_clash(folder, others, clash):
    assert case_clash(folder, others) == clash


def test_folder_key_ignores_case_and_normalization():
    assert folder_key("hf/A/BÉ") == folder_key("hf/a/bé")


def test_a_local_import_whose_folder_differs_only_in_case_is_refused(env):
    client, worker, _, root = env
    _put(root, "flash", "one", {"mystery-Q4.gguf": b"m" * 64})
    f = _one(client, worker)
    assert _import(client, f["id"], local=True, name="loose-local",
                   alias="local-mystery").status_code == 201
    worker.tick()
    _put(root, "flash", "two", {"other-Q6.gguf": b"o" * 64})
    client.post("/api/scans", json={"tier_id": _tier_id(client, "flash")})
    worker.tick()
    g = next(x for x in _found(client, state="new"))
    r = _import(client, g["id"], local=True, name="LOOSE-LOCAL")
    assert r.status_code == 409
    assert "hf/local/loose-local" in r.json()["detail"]
    assert "local-mystery" in r.json()["detail"]
    assert _labels(client) == ["local-mystery"] and _state(client, g["id"]) == "new"
    assert _import(client, g["id"], local=True, name="loose-local-2").status_code == 201


def test_a_download_whose_folder_differs_only_in_case_is_refused(env):
    client, _, hub, _ = env
    hub.known.add("ORG/m-gguf")
    assert _start(client, alias="first").status_code == 201
    r = _start(client, repo="ORG/m-gguf", alias="second")
    assert r.status_code == 409 and "hf/org/m-GGUF" in r.json()["detail"], r.text
    # Another variant of the same repository shares the folder exactly: allowed.
    assert _start(client, variant="Q8", alias="third").status_code == 201
    assert _artifact(client, "third")["repo"] == REPO


def test_a_registry_import_skips_an_alias_whose_folder_differs_only_in_case(env, tmp_path):
    from modelharbor.catalog.importer import import_registry

    client, _, _, _ = env
    assert _start(client, alias="first").status_code == 201
    repo = tmp_path / "provisioning"
    (repo / "storage").mkdir(parents=True)
    (repo / "storage" / "models.yml").write_text(
        "models:\n"
        "  shouty:\n    repo: ORG/M-GGUF\n    format: gguf\n    draft: first\n"
        "  fine:\n    repo: org/other\n    format: gguf\n", encoding="utf-8")
    with new_session() as session:
        report = import_registry(session, repo)
    assert report.created == ["fine"]
    assert len(report.skipped) == 1 and report.skipped[0].startswith("shouty: ")
    assert "hf/org/m-GGUF" in report.skipped[0]
    assert _labels(client) == ["fine", "first"]
