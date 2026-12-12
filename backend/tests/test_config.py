"""Loading config/harbor.yml."""

from __future__ import annotations

from pathlib import Path

import pytest

from modelharbor import config
from modelharbor.config import REPO_ROOT, load_settings


def test_old_config_with_policy_schedule_still_loads(tmp_path: Path):
    # `policy.schedule` was removed (issue 57): rules run on every worker pass. A config
    # written before that keeps loading, and the key is ignored.
    path = tmp_path / "harbor.yml"
    path.write_text("database_url: 'postgresql://db.example.lan/harbor'\n"
                    "policy:\n  idle_days: 7\n  schedule: '0 3 * * *'\n", encoding="utf-8")
    settings = load_settings(path)
    assert settings.policy.idle_days == 7
    assert not hasattr(settings.policy, "schedule")


def test_example_config_loads():
    settings = load_settings(REPO_ROOT / "config" / "harbor.example.yml")
    assert settings.policy.idle_days == 14


def test_installed_package_reads_config_and_database_from_home(tmp_path: Path, monkeypatch):
    # Outside a checkout (or with MODELHARBOR_HOME set) the config is <home>/config/harbor.yml
    # and a relative SQLite path lands under <home>, never next to the source tree.
    monkeypatch.delenv("MODELHARBOR_CONFIG", raising=False)
    monkeypatch.delenv("MODELHARBOR_DATABASE_URL", raising=False)
    monkeypatch.setenv("MODELHARBOR_HOME", str(tmp_path))
    assert config.config_path() == tmp_path / "config" / "harbor.yml"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "harbor.yml").write_text("policy:\n  idle_days: 3\n",
                                                     encoding="utf-8")
    settings = load_settings()
    assert settings.policy.idle_days == 3
    assert settings.database_url == "sqlite:///" + (tmp_path / "data" / "modelharbor.db").as_posix()


def test_installed_package_without_config_starts_with_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MODELHARBOR_CONFIG", raising=False)
    monkeypatch.delenv("MODELHARBOR_HOME", raising=False)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "site-packages")  # not a checkout
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    assert not config.in_checkout()
    assert config.home_dir() == tmp_path / "user" / ".modelharbor"
    assert config.config_path() == tmp_path / "user" / ".modelharbor" / "config" / "harbor.yml"


def test_config_env_wins(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MODELHARBOR_CONFIG", str(tmp_path / "elsewhere.yml"))
    monkeypatch.setenv("MODELHARBOR_HOME", str(tmp_path))
    assert config.config_path() == tmp_path / "elsewhere.yml"


def test_checkout_falls_back_to_the_example(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("MODELHARBOR_CONFIG", raising=False)
    monkeypatch.delenv("MODELHARBOR_HOME", raising=False)
    if (REPO_ROOT / "config" / "harbor.yml").exists():
        pytest.skip("a local config/harbor.yml exists")
    assert config.config_path() == REPO_ROOT / "config" / "harbor.example.yml"
