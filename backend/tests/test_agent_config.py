"""A malformed `agent.yml` (issue 177): every command says why in one line naming the file
and the key (and the line, for a parse error) and exits 2, never a traceback."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from modelharbor.agent import cli
from modelharbor.agent.config import ConfigError, load_config, load_secrets

GOOD = "service: http://127.0.0.1:8765\nname: a\n"


def _write(tmp_path, text: str | bytes):
    p = tmp_path / "agent.yml"
    if isinstance(text, bytes):
        p.write_bytes(text)
    else:
        p.write_text(text, encoding="utf-8")
    return p


def _reason(tmp_path, text: str | bytes) -> str:
    p = _write(tmp_path, text)
    with pytest.raises(ConfigError) as e:
        load_config(p)
    reason = str(e.value)
    assert str(p) in reason and "\n" not in reason, reason
    return reason


def test_not_yaml_names_the_file_and_the_line(tmp_path):
    reason = _reason(tmp_path, "service: [\n")
    assert "not valid YAML" in reason and "line 2" in reason, reason


def test_a_mistake_further_down_names_its_own_line(tmp_path):
    reason = _reason(tmp_path, GOOD + "tiers:\n  ssd: /x\n   flash: /y\n")
    assert "line 5" in reason, reason


@pytest.mark.parametrize("text,key", [
    ("- service\n", "the file"),
    (GOOD + "tiers: 5\n", "`tiers`"),
    (GOOD + "tiers: [ssd, flash]\n", "`tiers`"),
    (GOOD + "tiers:\n  ssd: [/x]\n", "tier ssd"),
    (GOOD + "tiers:\n  ssd:\n", "tier ssd"),
    (GOOD + "tiers:\n  ssd: {root: [/x]}\n", "`root` of tier ssd"),
    (GOOD + "tiers:\n  ssd: {root: /x, mount: 'yes'}\n", "`mount` of tier ssd"),
    (GOOD + "tiers:\n  ssd: {root: /x, read_only: 1}\n", "`read_only` of tier ssd"),
    (GOOD + "allow_http: 'true'\n", "`allow_http`"),
    (GOOD + "engines: 5\n", "`engines`"),
    (GOOD + "engines: [5]\n", "engine 1"),
    (GOOD + "engines:\n  - {name: swap, type: llama-swap}\n", "`url` of engine swap"),
    (GOOD + "engines:\n  - {name: swap, type: llama-swap, url: http://127.0.0.1:8080,"
            " models: [a]}\n", "`models` of engine swap"),
    (GOOD + "engines:\n  - {name: omlx, type: omlx, url: http://127.0.0.1:8001,"
            " front_door: berth}\n", "`front_door` of engine omlx"),
    (GOOD + "engines:\n  - {name: omlx, type: omlx, url: http://127.0.0.1:8001,"
            " front_door: swap}\n  - {name: swap, type: llama-swap,"
            " url: http://127.0.0.1:8080}\n", "`front_door` of engine omlx"),
    (GOOD + "engines:\n  - {name: omlx, type: omlx, url: http://127.0.0.1:8001,"
            " client_url: 'ai-01.example.lan:8001'}\n", "`client_url` of engine omlx"),
    (GOOD + "engines:\n  - {name: omlx, type: omlx, url: http://127.0.0.1:8001,"
            " client_url: 'https://me:secret@ai-01.example.lan/v1'}\n",
     "`client_url` of engine omlx"),
    (GOOD + "engines:\n  - {name: omlx, type: omlx, url: http://127.0.0.1:8001,"
            " client_url: 'https://ai-01.example.lan/v1?key=secret'}\n",
     "`client_url` of engine omlx"),
    (GOOD + "engines:\n  - {name: omlx, type: omlx, url: http://127.0.0.1:8001,"
            " restrictions: [lan]}\n", "`restrictions` of engine omlx"),
    (GOOD + "engines:\n  - {name: image, type: mlx-serve, url: http://127.0.0.1:11234,"
            " model_dir: hf}\n", "`model_dir` of engine image"),
    (GOOD + "engines:\n  - {name: image, type: mlx-serve, url: http://127.0.0.1:11234,"
            " model_dir: [/x]}\n", "`model_dir` of engine image"),
    ("service: http://127.0.0.1:8765\nname: [a]\n", "`name`"),
])
def test_a_value_of_the_wrong_type_names_its_key(tmp_path, text, key):
    reason = _reason(tmp_path, text)
    assert key in reason, reason
    assert "secret" not in reason, reason


def test_a_file_that_is_not_utf8_says_so(tmp_path):
    reason = _reason(tmp_path, b"service: http://127.0.0.1:8765\nname: \xff\xfe\n")
    assert "UTF-8" in reason, reason


def test_good_files_still_load(tmp_path):
    p = _write(tmp_path, GOOD + "allow_http: false\ntiers:\n  ssd: /x\n"
                               "  flash: {root: /y, mount: true, read_only: false}\n"
                               "engines:\n  - {name: swap, type: llama-swap, "
                               "url: http://127.0.0.1:8080, models: {a: b}}\n")
    cfg = load_config(p)
    assert set(cfg.tiers) == {"ssd", "flash"} and cfg.tiers["flash"].mount
    assert cfg.engines[0]["name"] == "swap"


@pytest.mark.parametrize("args", [["check"], ["run"], ["run", "--execute"],
                                  ["init-tier", "ssd", "--execute"]])
@pytest.mark.parametrize("text", ["service: [\n", GOOD + "tiers: 5\n"])
def test_every_command_exits_2_with_one_line(tmp_path, capsys, monkeypatch, args, text):
    p = _write(tmp_path, text)
    monkeypatch.setenv("MODELHARBOR_AGENT_CONFIG", str(p))
    monkeypatch.setenv("MODELHARBOR_AGENT_TOKEN", "tok-not-printed")
    assert cli.main(args) == 2
    err = capsys.readouterr().err.strip()
    assert err.startswith("modelharbor-agent: ") and str(p) in err, err
    assert "\n" not in err and "Traceback" not in err and "tok-not-printed" not in err


def test_ready_with_a_malformed_config_exits_2(tmp_path, capsys):
    p = _write(tmp_path, "service: [\n")
    assert cli.main(["--config", str(p), "ready", "m", "--", "engine"]) == 2
    err = capsys.readouterr().err
    assert str(p) in err and "Traceback" not in err


@pytest.mark.parametrize("text", ["service: [\n", GOOD + "tiers: 5\n"])
def test_the_installed_command_exits_2_without_a_traceback(tmp_path, text):
    """As the issue ran it: the module as a process, so nothing in between catches."""
    p = _write(tmp_path, text)
    env = dict(os.environ, MODELHARBOR_AGENT_CONFIG=str(p))
    out = subprocess.run([sys.executable, "-m", "modelharbor.agent.cli", "check"], env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 2, out.stderr
    assert "Traceback" not in out.stderr and len(out.stderr.strip().splitlines()) == 1


def test_a_token_file_that_is_not_utf8_is_a_warning_without_its_bytes(tmp_path, monkeypatch):
    f = tmp_path / "agent.env"
    f.write_bytes(b"tok\xff\xfesecret\n")
    f.chmod(0o600)   # POSIX: under umask 022 it would be 0644 and get a permissions warning
    monkeypatch.delenv("MODELHARBOR_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("MODELHARBOR_AGENT_TOKEN_FILE", str(f))
    s = load_secrets()
    assert s.token is None
    assert len([w for w in s.warnings if "UTF-8" in w]) == 1, s.warnings
    assert not any("secret" in w or "0xff" in w for w in s.warnings), s.warnings
