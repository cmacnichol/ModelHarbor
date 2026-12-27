"""Start-up rule: a non-loopback listen address needs the admin token or the SSO proxy
setting (docs/plan.md, "Access control")."""

from __future__ import annotations

import logging

import pytest

from modelharbor.app import ListenRefused, check_listen, is_loopback
from modelharbor.config import OidcConfig, Settings


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("MODELHARBOR_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("MODELHARBOR_BEHIND_SSO_PROXY", raising=False)
    return monkeypatch


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]"])
def test_loopback_starts_with_nothing_set(env, host):
    assert is_loopback(host)
    check_listen(host, Settings())


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.10", "harbor.example.lan", ""])
def test_non_loopback_without_token_or_proxy_refuses(env, host):
    assert not is_loopback(host)
    with pytest.raises(ListenRefused) as refused:
        check_listen(host, Settings())
    message = str(refused.value)
    assert "MODELHARBOR_ADMIN_TOKEN" in message
    assert "MODELHARBOR_BEHIND_SSO_PROXY" in message
    assert refused.value.code == message  # SystemExit prints it and exits non-zero


def test_non_loopback_with_admin_token_starts(env, caplog):
    env.setenv("MODELHARBOR_ADMIN_TOKEN", "test-token")
    with caplog.at_level(logging.INFO, logger="modelharbor"):
        check_listen("0.0.0.0", Settings())
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_non_loopback_with_sign_in_starts_and_says_what_programs_may_do(env, caplog):
    oidc = OidcConfig(issuer="https://auth.example.lan/", client_id="modelharbor",
                      public_url="https://harbor.example.lan", allowed_group="harbor-admins")
    with caplog.at_level(logging.INFO, logger="modelharbor"):
        check_listen("0.0.0.0", Settings(oidc=oidc))
    assert "No admin token is set" in caplog.text


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_non_loopback_behind_sso_proxy_starts_with_a_warning(env, caplog, value):
    env.setenv("MODELHARBOR_BEHIND_SSO_PROXY", value)
    with caplog.at_level(logging.WARNING, logger="modelharbor"):
        check_listen("0.0.0.0", Settings())
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "every route is open to whoever reaches this port" in warning.getMessage()
    assert "only way in" in warning.getMessage()


@pytest.mark.parametrize("value", ["", "0", "false", "no"])
def test_proxy_setting_must_be_explicit(env, value):
    env.setenv("MODELHARBOR_BEHIND_SSO_PROXY", value)
    with pytest.raises(ListenRefused):
        check_listen("0.0.0.0", Settings())
