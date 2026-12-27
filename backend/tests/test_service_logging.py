"""The service's own logging (issue 152) and the start-up line naming the config it read
(issue 99)."""

from __future__ import annotations

import logging
import logging.config
import sys
from pathlib import Path

import pytest
from databases import forget_version
from fastapi.testclient import TestClient
from sqlalchemy import text

from modelharbor import app as app_module
from modelharbor import config, logs
from modelharbor.app import create_app
from modelharbor.catalog.models import Tier
from modelharbor.db import new_session


@pytest.fixture(autouse=True)
def restore_logging():
    """configure_logging changes process-wide loggers; put them back for the other tests."""
    yield
    logging.config.dictConfig({
        "version": 1, "disable_existing_loggers": False,
        "loggers": {name: {"handlers": [], "level": "NOTSET", "propagate": True}
                    for name in ("modelharbor", "uvicorn", "uvicorn.error", "uvicorn.access")},
    })


def test_info_lines_of_the_service_reach_the_output(capfd):
    logs.configure_logging("info")
    logging.getLogger("modelharbor.db").info("added column tier.folder")
    logging.getLogger("modelharbor.dispatch").debug("not shown at INFO")
    err = capfd.readouterr().err
    assert "modelharbor.db: added column tier.folder" in err
    assert "not shown at INFO" not in err


def test_the_level_is_adjustable_and_uvicorn_lines_are_not_duplicated(capfd):
    logs.configure_logging("debug")
    logging.getLogger("modelharbor.dispatch").debug("a debug line")
    logging.getLogger("uvicorn.error").info("Started server process")
    err = capfd.readouterr().err
    assert "a debug line" in err
    assert err.count("Started server process") == 1

    logs.configure_logging("warning")
    logging.getLogger("modelharbor.db").info("hidden")
    assert "hidden" not in capfd.readouterr().err


def test_configuring_twice_does_not_duplicate_lines(capfd):
    logs.configure_logging("info")
    logs.configure_logging("info")
    logging.getLogger("modelharbor.upgrade").info("once")
    assert capfd.readouterr().err.count("once") == 1


@pytest.mark.parametrize("value,level", [(None, "info"), ("", "info"), ("DEBUG", "debug"),
                                         (" Warning ", "warning")])
def test_the_level_comes_from_the_environment(monkeypatch, value, level):
    if value is None:
        monkeypatch.delenv(logs.LEVEL_ENV, raising=False)
    else:
        monkeypatch.setenv(logs.LEVEL_ENV, value)
    assert logs.default_level() == level


def test_an_unknown_level_is_refused(monkeypatch):
    monkeypatch.setenv(logs.LEVEL_ENV, "loud")
    with pytest.raises(ValueError, match=logs.LEVEL_ENV):
        logs.default_level()


def test_the_tier_folder_upgrade_lines_reach_the_output(settings, capfd):
    """Issue 152's reproduction: a tier whose stored path is absolute and whose folder is
    unset; starting the service logs the split."""
    logs.configure_logging("info")
    settings.tiers = []
    create_app(settings)
    with new_session() as session:
        session.add(Tier(name="cold", level=3, role="archive", host="h", folder=None,
                         root="\\\\nas.example.lan\\models-cold\\models", local_agent=False))
        session.commit()
        session.execute(text("ALTER TABLE tier DROP COLUMN folder"))
        session.execute(text("ALTER TABLE tier DROP COLUMN local_root"))
        forget_version(session)
        session.commit()
    capfd.readouterr()
    TestClient(create_app(settings))
    err = capfd.readouterr().err
    assert "modelharbor.db: column tier.folder added" in err
    assert "tier cold:" in err


# ------------------------------------------------------------------ issue 99
@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.delenv(config.CONFIG_ENV, raising=False)
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    return tmp_path


def test_no_config_names_both_places_and_says_defaults(home):
    line = config.config_source()
    assert config.CONFIG_ENV in line
    assert str(home / "config" / "harbor.yml") in line
    assert "defaults" in line


def test_a_config_in_home_is_named(home):
    path = home / "config" / "harbor.yml"
    path.parent.mkdir()
    path.write_text("database_url: 'postgresql://u:secret-value@db.example.lan/h'\n",
                    encoding="utf-8")
    line = config.config_source()
    assert str(path) in line and "defaults" not in line
    assert "secret-value" not in line     # paths only, never the file's content


def test_a_config_named_by_the_environment(home, monkeypatch, tmp_path):
    path = tmp_path / "elsewhere.yml"
    monkeypatch.setenv(config.CONFIG_ENV, str(path))
    missing = config.config_source()
    assert str(path) in missing and config.CONFIG_ENV in missing and "defaults" in missing
    path.write_text("{}\n", encoding="utf-8")
    found = config.config_source()
    assert str(path) in found and "defaults" not in found


def test_the_command_logs_where_it_looked_at_start(home, monkeypatch, capfd):
    """`modelharbor` with an empty home: the start-up output names the locations checked."""
    monkeypatch.delenv(logs.LEVEL_ENV, raising=False)
    monkeypatch.delenv("MODELHARBOR_DATABASE_URL", raising=False)
    config.get_settings.cache_clear()
    ran: dict = {}

    def fake_run(app, **kw):
        ran.update(kw)

    monkeypatch.setattr("uvicorn.run", fake_run)
    monkeypatch.setattr(sys, "argv", ["modelharbor"])
    try:
        app_module.main()
    finally:
        config.get_settings.cache_clear()
    err = capfd.readouterr().err
    assert config.CONFIG_ENV in err
    assert str(home / "config" / "harbor.yml") in err
    # uvicorn keeps the same logging configuration, so its lines and ours share one format.
    assert ran["log_config"]["loggers"]["modelharbor"]["level"] == "INFO"


def test_the_command_refuses_an_unknown_level(home, monkeypatch, capsys):
    monkeypatch.setenv(logs.LEVEL_ENV, "loud")
    monkeypatch.setattr(sys, "argv", ["modelharbor"])
    with pytest.raises(SystemExit) as e:
        app_module.main()
    assert e.value.code == 2
    assert logs.LEVEL_ENV in capsys.readouterr().err
