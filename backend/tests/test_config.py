"""Loading config/harbor.yml."""

from __future__ import annotations

from pathlib import Path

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
