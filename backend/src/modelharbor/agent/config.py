"""`agent.yml` and the agent's secrets (docs/host-agent.md, "Tier paths: the tier names a
folder, each agent names its root" and "Connection"). No database or web imports."""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import yaml

from modelharbor.listen import is_loopback

TOKEN_ENV = "MODELHARBOR_AGENT_TOKEN"
TOKEN_FILE_ENV = "MODELHARBOR_AGENT_TOKEN_FILE"
CONFIG_ENV = "MODELHARBOR_AGENT_CONFIG"


class ConfigError(ValueError):
    pass


def default_config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env)
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ModelHarbor/agent.yml")
    if os.name == "nt":
        return Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "ModelHarbor",
                    "agent.yml")
    return Path("/etc/modelharbor/agent.yml")


@dataclass
class TierPath:
    # The tier's root on this host: a local folder or the mount point of a share. The model
    # folder is the root joined with the tier's folder, which the service sends.
    root: Path
    mount: bool = False   # the root must be a mount point (a network share)
    # This agent only reads the tier: no write check, and the service never gives it a job
    # that writes there (docs/host-agent.md, "Read and write checks").
    read_only: bool = False


@dataclass
class AgentConfig:
    service: str
    name: str
    tiers: dict[str, TierPath] = field(default_factory=dict)
    engines: list[dict] = field(default_factory=list)
    allow_http: bool = False
    # Where the daemon (`run`) listens for `modelharbor-agent ready`: a loopback address
    # only, off unless set (docs/host-agent.md, "Making a model ready for llama-swap").
    ready_listen: tuple[str, int] | None = None
    source: Path | None = None

    @property
    def roots(self) -> dict[str, Path]:
        """Each tier's root on this host (not its model folder)."""
        return {name: t.root for name, t in self.tiers.items()}


def _loopback(host: str | None) -> bool:
    return host in ("localhost", "127.0.0.1", "::1") or bool(host and host.startswith("127."))


def parse_listen(value: object, what: str = "ready_listen") -> tuple[str, int]:
    """`127.0.0.1:8770`, `localhost:8770` or `[::1]:8770` as (host, port). Any address that
    is not loopback is refused: the listener has no credential."""
    text = str(value or "").strip()
    host, sep, port = text.rpartition(":")
    if not sep or not host:
        raise ConfigError(f"`{what}` must be host:port on this machine, such as "
                          "127.0.0.1:8770")
    host = host.strip("[]")
    try:
        number = int(port)
    except ValueError:
        raise ConfigError(f"`{what}` has no port number: {text!r}") from None
    if not 0 < number < 65536:
        raise ConfigError(f"`{what}` port {number} is out of range")
    if not is_loopback(host):
        raise ConfigError(f"`{what}` must be a loopback address (127.0.0.1, ::1 or "
                          f"localhost), not {host}: the listener takes no credential")
    return host, number


def load_config(path: Path | None = None) -> AgentConfig:
    path = path or default_config_path()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{path} is not a mapping")
    service = str(data.get("service") or "").rstrip("/")
    url = urlparse(service)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ConfigError(f"`service` in {path} must be the service's http(s) address")
    allow_http = bool(data.get("allow_http"))
    if url.scheme == "http" and not _loopback(url.hostname) and not allow_http:
        raise ConfigError(f"`service` is plain http to {url.hostname}; use https, or set "
                          "`allow_http: true` to accept that the token travels unencrypted")
    tiers: dict[str, TierPath] = {}
    for name, value in (data.get("tiers") or {}).items():
        if isinstance(value, dict):
            # `root:`, or `path:` as before protocol 5 (the value is the root either way).
            given = value.get("root", value.get("path"))
            if not given:
                raise ConfigError(f"tier {name} in {path} needs `root`: the tier's root on "
                                  "this host")
            tiers[str(name)] = TierPath(Path(str(given)), bool(value.get("mount")),
                                        bool(value.get("read_only")))
        else:
            tiers[str(name)] = TierPath(Path(str(value)))
    listen = data.get("ready_listen")
    return AgentConfig(service=service, name=str(data.get("name") or ""), tiers=tiers,
                       engines=list(data.get("engines") or []), allow_http=allow_http,
                       ready_listen=parse_listen(listen) if listen else None, source=path)


@dataclass
class Secrets:
    token: str | None
    origin: str            # where the token came from, for `check`
    warnings: list[str] = field(default_factory=list)


def load_secrets() -> Secrets:
    """The agent token from the environment, or from the file MODELHARBOR_AGENT_TOKEN_FILE
    names. The file may also hold HF_TOKEN and engine keys as KEY=VALUE lines; they are put
    in this process's environment unless already set there."""
    warnings: list[str] = []
    token = os.environ.get(TOKEN_ENV) or None
    origin = TOKEN_ENV if token else "nowhere"
    file = os.environ.get(TOKEN_FILE_ENV)
    if file:
        p = Path(file)
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as e:
            warnings.append(f"cannot read {TOKEN_FILE_ENV} ({p}): {e}")
            text = ""
        if os.name != "nt":
            try:
                if p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                    warnings.append(f"{p} can be read by other accounts; make it mode 600")
            except OSError:
                pass
        lines = [ln.strip() for ln in text.splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        for ln in lines:
            if "=" in ln:
                key, _, value = ln.partition("=")
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key == TOKEN_ENV:
                    if not token:
                        token, origin = value, str(p)
                elif key and key not in os.environ:
                    os.environ[key] = value
            elif not token:
                token, origin = ln, str(p)
    return Secrets(token=token, origin=origin, warnings=warnings)
