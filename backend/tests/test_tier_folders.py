"""Tier folders (docs/host-agent.md, "Tier paths: the tier names a folder, each agent names
its root"): the service stores a folder, each machine names the tier's root, the model
folder is root + folder; the upgrade splits old absolute roots; protocol 5."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from databases import forget_version
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _artifact,
    _assign,
    _auth,
    _host,
    _markers,
    _reported,
    _tier_id,
    _tiers,
    world,
)

from modelharbor.agent import mounts, runner
from modelharbor.agent.cli import cmd_init_tier
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.config import AgentConfig, TierPath, load_config
from modelharbor.agent.local import LocalAgent
from modelharbor.agent.runner import Agent as HostAgent
from modelharbor.agent.spec import MARKER_FILE
from modelharbor.app import create_app
from modelharbor.catalog.models import Tier
from modelharbor.db import new_session
from modelharbor.tiers import roots, upgrade
from modelharbor.tiers.paths import FolderError, join_root, normal_folder, split_root


# ------------------------------------------------------------------ the split rule
@pytest.mark.parametrize("old,root,folder", [
    ("/Users/x/AI/models", "/Users/x/AI", "models"),
    ("/Users/x/AI/models/", "/Users/x/AI", "models"),
    ("/models", "/", "models"),                       # one part below /
    ("/", "/", ""),                                   # nothing to split off
    ("\\\\nas.example.lan\\models-flash\\models", "\\\\nas.example.lan\\models-flash",
     "models"),
    ("//nas.example.lan/models-flash/models", "\\\\nas.example.lan\\models-flash", "models"),
    ("\\\\nas.example.lan\\models-flash", "\\\\nas.example.lan\\models-flash", ""),  # bare share
    ("\\\\nas.example.lan\\models-flash\\", "\\\\nas.example.lan\\models-flash", ""),
    ("M:\\", "M:\\", ""),                             # bare drive
    ("M:", "M:\\", ""),
    ("C:\\models", "C:\\", "models"),
    ("C:\\models\\", "C:\\", "models"),
    ("D:\\AI\\tiers\\flash", "D:\\AI\\tiers", "flash"),
    ("data/tiers/ssd", "data/tiers", "ssd"),          # relative
    ("models", ".", "models"),
    ("", None, "models"),                             # nothing to keep
])
def test_an_old_root_is_split_into_root_and_folder(old, root, folder):
    assert split_root(old) == (root, folder)
    if root is not None:   # the model folder is the old root, so nothing moves on disk
        rebuilt = join_root(root, folder).replace("/", "\\").rstrip("\\").removeprefix(".\\")
        assert rebuilt.lower() == old.replace("/", "\\").rstrip("\\").lower()


def test_a_folder_is_relative_and_plain():
    assert normal_folder(" models ") == "models"
    assert normal_folder("a\\b/c") == "a/b/c"
    assert normal_folder("") == ""
    for bad in ("/models", "C:\\models", "\\\\host\\share", "../x", "a/../b", "a//b", "./a",
                "a/"):
        with pytest.raises(FolderError):
            normal_folder(bad)


# ------------------------------------------------------------------ the upgrade
OLD = {   # tier name -> its root before tier folders
    "posix": "/Users/x/AI/models",
    "share": "\\\\nas.example.lan\\models-flash\\models",
    "bare-share": "\\\\nas.example.lan\\models-archive",
    "drive": "M:\\",
    "one-part": "/models",
    "empty": "",
}


def test_the_upgrade_splits_old_roots_once_through_the_start_up_steps(settings, tmp_path):
    """A database from before tier folders: no `folder` or `local_root` column, and an
    absolute root on each tier. Starting adds the columns (migrations/versions) and
    splits each root (upgrade.tier_folders); a second start changes nothing."""
    local = tmp_path / "svc" / "models"
    local.mkdir(parents=True)
    settings.tiers = []
    client = TestClient(create_app(settings))
    with new_session() as session:
        for level, name in enumerate([*OLD, "local"], start=1):
            session.add(Tier(name=name, level=level, role="ready", host="h", folder=None,
                             root=str(local) if name == "local" else OLD[name],
                             local_agent=name == "local"))
        session.commit()
        session.execute(text("ALTER TABLE tier DROP COLUMN folder"))
        session.execute(text("ALTER TABLE tier DROP COLUMN local_root"))
        forget_version(session)
        session.commit()

    client = TestClient(create_app(settings))      # the service starts again: upgraded
    with new_session() as session:
        tiers = {t.name: t for t in session.scalars(select(Tier))}
        got = {n: (t.local_root, t.folder, t.root) for n, t in tiers.items()}
    assert got == {
        "posix": ("/Users/x/AI", "models", ""),
        "share": ("\\\\nas.example.lan\\models-flash", "models", ""),
        "bare-share": ("\\\\nas.example.lan\\models-archive", "", ""),
        "drive": ("M:\\", "", ""),
        "one-part": ("/", "models", ""),
        "empty": (None, "models", ""),
        "local": (str(local.parent), "models", ""),
    }
    # The local agent opens the same folder as before: nothing moves on disk.
    assert roots.local_folder(tiers["local"], settings) == local
    assert roots.local_path(tiers["posix"], None) == "/Users/x/AI/models"
    assert roots.local_path(tiers["drive"], None) == "M:\\"
    out = {t["name"]: t for t in client.get("/api/tiers").json()}
    assert out["local"]["folder"] == "models"
    assert out["local"]["local_root"] == str(local.parent)
    assert out["local"]["local_root_from"] == "database"
    assert out["empty"]["local_root"] is None and "root" not in out["empty"]

    TestClient(create_app(settings))               # and again: nothing changes
    with new_session() as session:
        again = {t.name: (t.local_root, t.folder, t.root) for t in session.scalars(select(Tier))}
        assert again == got
        assert upgrade.tier_folders(session) == 0


def test_local_roots_in_harbor_yml_override_the_kept_root(settings, tmp_path):
    client = TestClient(create_app(settings))           # seeded from roots "/x" and "/y"
    elsewhere = tmp_path / "mounted"
    settings.local_roots["mac-ssd"] = str(elsewhere)
    out = {t["name"]: t for t in client.get("/api/tiers").json()}
    assert (out["mac-ssd"]["folder"], out["mac-ssd"]["local_root"],
            out["mac-ssd"]["local_root_from"]) == ("x", str(elsewhere), "harbor.yml")
    assert out["mac-ssd"]["local_path"] == join_root(str(elsewhere), "x")
    assert (out["nas-flash"]["local_root"], out["nas-flash"]["local_root_from"]) == (
        "/", "database")


# ------------------------------------------------------------------ the tiers API
def test_the_tiers_api_takes_a_folder_and_refuses_an_absolute_root(client):
    r = client.post("/api/tiers", json={"name": "cold", "level": 5, "root": "/srv/models"})
    assert r.status_code == 422 and "no absolute path" in r.text
    r = client.post("/api/tiers", json={"name": "cold", "level": 5, "folder": "/srv/models"})
    assert r.status_code == 422 and "relative" in r.text
    r = client.post("/api/tiers", json={"name": "cold", "level": 5})
    assert r.status_code == 201 and r.json()["folder"] == "models"
    assert r.json()["local_root"] is None
    assert r.json()["folder_waiting"] == "waiting for an agent that reports a folder"
    r = client.patch(f"/api/tiers/{r.json()['id']}", json={"folder": "weights/gguf"})
    assert r.status_code == 200 and r.json()["folder"] == "weights/gguf"
    r = client.patch(f"/api/tiers/{r.json()['id']}", json={"root": "/x"})
    assert r.status_code == 422


def test_a_folder_changes_only_while_the_tier_holds_no_copies(world):  # noqa: F811
    client, _, roots_ = world
    _artifact(roots_, on="flash")
    r = client.patch(f"/api/tiers/{_tier_id(client, 'flash')}", json={"folder": "other"})
    assert r.status_code == 409 and "holds 1 copies" in r.json()["detail"]


# ------------------------------------------------------------------ the local agent
def test_the_local_agent_opens_root_plus_folder_and_waits_without_a_root(world, tmp_path):  # noqa: F811
    client, settings, roots_ = world
    ssd = _tier_id(client, "ssd")
    with new_session() as session:   # as if seeded with no root at all
        session.get(Tier, ssd).local_root = None
        session.commit()
    client.patch(f"/api/tiers/{ssd}", json={"local_agent": True})
    client.patch(f"/api/tiers/{_tier_id(client, 'flash')}", json={"local_agent": True})
    settings.local_roots["flash"] = str(roots_["flash"].parent)
    _assign(client, _artifact(roots_, on="flash"), "ssd")
    why = client.get("/api/jobs").json()["jobs"][0]["waits_for"]
    assert why == ("waiting: no agent reads flash and writes ssd: the local agent has no "
                   "root for ssd on this machine: add ssd to `local_roots` in harbor.yml")
    t = _tiers(client)["ssd"]
    assert t["has_agent"] is False and "local_roots" in t["access_error"]
    assert t["folder_waiting"] == "waiting for an agent that reports a folder"
    local = {r["tier"]: r for r in client.get("/api/agents").json()["local"]["tiers"]}
    assert "local_roots" in local["ssd"]["error"]
    assert client.post(f"/api/tiers/{ssd}/marker").status_code == 409

    # Given a root, it opens root + folder: the marker, the probe and the copy go there.
    ssd_root = tmp_path / "svc-ssd"
    ssd_root.mkdir()
    settings.local_roots["ssd"] = str(ssd_root)
    assert _tiers(client)["ssd"]["folder_waiting"] is None
    agent = LocalAgent(settings=settings)
    with new_session() as session:
        assert sorted(agent.check_access(session, force=True)) == ["flash", "ssd"]
        while (claimed := agent.next_job(session)) is not None:
            agent.run_claimed(session, *claimed)
    model = ssd_root / "models"
    assert (model / MARKER_FILE).is_file()
    assert (model / "hf/org/m/model.safetensors").is_file()
    assert sorted(p.name for p in ssd_root.iterdir()) == ["models"]   # nothing beside it
    rows = {r["name"]: r for r in _tiers(client)["ssd"]["agents"]}
    assert rows["local agent"]["root"] == str(ssd_root)
    assert rows["local agent"]["path"] == join_root(str(ssd_root), "models")


# ------------------------------------------------------------------ host agents
def test_a_host_agent_reports_root_folder_and_model_folder(world):  # noqa: F811
    client, _, roots_ = world
    _, token = _add_agent(client)
    _markers(client, token, roots_)
    agent = _host(client, token, roots_)
    out = agent.hello()
    assert out["folders"] == {"ssd": "models", "flash": "models"}
    assert agent.folders == {"ssd": "models", "flash": "models"}
    t = _reported(client)["ssd"]
    assert (t["root"], t["folder"], t["path"]) == (
        str(roots_["ssd"].parent), "models", str(roots_["ssd"]))
    assert t["reached"] and t["mount"] is None and t["mount_source"] is None
    info = ServiceClient("http://testserver", token, http=client).tiers(["ssd"])["tiers"]
    assert info["ssd"]["folder"] == "models"
    # The probe and the marker are in the model folder, nothing in the root beside it.
    assert sorted(p.name for p in roots_["ssd"].parent.iterdir()) == ["models"]
    row = next(r for r in _tiers(client)["ssd"]["agents"] if r["name"] == "ai-01")
    assert (row["root"], row["folder"], row["path"]) == (t["root"], "models", t["path"])
    assert _tiers(client)["ssd"]["folder_waiting"] is None


def test_an_agent_yml_in_the_old_layout_names_the_fix(world):  # noqa: F811
    """agent.yml still names the model folder: the marker is in that folder, which the
    agent now takes for the root. Not reached, with the fix; nothing is written."""
    client, _, roots_ = world
    _, token = _add_agent(client)
    _markers(client, token, roots_)
    cfg = AgentConfig(service="http://testserver", name="ai-01",
                      tiers={n: TierPath(p) for n, p in roots_.items()})
    agent = HostAgent(cfg, ServiceClient("http://testserver", token, http=client),
                      execute=True)
    agent.hello()
    t = _reported(client)["ssd"]
    assert not t["present"] and not t["reached"]
    assert "remove the trailing 'models'" in t["why"] and str(roots_["ssd"].parent) in t["why"]
    assert sorted(p.name for p in roots_["ssd"].iterdir()) == [MARKER_FILE]   # no probe

    # The marker missing too, a root named like the folder with no folder under it.
    (roots_["flash"] / MARKER_FILE).unlink()
    assert "remove the trailing" in (runner.old_layout("flash", roots_["flash"], "models")
                                     or "")
    # A share named like the folder, holding the folder, is a root: no false alarm.
    (roots_["flash"] / "models").mkdir()
    assert runner.old_layout("flash", roots_["flash"], "models") is None


def test_a_folder_changed_on_the_service_reaches_the_agent(world):  # noqa: F811
    client, _, roots_ = world
    _, token = _add_agent(client, tiers=("ssd",))
    agent = _host(client, token, {"ssd": roots_["ssd"]})
    agent.hello()
    r = client.patch(f"/api/tiers/{_tier_id(client, 'ssd')}", json={"folder": "weights"})
    assert r.status_code == 200, r.text
    assert client.post("/api/agent/ping", json={}, headers=_auth(token)).json()["hello"]
    agent.hello()
    assert agent.folders["ssd"] == "weights"
    t = _reported(client)["ssd"]
    assert t["folder"] == "weights" and not t["present"]
    assert t["why"] == f"the folder 'weights' is not there under the root {roots_['ssd'].parent}"


def test_an_agent_that_reported_the_old_folder_does_not_reach_the_tier(world):  # noqa: F811
    """Issue 154: after the tier's folder changes, the agent's last report names the old
    folder, so it does not count as reaching the tier until it reports the new one: no scan
    or job goes to it in between."""
    client, _, roots_ = world
    _, token = _add_agent(client, tiers=("ssd",))
    _markers(client, token, {"ssd": roots_["ssd"]})
    agent = _host(client, token, {"ssd": roots_["ssd"]})
    agent.hello()
    assert _reported(client)["ssd"]["reached"] and _tiers(client)["ssd"]["can_scan"]
    tier_id = _tier_id(client, "ssd")
    assert client.patch(f"/api/tiers/{tier_id}", json={"folder": "models2"}).status_code == 200

    t = _reported(client)["ssd"]
    assert t["folder"] == "models" and not t["reached"]
    assert t["why"] == ("it used the folder 'models', and the tier's folder is 'models2': it "
                        "uses the new one after its next hello")
    tier = _tiers(client)["ssd"]
    assert not tier["has_agent"] and not tier["can_scan"] and tier["agent_warning"]
    row = next(a for a in tier["agents"] if a["name"] == "ai-01")
    assert row["access"] != "reads and writes" and row["error"]
    client.post("/api/scans", json={"tier_id": tier_id})
    r = client.post("/api/agent/scans/claim", headers=_auth(token))
    assert r.status_code == 204, r.text

    # Its next hello reports the new folder: reached again once that folder holds the marker.
    (roots_["ssd"].parent / "models2").mkdir()
    _markers(client, token, {"ssd": roots_["ssd"].parent / "models2"})
    agent.hello()
    assert _reported(client)["ssd"]["reached"] and _tiers(client)["ssd"]["can_scan"]


def test_agents_that_report_different_folders_are_flagged(world):  # noqa: F811
    client, _, roots_ = world
    _, ai = _add_agent(client)
    _, ws = _add_agent(client, name="workstation", tiers=())
    _markers(client, ai, roots_)
    _host(client, ai, roots_).hello()
    assert _tiers(client)["ssd"]["folder_warning"] is None
    marker = ServiceClient("http://testserver", ws, http=client).tiers(["ssd"])["tiers"]
    r = client.post("/api/agent/hello", headers=_auth(ws), json={
        "protocol": 5, "tiers": {"ssd": {
            "root": "M:\\", "folder": "Models", "path": "M:\\Models", "present": True,
            "marker": marker["ssd"]["marker_id"]}}})
    assert r.status_code == 200
    assert _tiers(client)["ssd"]["folder_warning"] == (
        "agents report different folders for ssd: ai-01 'models', workstation 'Models'; "
        "the tier's folder is 'models'")
    ws_ssd = _reported(client, "workstation")["ssd"]
    assert not ws_ssd["reached"] and "after its next hello" in ws_ssd["why"]
    # Different roots with the same folder are fine.
    client.post("/api/agent/hello", headers=_auth(ws), json={
        "protocol": 5, "tiers": {"ssd": {
            "root": "M:\\", "folder": "models", "path": "M:\\models", "present": True,
            "marker": marker["ssd"]["marker_id"]}}})
    assert _tiers(client)["ssd"]["folder_warning"] is None
    assert _reported(client, "workstation")["ssd"]["reached"]


def test_init_tier_makes_the_folder_under_an_existing_root_only(world, tmp_path, capsys):  # noqa: F811
    client, _, _ = world
    _, token = _add_agent(client)
    sc = ServiceClient("http://testserver", token, http=client)
    root = tmp_path / "new-root"
    cfg = AgentConfig(service="http://testserver", name="ai-01",
                      tiers={"ssd": TierPath(root)})
    secrets = type("S", (), {"token": token, "origin": "test", "warnings": []})()
    assert cmd_init_tier(cfg, secrets, "ssd", True, client=sc) == 1     # no root: nothing
    assert not root.exists()
    root.mkdir()
    assert cmd_init_tier(cfg, secrets, "ssd", False, client=sc) == 0    # dry run
    assert "would make the folder" in capsys.readouterr().out
    assert list(root.iterdir()) == []
    assert cmd_init_tier(cfg, secrets, "ssd", True, client=sc) == 0
    assert sorted(p.name for p in root.iterdir()) == ["models"]
    assert (root / "models" / MARKER_FILE).is_file()


# ------------------------------------------------------------------ mount points
def test_mount_true_on_a_root_that_is_not_a_mount_point_is_not_present(tmp_path, monkeypatch):
    root = tmp_path / "share"
    (root / "models").mkdir(parents=True)
    monkeypatch.setattr(runner, "mount_info", lambda r: (False, None))
    loc = runner.locate("flash", TierPath(root, mount=True), "models")
    assert not loc.present and loc.mount is False
    assert loc.why == f"the root {root} is not a mount point: the share is not mounted there"
    monkeypatch.setattr(runner, "mount_info",
                        lambda r: (True, "nas.example.lan:/volume1/models-flash"))
    loc = runner.locate("flash", TierPath(root, mount=True), "models")
    assert loc.present and loc.mount_source == "nas.example.lan:/volume1/models-flash"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mount points")
def test_a_local_folder_is_not_a_mount_point(tmp_path):
    root = tmp_path / "share"
    (root / "models").mkdir(parents=True)
    report = runner.tier_report(
        AgentConfig(service="http://x", name="a", tiers={"flash": TierPath(root, mount=True)}),
        {"flash": "models"})["flash"]
    assert report["present"] is False and report["mount"] is False
    assert "is not a mount point" in report["why"]
    assert mounts.mount_info(Path("/"))[0] is True


def test_proc_mounts_and_mount_output_are_parsed():
    proc = ("sysfs /sys sysfs rw 0 0\n"
            "nas.example.lan:/volume1/models-flash /mnt/models\\040flash nfs4 rw 0 0\n"
            "//nas.example.lan/archive /mnt/archive cifs rw 0 0\n")
    assert mounts.parse_proc_mounts(proc) == {
        "/sys": "sysfs", "/mnt/models flash": "nas.example.lan:/volume1/models-flash",
        "/mnt/archive": "//nas.example.lan/archive"}
    mac = ("/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)\n"
           "nas.example.lan:/volume1/models-flash on /System/Volumes/Data/mnt/models-flash "
           "(nfs, nodev, nosuid, automounted)\n"
           "//<service-user>@nas.example.lan/models on /Volumes/my models (smbfs, nodev)\n")
    assert mounts.parse_mount_output(mac) == {
        "/": "/dev/disk3s1s1",
        "/System/Volumes/Data/mnt/models-flash": "nas.example.lan:/volume1/models-flash",
        "/Volumes/my models": "//<service-user>@nas.example.lan/models"}


def test_windows_roots_unc_mapped_and_local():
    """The Windows rules, unit-level so they run on every system."""
    mapped = {"M:": "\\\\nas.example.lan\\models-flash"}
    assert mounts.windows_mount("\\\\nas.example.lan\\models-flash", mapped.get) == (
        True, "\\\\nas.example.lan\\models-flash")
    assert mounts.windows_mount("\\\\nas.example.lan\\models-flash\\sub", mapped.get) == (
        True, "\\\\nas.example.lan\\models-flash")
    assert mounts.windows_mount("//nas.example.lan/models-archive/", mapped.get) == (
        True, "\\\\nas.example.lan\\models-archive")
    assert mounts.windows_mount("\\\\?\\UNC\\nas.example.lan\\share\\x", mapped.get) == (
        True, "\\\\nas.example.lan\\share")
    assert mounts.windows_mount("m:\\", mapped.get) == (True, "\\\\nas.example.lan\\models-flash")
    assert mounts.windows_mount("C:\\AI", mapped.get) == (False, None)
    assert mounts.windows_mount("\\\\?\\C:\\AI", mapped.get) == (False, None)
    assert mounts.unc_share("\\\\host") is None


def test_agent_yml_takes_root_or_path(tmp_path):
    p = tmp_path / "agent.yml"
    p.write_text("service: http://127.0.0.1:8765\nname: a\ntiers:\n  ssd: /x\n"
                 "  flash: {root: /y, mount: true}\n  old: {path: /z}\n", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.roots == {"ssd": Path("/x"), "flash": Path("/y"), "old": Path("/z")}
    assert cfg.tiers["flash"].mount


def test_a_tier_report_is_stamped_with_when_the_free_space_was_read(world):  # noqa: F811
    client, _, roots_ = world
    _, ws = _add_agent(client, name="workstation", tiers=())
    marker = ServiceClient("http://testserver", ws, http=client).tiers(["ssd"])["tiers"]
    r = client.post("/api/agent/hello", headers=_auth(ws), json={
        "protocol": 5, "tiers": {"ssd": {
            "root": "M:\\", "folder": "models", "path": "M:\\models", "present": True,
            "marker": marker["ssd"]["marker_id"], "free": 5 * 10**9, "total": 10 * 10**9}}})
    assert r.status_code == 200
    row = next(a for a in _tiers(client)["ssd"]["agents"] if a["name"] == "workstation")
    assert (row["space_free"], row["space_total"]) == (5 * 10**9, 10 * 10**9)
    assert row["space_reported"] and row["space_stale"] is False
