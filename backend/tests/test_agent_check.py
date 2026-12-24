"""`modelharbor-agent check` (issues 118 and 126; docs/host-agent.md, step 5): per tier the
root, folder, model folder, mount, state, free space, read, read-only and where it is set,
and the write probe, which is skipped on a read-only tier and on a tier not reached; the
drive-letter hint; the exit code."""

from __future__ import annotations

import errno
import logging
import os
import socket
import ssl
import string
from pathlib import Path

import httpx
import pytest
from test_read_only import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _host,
    _markers,
    _set,
    world,
)

from modelharbor.agent import cli, runner
from modelharbor.agent.cli import cmd_check, drive_letter_hint
from modelharbor.agent.client import HEADER_TOKEN, ServiceClient, Unreachable, explain
from modelharbor.agent.config import AgentConfig, Secrets, TierPath
from modelharbor.agent.executor import write_marker
from modelharbor.agent.spec import MARKER_FILE

MARKER = "11111111-2222-3333-4444-555555555555"
SECRETS = Secrets(token="t", origin="MODELHARBOR_AGENT_TOKEN")


class FakeService:
    """`GET /api/agent/tiers` as the service answers it."""

    def __init__(self, tiers: dict | None = None, down: bool = False):
        self.info, self.down = tiers or {}, down

    def tiers(self, names):
        if self.down:
            raise Unreachable("connection refused")
        return {"tiers": {n: self.info[n] for n in names if n in self.info}}


def _tier(tmp_path: Path, marker: bool = True) -> Path:
    folder = tmp_path / "root" / "models"
    folder.mkdir(parents=True)
    if marker:
        write_marker(folder, MARKER, "flash")
    return folder


def _cfg(tmp_path: Path, **tier) -> AgentConfig:
    return AgentConfig(service="http://testserver", name="ai-01",
                       tiers={"flash": TierPath(tmp_path / "root", **tier)})


def _service(**extra) -> FakeService:
    return FakeService({"flash": {"folder": "models", "marker_id": MARKER, "folders": [],
                                  "read_only": False, **extra}})


def _check(capsys, cfg, service) -> tuple[int, str]:
    code = cmd_check(cfg, SECRETS, client=service)
    return code, capsys.readouterr().out


def _line(out: str, key: str) -> str:
    """The value of `key:` in the tier block."""
    for line in out.splitlines():
        if line.strip().startswith(key + ":"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"no {key!r} line in:\n{out}")


def _no_probe(monkeypatch) -> None:
    def fail(*a, **k):
        raise AssertionError("the write probe ran")
    monkeypatch.setattr(runner, "write_probe", fail)


# ------------------------------------------------------------------ a reached tier
def test_a_reached_tier_prints_its_block_and_the_probe_leaves_nothing(tmp_path, capsys):
    folder = _tier(tmp_path)
    code, out = _check(capsys, _cfg(tmp_path), _service())
    assert code == 0
    assert "tier flash" in out
    assert _line(out, "root") == str(tmp_path / "root")
    assert _line(out, "folder") == "models"
    assert _line(out, "model folder") == str(folder)
    assert _line(out, "mount") == "not checked (`mount: true` not set)"
    assert _line(out, "state") == "reached"
    assert _line(out, "free").endswith(("GB", "MB"))
    assert _line(out, "read") == "ok"
    assert _line(out, "read-only") == "no"
    assert _line(out, "write").startswith("ok")
    assert sorted(p.name for p in folder.iterdir()) == [MARKER_FILE]   # the probe is gone


def test_a_refused_write_is_a_failure_with_the_os_reason(tmp_path, capsys, monkeypatch):
    """Runs everywhere: creating the probe is refused as the OS would refuse it, and the
    real probe code words the reason."""
    folder = _tier(tmp_path)
    code, granted = _check(capsys, _cfg(tmp_path), _service())

    def refuse(path, mode=0o644):
        raise PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(runner, "open_new", refuse)
    code_refused, refused = _check(capsys, _cfg(tmp_path), _service())
    assert (code, code_refused) == (0, 1)
    assert _line(refused, "write") == "failed: Permission denied (create the probe file)"
    assert _line(refused, "write") != _line(granted, "write")
    assert _line(refused, "state") == "reached" and _line(refused, "read") == "ok"
    assert sorted(p.name for p in folder.iterdir()) == [MARKER_FILE]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_a_folder_without_write_permission_fails_the_write_check(tmp_path, capsys):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root writes anywhere")
    folder = _tier(tmp_path)
    folder.chmod(0o555)
    try:
        code, out = _check(capsys, _cfg(tmp_path), _service())
    finally:
        folder.chmod(0o755)
    assert code == 1
    assert _line(out, "read") == "ok"
    assert _line(out, "write").startswith("failed: Permission denied")
    assert sorted(p.name for p in folder.iterdir()) == [MARKER_FILE]


def test_a_failed_read_is_a_failure_and_skips_the_write(tmp_path, capsys, monkeypatch):
    _tier(tmp_path)

    def refuse(root):
        raise PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(runner, "read_root", refuse)
    _no_probe(monkeypatch)
    code, out = _check(capsys, _cfg(tmp_path), _service())
    assert code == 1
    assert _line(out, "read") == "failed: Permission denied"
    assert _line(out, "state") == "not reached: the read check failed"
    assert _line(out, "write") == "skipped: the tier is not reached"


# ------------------------------------------------------------------ read-only
def test_read_only_in_agent_yml_skips_the_probe_and_is_not_a_failure(tmp_path, capsys,
                                                                     monkeypatch):
    _tier(tmp_path)
    _no_probe(monkeypatch)
    code, out = _check(capsys, _cfg(tmp_path, read_only=True), _service())
    assert code == 0
    assert _line(out, "read") == "ok"
    assert _line(out, "read-only") == "yes (agent.yml)"
    assert _line(out, "write") == "skipped: the tier is read-only for this agent"


def test_read_only_from_the_service_skips_the_probe(tmp_path, capsys, monkeypatch):
    _tier(tmp_path)
    _no_probe(monkeypatch)
    code, out = _check(capsys, _cfg(tmp_path), _service(read_only=True))
    assert code == 0
    assert _line(out, "read-only") == "yes (the tier's settings on the Tiers page)"
    code, out = _check(capsys, _cfg(tmp_path, read_only=True), _service(read_only=True))
    assert _line(out, "read-only") == \
        "yes (agent.yml and the tier's settings on the Tiers page)"


def test_read_only_set_on_the_tiers_page_reaches_check(world, capsys):  # noqa: F811
    client, _, roots = world
    agent_id, token = _add_agent(client)
    _markers(client, token, roots)
    cfg = _host(client, token, roots).cfg
    service = ServiceClient("http://testserver", token, http=client)
    code, out = _check(capsys, cfg, service)
    assert code == 0 and out.count("write:         ok") == 2

    _set(client, "flash", agents=[agent_id])
    code, out = _check(capsys, cfg, service)
    assert code == 0
    flash = out[out.index("tier flash"):]
    flash = flash[:flash.index("tier ssd")] if "tier ssd" in flash else flash
    assert _line(flash, "read-only") == "yes (the tier's settings on the Tiers page)"
    assert _line(flash, "write") == "skipped: the tier is read-only for this agent"
    for folder in roots.values():
        assert not any(p.name.startswith(".modelharbor-probe") for p in folder.iterdir())


# ------------------------------------------------------------------ not reached
def test_a_tier_without_its_marker_is_not_reached_and_writes_nothing(tmp_path, capsys,
                                                                     monkeypatch):
    _tier(tmp_path, marker=False)
    _no_probe(monkeypatch)
    code, out = _check(capsys, _cfg(tmp_path), _service())
    assert code == 1
    assert _line(out, "state").startswith("no marker: run `modelharbor-agent init-tier flash")
    assert _line(out, "read") == "ok"
    assert _line(out, "write") == "skipped: the tier is not reached"


def test_another_tiers_marker_is_not_reached(tmp_path, capsys, monkeypatch):
    _tier(tmp_path)
    _no_probe(monkeypatch)
    code, out = _check(capsys, _cfg(tmp_path), _service(marker_id="another"))
    assert code == 1
    assert _line(out, "state") == "not reached: the folder holds another tier's marker"


def test_a_missing_folder_is_not_there_and_not_read(tmp_path, capsys, monkeypatch):
    (tmp_path / "root").mkdir()
    _no_probe(monkeypatch)
    code, out = _check(capsys, _cfg(tmp_path), _service())
    assert code == 1
    assert _line(out, "state").startswith("not there: the folder 'models' is not there")
    assert _line(out, "read") == "not checked: the model folder is not there"
    assert _line(out, "write") == "skipped: the tier is not reached"


def test_a_tier_the_service_does_not_know(tmp_path, capsys):
    _tier(tmp_path)
    code, out = _check(capsys, _cfg(tmp_path), FakeService({"other": {"folder": "models"}}))
    assert code == 1
    assert _line(out, "state") == "not reached: no tier of that name on the service"


def test_the_service_down_fails_the_check(tmp_path, capsys, monkeypatch):
    _tier(tmp_path)
    _no_probe(monkeypatch)
    code, out = _check(capsys, _cfg(tmp_path), FakeService(down=True))
    assert code == 1
    assert ("service: the service at http://testserver does not answer: connection refused"
            in out.splitlines())
    assert _line(out, "model folder").startswith("(not known")
    assert _line(out, "write") == "skipped: the tier is not reached"


# ------------------------------------------------------------------ a service that does not
# answer (issue 156): the address tried and what failed, in plain words
def _failing(exc: Exception):
    def handler(request):
        raise exc
    return httpx.MockTransport(handler)


def _connect_error(cause: BaseException) -> httpx.ConnectError:
    """As httpx raises it: its ConnectError, from its transport's (httpcore's), from the
    socket's error."""
    class TransportConnectError(Exception):
        pass

    try:
        try:
            raise cause
        except BaseException as inner:
            raise TransportConnectError(str(inner)) from inner
    except TransportConnectError as mid:
        try:
            raise httpx.ConnectError(str(mid)) from mid
        except httpx.ConnectError as outer:
            return outer


@pytest.mark.parametrize("exc,words", [
    (_connect_error(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")),
     "connection refused"),
    (_connect_error(socket.gaierror(socket.EAI_NONAME, "Name or service not known")),
     "the name harbor.example.lan does not resolve"),
    (_connect_error(ssl.SSLCertVerificationError(
        1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed "
           "certificate")),
     "TLS failure: certificate verify failed: self-signed certificate"),
    (httpx.ConnectTimeout("timed out"), "timed out connecting"),
    (httpx.ReadTimeout("timed out"), "connected, but no answer came in time"),
    (_connect_error(OSError(errno.EHOSTUNREACH, "No route to host")),
     "no route to host"),
])
def test_check_names_the_address_and_says_what_failed(tmp_path, capsys, monkeypatch, exc,
                                                      words):
    _tier(tmp_path)
    _no_probe(monkeypatch)
    cfg = AgentConfig(service="https://harbor.example.lan:8765", name="ai-01",
                      tiers={"flash": TierPath(tmp_path / "root")})
    client = ServiceClient(cfg.service, "secret-token-value",
                           http=httpx.Client(transport=_failing(exc)))
    code, out = _check(capsys, cfg, client)
    assert code == 1
    line = ("service: the service at https://harbor.example.lan:8765 does not answer: "
            + words)
    assert line in out.splitlines(), out
    assert type(exc).__name__ not in out
    assert "secret-token-value" not in out


def test_a_token_that_cannot_go_in_a_header_is_never_printed(tmp_path, capsys, monkeypatch):
    """h11 refuses a header value with a newline and quotes the whole header in its
    message: the reason gets fixed words, never that text."""
    _tier(tmp_path)
    _no_probe(monkeypatch)
    token = "secret-token-value\n"
    exc = httpx.LocalProtocolError(f"Illegal header value {('Bearer ' + token).encode()!r}")
    cfg = AgentConfig(service="https://harbor.example.lan:8765", name="ai-01",
                      tiers={"flash": TierPath(tmp_path / "root")})
    client = ServiceClient(cfg.service, token, http=httpx.Client(transport=_failing(exc)))
    code, out = _check(capsys, cfg, client)
    assert code == 1
    assert "secret-token-value" not in out and "Bearer" not in out
    assert ("service: the service at https://harbor.example.lan:8765 does not answer: the "
            "token holds a character that cannot be sent in a header") in out.splitlines()


@pytest.mark.parametrize("token", ["tokén-secret", "tok中-secret", "tok-secret\n",
                                   "tok\x00-secret"])
def test_check_with_a_token_that_cannot_be_sent_says_so_without_a_traceback(
        tmp_path, capsys, monkeypatch, token):
    """httpx raises UnicodeEncodeError (not an httpx error) for a non-ASCII header value,
    and h11 refuses a newline: either gets the same fixed sentence, never the token."""
    _tier(tmp_path)
    _no_probe(monkeypatch)
    cfg = _cfg(tmp_path)
    code = cmd_check(cfg, Secrets(token=token, origin="MODELHARBOR_AGENT_TOKEN"))
    out = capsys.readouterr().out
    assert code == 1
    assert f"service: {HEADER_TOKEN}" in "\n".join(out.splitlines()), out
    assert "secret" not in out


def test_run_with_a_token_that_cannot_be_sent_exits_2_without_a_traceback(
        tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "agent.yml"
    cfg.write_text("service: http://127.0.0.1:1\n", "utf-8")
    monkeypatch.delenv("MODELHARBOR_AGENT_TOKEN_FILE", raising=False)
    monkeypatch.setenv("MODELHARBOR_AGENT_TOKEN", "tokén-secret")
    assert cli.main(["--config", str(cfg), "run"]) == 2
    err = capsys.readouterr().err
    assert HEADER_TOKEN in err and "secret" not in err and "Traceback" not in err


def test_the_client_itself_words_an_unencodable_token():
    """The second defence, for a client built without `_client`'s check."""
    client = ServiceClient("http://testserver", "tokén-secret",
                           http=httpx.Client(transport=_failing(AssertionError("sent"))))
    with pytest.raises(Unreachable) as e:
        client.tiers(["flash"])
    assert str(e.value) == HEADER_TOKEN


def test_the_unknown_error_fallback_redacts_the_token_and_any_bearer_value():
    class Odd(httpx.TransportError):
        pass

    reason = explain(Odd("broke while sending Authorization: Bearer abc.def and tok-123"),
                     secret="tok-123")
    assert "abc.def" not in reason and "tok-123" not in reason
    assert reason.startswith("no answer: ")


def test_an_unknown_failure_still_says_more_than_a_class_name():
    class Odd(httpx.TransportError):
        pass

    reason = explain(Odd(""))
    assert reason != "Odd" and reason


# ------------------------------------------------------------------ logging (issue 156)
@pytest.fixture
def _http_loggers():
    names = ("httpx", "httpcore")
    levels = {n: logging.getLogger(n).level for n in names}
    yield names
    for n, level in levels.items():
        logging.getLogger(n).setLevel(level)


def _main_check(tmp_path, monkeypatch, *flags) -> dict:
    cfg = tmp_path / "agent.yml"
    cfg.write_text("service: http://127.0.0.1:1\n", "utf-8")
    seen: dict = {}

    def stub(cfg, secrets, *a, **k):
        seen.update({n: logging.getLogger(n).isEnabledFor(logging.INFO)
                     for n in ("httpx", "httpcore")})
        return 0
    monkeypatch.setattr(cli, "cmd_check", stub)
    assert cli.main([*flags, "--config", str(cfg), "check"]) == 0
    return seen


def test_check_keeps_httpx_request_lines_out_unless_verbose(tmp_path, monkeypatch,
                                                            _http_loggers):
    assert _main_check(tmp_path, monkeypatch) == {"httpx": False, "httpcore": False}
    assert _main_check(tmp_path, monkeypatch, "-v") == {"httpx": True, "httpcore": True}


@pytest.mark.parametrize("args,stubbed", [
    (["run"], "cmd_run"), (["run", "--execute"], "cmd_run"),
    (["init-tier", "flash"], "cmd_init_tier"), (["ready", "m", "--", "engine"], "cmd_ready"),
])
def test_every_subcommand_keeps_httpx_lines_out_unless_verbose_and_its_own_info_lines(
        tmp_path, monkeypatch, request, _http_loggers, args, stubbed):
    """Decided 2026-12-14 (issue 156): `run` too, and every other subcommand; the agent's
    own INFO lines stay."""
    cfg = tmp_path / "agent.yml"
    cfg.write_text("service: http://127.0.0.1:1\n", "utf-8")
    # Under pytest the root logger already has handlers, so main's basicConfig does not
    # set its level: set INFO as basicConfig would outside tests.
    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.INFO)     # setLevel, not setattr: it clears the loggers' caches
    request.addfinalizer(lambda: root.setLevel(before))

    def go(*flags) -> dict:
        seen: dict = {}

        def stub(*a, **k):
            seen.update({n: logging.getLogger(n).isEnabledFor(logging.INFO)
                         for n in ("httpx", "httpcore", "modelharbor.agent")})
            return 0
        monkeypatch.setattr(cli, stubbed, stub)
        assert cli.main([*flags, "--config", str(cfg), *args]) == 0
        return seen

    assert go() == {"httpx": False, "httpcore": False, "modelharbor.agent": True}
    assert go("-v") == {"httpx": True, "httpcore": True, "modelharbor.agent": True}


def test_one_failing_tier_fails_the_check(tmp_path, capsys):
    _tier(tmp_path)
    cfg = _cfg(tmp_path)
    cfg.tiers["gone"] = TierPath(tmp_path / "nowhere")
    service = _service()
    service.info["gone"] = {"folder": "models", "marker_id": "x", "folders": []}
    code, out = _check(capsys, cfg, service)
    assert code == 1 and out.count("state:         reached") == 1


def test_main_exits_2_on_a_config_error(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "missing.yml"), "check"]) == 2


# ------------------------------------------------------------------ the drive-letter hint
@pytest.mark.parametrize("root,there,windows,hinted", [
    ("M:\\", False, True, True),
    ("m:/models", False, True, True),
    ("\\\\?\\M:\\", False, True, True),
    ("M:\\", True, True, False),                    # the drive is there in this session
    ("M:\\", False, False, False),                  # not Windows
    ("\\\\nas.example.lan\\models-flash", False, True, False),   # a network path
    ("/Volumes/models", False, True, False),
])
def test_the_drive_letter_hint(root, there, windows, hinted):
    hint = drive_letter_hint(root, there, windows)
    assert (hint is not None) == hinted
    if hinted:
        assert hint.startswith("M: is not there in this logon session")
        assert "logon session that mapped it" in hint and "\\\\host\\share" in hint


def _free_letter() -> str | None:
    for letter in reversed(string.ascii_uppercase):
        if not Path(f"{letter}:\\").exists():
            return letter
    return None


def test_check_gives_the_hint_for_a_drive_letter_root_that_is_not_there(tmp_path, capsys,
                                                                       monkeypatch):
    letter = _free_letter() if os.name == "nt" else "M"
    if letter is None:
        pytest.skip("every drive letter is in use")
    monkeypatch.setattr(cli, "_on_windows", lambda: True)
    cfg = AgentConfig(service="http://testserver", name="ai-01",
                      tiers={"flash": TierPath(Path(f"{letter}:\\"))})
    code, out = _check(capsys, cfg, _service())
    assert code == 1
    assert _line(out, "state").startswith("not there")
    assert _line(out, "hint").startswith(f"{letter}: is not there in this logon session")
    monkeypatch.setattr(cli, "_on_windows", lambda: False)
    _, out = _check(capsys, cfg, _service())
    assert "hint:" not in out


# ------------------------------------------------------------------ no engine listed (309)
LLAMA = {"name": "llama", "type": "llama-server", "url": "http://127.0.0.1:8002"}


def _engine_warnings(out: str) -> list[str]:
    return [line for line in out.splitlines() if "warning:" in line and "engine" in line]


def test_the_serving_tier_with_no_engine_listed_is_a_warning_not_a_failure(tmp_path, capsys):
    _tier(tmp_path)
    code, out = _check(capsys, _cfg(tmp_path), _service(serving=True))
    assert code == 0
    assert len(_engine_warnings(out)) == 1
    assert "lists no engine" in _engine_warnings(out)[0]


@pytest.mark.parametrize("case", ["engine listed", "read-only here", "read-only on the page",
                                  "another tier", "older service"])
def test_no_engine_warning_where_it_says_nothing(tmp_path, capsys, case):
    _tier(tmp_path)
    cfg = _cfg(tmp_path, read_only=case == "read-only here")
    if case == "engine listed":
        cfg.engines.append(LLAMA)
    answer = {"serving": case != "another tier", "read_only": case == "read-only on the page"}
    if case == "older service":
        del answer["serving"]
    code, out = _check(capsys, cfg, _service(**answer))
    assert code == 0 and _engine_warnings(out) == []


def test_no_engine_warning_while_the_service_does_not_answer(tmp_path, capsys):
    _tier(tmp_path)
    code, out = _check(capsys, _cfg(tmp_path), FakeService(down=True))
    assert code == 1 and _engine_warnings(out) == []
