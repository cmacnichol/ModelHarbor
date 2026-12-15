"""`init-tier --execute` when the account cannot make the model folder or write the marker
(issue 180): one line naming the folder and the operating system's reason, exit 1,
nothing left behind, never a traceback."""

from __future__ import annotations

import errno
import os
import pathlib

import pytest
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _artifact,
    _host,
    _markers,
    world,
)

from modelharbor.agent import cli, executor
from modelharbor.agent.cli import cmd_init_tier
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.config import AgentConfig, TierPath
from modelharbor.agent.spec import MARKER_FILE


def _secrets(token):
    return type("S", (), {"token": token, "origin": "test", "warnings": []})()


def _setup(world, tmp_path):  # noqa: F811
    client, _, _ = world
    _, token = _add_agent(client)
    root = tmp_path / "root"
    root.mkdir()
    cfg = AgentConfig(service="http://testserver", name="ai-01", tiers={"ssd": TierPath(root)})
    return cfg, _secrets(token), ServiceClient("http://testserver", token, http=client), root


def _denied(path) -> PermissionError:
    return PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))


def _one_line(capsys) -> str:
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1, captured.out
    return lines[0]


def test_a_model_folder_the_account_cannot_make_is_one_line_and_exit_1(world, tmp_path,  # noqa: F811
                                                                      capsys, monkeypatch):
    cfg, secrets, sc, root = _setup(world, tmp_path)
    real = os.mkdir

    def mkdir(path, *a, **k):
        if pathlib.Path(path).parent == root:
            raise _denied(path)
        return real(path, *a, **k)

    monkeypatch.setattr(os, "mkdir", mkdir)
    assert cmd_init_tier(cfg, secrets, "ssd", True, client=sc) == 1
    line = _one_line(capsys)
    assert line == (f"cannot make {root / 'models'}: {os.strerror(errno.EACCES)}; "
                    "nothing written"), line
    assert list(root.iterdir()) == []


def test_a_marker_the_account_cannot_write_in_a_folder_it_made_leaves_nothing(
        world, tmp_path, capsys, monkeypatch):  # noqa: F811
    cfg, secrets, sc, root = _setup(world, tmp_path)

    def refuse(path, marker_id, tier):
        raise _denied(path / MARKER_FILE)

    monkeypatch.setattr(executor, "write_marker", refuse)
    assert cmd_init_tier(cfg, secrets, "ssd", True, client=sc) == 1
    line = _one_line(capsys)
    assert line == (f"cannot write the marker of ssd in {root / 'models'}: "
                    f"{os.strerror(errno.EACCES)}; nothing written"), line
    assert list(root.iterdir()) == []          # the folder it made is gone again


def test_a_marker_the_account_cannot_write_in_an_existing_folder_keeps_it(
        world, tmp_path, capsys, monkeypatch):  # noqa: F811
    cfg, secrets, sc, root = _setup(world, tmp_path)
    (root / "models").mkdir()
    monkeypatch.setattr(executor, "write_marker",
                        lambda path, m, t: (_ for _ in ()).throw(_denied(path)))
    assert cmd_init_tier(cfg, secrets, "ssd", True, client=sc) == 1
    assert _one_line(capsys).startswith(f"cannot write the marker of ssd in {root / 'models'}")
    assert (root / "models").is_dir()


def test_copy_folders_that_cannot_be_looked_at_are_one_line(world, capsys, monkeypatch):  # noqa: F811
    """The tier has verified copies, so `init-tier` looks for their folders; a model folder
    the account may not search makes that look fail (Python 3.12's is_dir raises)."""
    client, _, roots_ = world
    _, ai = _add_agent(client)
    _markers(client, ai, roots_)
    _host(client, ai, roots_).hello()
    _artifact(roots_, on="flash")
    (roots_["flash"] / MARKER_FILE).unlink()
    model = roots_["flash"]
    cfg = AgentConfig(service="http://testserver", name="ai-01",
                      tiers={"flash": TierPath(model.parent)})
    real = pathlib.Path.is_dir

    def is_dir(self, *a, **k):
        if self != model and model in self.parents:
            raise _denied(self)
        return real(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "is_dir", is_dir)
    sc = ServiceClient("http://testserver", ai, http=client)
    assert cmd_init_tier(cfg, _secrets(ai), "flash", True, client=sc) == 1
    line = _one_line(capsys)
    assert line.startswith(f"cannot look for the copies' folders in {model}: "), line
    assert line.endswith("; nothing written")
    assert not (model / MARKER_FILE).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits; Windows ACLs are covered by "
                                            "the refused mkdir above")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root is not refused by mode bits")
def test_a_root_owned_by_another_account_as_in_the_issue(world, tmp_path, capsys):  # noqa: F811
    cfg, secrets, sc, root = _setup(world, tmp_path)
    root.chmod(0o555)
    try:
        assert cmd_init_tier(cfg, secrets, "ssd", True, client=sc) == 1
        assert _one_line(capsys) == (f"cannot make {root / 'models'}: Permission denied; "
                                     "nothing written")
        assert list(root.iterdir()) == []
    finally:
        root.chmod(0o755)


def test_the_command_still_exits_1_through_main(world, tmp_path, capsys, monkeypatch):  # noqa: F811
    """`main` passes cmd_init_tier's code on; nothing escapes it."""
    cfg, secrets, sc, root = _setup(world, tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    monkeypatch.setattr(cli, "load_secrets", lambda: secrets)
    monkeypatch.setattr(cli, "_client", lambda c, s: sc)
    monkeypatch.setattr(executor, "write_marker",
                        lambda path, m, t: (_ for _ in ()).throw(_denied(path)))
    assert cli.main(["init-tier", "ssd", "--execute"]) == 1
    assert "nothing written" in capsys.readouterr().out
