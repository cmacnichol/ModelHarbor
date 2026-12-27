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


def _yaml_reason(e: yaml.YAMLError) -> str:
    """A YAML error in one line: where, and what the parser expected."""
    mark = getattr(e, "problem_mark", None) or getattr(e, "context_mark", None)
    where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
    what = " ".join(str(getattr(e, "problem", None) or e).split())
    return f"not valid YAML{where}: {what}"


def _kind(value: object) -> str:
    return {list: "a list", dict: "a mapping", bool: "true or false", int: "a number",
            float: "a number", type(None): "empty"}.get(type(value), type(value).__name__)


def _flag(path: Path, owner: dict, key: str, where: str = "") -> bool:
    """A true/false setting: anything else is refused, so a quoted "false" is not true."""
    value = owner.get(key, False)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ConfigError(f"`{key}`{where} in {path} must be true or false, not "
                          f"{_kind(value)}")
    return value


def _text(value: object) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def client_address(value: object) -> str | None:
    """`client_url` of an engine, or None when it cannot be shown to everyone who may open
    the Engines page: anything but an http(s) address with a host and no user name, password
    or query (either may carry a key)."""
    text = str(value).strip() if _text(value) else ""
    try:
        url = urlparse(text)
        host = url.hostname
    except ValueError:
        return None
    plain = url.scheme in ("http", "https") and host and not (
        "@" in url.netloc or url.query or url.fragment)
    return text if plain and len(text) <= 500 else None


def _engines(path: Path, value: object) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError(f"`engines` in {path} must be a list of engines, not "
                          f"{_kind(value)}")
    for i, engine in enumerate(value, 1):
        if not isinstance(engine, dict):
            raise ConfigError(f"engine {i} in `engines` of {path} must be a mapping, not "
                              f"{_kind(engine)}")
        name = engine.get("name")
        label = f"engine {name}" if _text(name) else f"engine {i}"
        for key in ("name", "type", "url"):
            if not _text(engine.get(key)) or not str(engine.get(key)).strip():
                raise ConfigError(f"`{key}` of {label} in {path} is missing or not text")
        if engine.get("models") is not None and not isinstance(engine["models"], dict):
            raise ConfigError(f"`models` of {label} in {path} must be a mapping, not "
                              f"{_kind(engine['models'])}")
        folder = engine.get("model_dir")
        if folder is not None and not (_text(folder) and Path(str(folder)).is_absolute()):
            raise ConfigError(f"`model_dir` of {label} in {path} must be the full path of the "
                              "folder the engine was given")
        if engine.get("client_url") is not None and not client_address(engine["client_url"]):
            raise ConfigError(f"`client_url` of {label} in {path} must be an http(s) address "
                              "without a user name, password or query")
        if engine.get("restrictions") is not None and not _text(engine["restrictions"]):
            raise ConfigError(f"`restrictions` of {label} in {path} must be text, not "
                              f"{_kind(engine['restrictions'])}")
    doors = {str(e["name"]).strip() for e in value if e["type"] == "berth"}
    for engine in value:
        door = engine.get("front_door")
        if door is not None and (engine["type"] == "berth" or not _text(door)
                                 or str(door).strip() not in doors):
            raise ConfigError(f"`front_door` of engine {engine['name']} in {path} must name an "
                              "engine of type berth in the same list")
    return list(value)


def load_config(path: Path | None = None) -> AgentConfig:
    """Every reason it cannot be read or used is a ConfigError of one line naming the file
    and the key (and the line, for YAML that does not parse): each command prints it and
    exits 2 (issue 177)."""
    path = path or default_config_path()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    except UnicodeDecodeError:
        raise ConfigError(f"cannot read {path}: it is not UTF-8 text") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: {_yaml_reason(e)}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the file must be a mapping of settings "
                          f"(`service:`, `tiers:` ...), not {_kind(data)}")
    for key in ("service", "name"):
        if data.get(key) is not None and not _text(data[key]):
            raise ConfigError(f"`{key}` in {path} must be text, not {_kind(data[key])}")
    service = str(data.get("service") or "").rstrip("/")
    url = urlparse(service)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ConfigError(f"`service` in {path} must be the service's http(s) address")
    allow_http = _flag(path, data, "allow_http")
    if url.scheme == "http" and not _loopback(url.hostname) and not allow_http:
        raise ConfigError(f"`service` is plain http to {url.hostname}; use https, or set "
                          "`allow_http: true` to accept that the token travels unencrypted")
    given_tiers = data.get("tiers")
    if given_tiers is not None and not isinstance(given_tiers, dict):
        raise ConfigError(f"`tiers` in {path} must be a mapping of tier names to roots, not "
                          f"{_kind(given_tiers)}")
    tiers: dict[str, TierPath] = {}
    for name, value in (given_tiers or {}).items():
        if isinstance(value, dict):
            # `root:`, or `path:` as before protocol 5 (the value is the root either way).
            key = "root" if "root" in value else "path"
            given = value.get(key)
            if not given:
                raise ConfigError(f"tier {name} in {path} needs `root`: the tier's root on "
                                  "this host")
            if not _text(given):
                raise ConfigError(f"`{key}` of tier {name} in {path} must be a folder, not "
                                  f"{_kind(given)}")
            where = f" of tier {name}"
            tiers[str(name)] = TierPath(Path(str(given)), _flag(path, value, "mount", where),
                                        _flag(path, value, "read_only", where))
        elif _text(value) and str(value).strip():
            tiers[str(name)] = TierPath(Path(str(value)))
        else:
            raise ConfigError(f"tier {name} in {path} must be its root folder or a mapping "
                              f"with `root:`, not {_kind(value)}")
    listen = data.get("ready_listen")
    return AgentConfig(service=service, name=str(data.get("name") or ""), tiers=tiers,
                       engines=_engines(path, data.get("engines")), allow_http=allow_http,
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
        except UnicodeDecodeError:
            # Fixed words: the decoder's own message quotes a byte of the file (the token).
            warnings.append(f"cannot read {TOKEN_FILE_ENV} ({p}): it is not UTF-8 text")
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
