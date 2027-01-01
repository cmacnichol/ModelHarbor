"""Settings: harbor.yml (MODELHARBOR_CONFIG, or the home folder's config/harbor.yml) plus
secrets from the environment."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.engine import make_url

from modelharbor.listen import is_loopback, parse_host, parse_origin

REPO_ROOT = Path(__file__).resolve().parents[3]
GB = 1_000_000_000
HOME_ENV = "MODELHARBOR_HOME"
CONFIG_ENV = "MODELHARBOR_CONFIG"


def in_checkout() -> bool:
    """Running from a source checkout (`uv run` in backend/), not an installed package."""
    return (REPO_ROOT / "backend" / "pyproject.toml").exists()


def home_dir() -> Path:
    """The folder holding config/harbor.yml and the default SQLite database (data/).
    MODELHARBOR_HOME; else the checkout's root; else ~/.modelharbor for an installed package."""
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env)
    return REPO_ROOT if in_checkout() else Path.home() / ".modelharbor"


class TierConfig(BaseModel):
    """Initial tiers, used only to seed an empty database; tiers are managed in the UI."""

    name: str
    level: int = Field(ge=1, le=10)  # 1 = hottest
    # serving | ready | archive. Unset: the hottest tier serves, the rest are ready.
    role: Literal["serving", "ready", "archive"] | None = None
    host: str
    # The folder that holds the tier's models, relative to each machine's root for the
    # tier (default `models`); the same on every host (docs/host-agent.md, "Tier paths").
    folder: str | None = None
    # Before tier folders: the absolute model folder. Seeding splits it (last part -> the
    # folder, the rest -> the local root kept in the database), as the upgrade does.
    root: str | None = None
    # The built-in local agent does this tier's file work, opening its local root (see
    # `local_roots`) joined with the folder. Changed afterwards on the Tiers page.
    local_agent: bool = False
    budget_gb: float | None = None
    high_water: float = 0.90
    low_water: float = 0.80


class HardwareConfig(BaseModel):
    host: str = "ai-01"
    memory_gb: float = 128
    memory_budget_gb: float = 96


class PolicyConfig(BaseModel):
    idle_days: int = 14


class UpdatesConfig(BaseModel):
    """The update check (docs/tiering.md, "Updates")."""

    # Hours between checks of one artifact; the default for Settings' update interval.
    # 0: only when asked.
    check_hours: float = Field(default=24, ge=0, le=8760)


class HuggingFaceConfig(BaseModel):
    endpoint: str = "https://huggingface.co"


class SourcesConfig(BaseModel):
    huggingface: HuggingFaceConfig = Field(default_factory=HuggingFaceConfig)


class RegistryConfig(BaseModel):
    """Provisioning repo holding storage/models.yml and storage/models.lock.json."""

    repo: str | None = None


class LLMConfig(BaseModel):
    base_url: str = "http://localhost:4000/v1"
    model: str = "automation-fast"
    timeout_s: float = 60
    enabled: bool = True


class ModelKnotsConfig(BaseModel):
    """ModelKnots, which measures the models (optional). Its token comes from the environment."""

    url: str | None = None      # where this service reads it; unset: there is none
    ui_url: str | None = None   # where a browser opens it, if that is another address
    timeout_s: float = Field(default=5, gt=0, le=60)

    @field_validator("url", "ui_url")
    @classmethod
    def _address(cls, v: str | None) -> str | None:
        if not v:
            return None
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.query \
                or parts.fragment or parts.username is not None:
            raise ValueError("an address is http://host:port or https://host, without a login")
        return v.rstrip("/")


def safe_address(url: str) -> bool:
    """An https address, or an http one on this machine: a code or a key sent there is not
    readable on the way."""
    parts = urlsplit(url)
    return bool(parts.hostname) and parts.username is None and (
        parts.scheme == "https" or parts.scheme == "http" and is_loopback(parts.hostname))


class OidcConfig(BaseModel):
    """Signing in with an OpenID Connect provider (optional). The browser then signs in instead
    of asking for the admin token; other programs keep using that token. The client secret comes
    from the environment (MODELHARBOR_OIDC_CLIENT_SECRET)."""

    issuer: str                 # the provider's issuer address, as its discovery document says it
    client_id: str = Field(min_length=1)
    # The address the UI is opened at. The provider must allow this redirect address:
    # `<public_url>/api/auth/callback`.
    public_url: str
    allowed_group: str = Field(min_length=1)    # only members of this group may sign in
    groups_claim: str = "groups"                # the claim that lists a person's groups
    scopes: list[str] = Field(default_factory=lambda: ["openid", "profile"])
    # How long a session lasts. Someone taken out of the group keeps theirs until it ends.
    session_hours: float = Field(default=8, gt=0, le=720)

    @field_validator("issuer")
    @classmethod
    def _issuer(cls, v: str) -> str:
        if not safe_address(v) or urlsplit(v).query or urlsplit(v).fragment:
            raise ValueError("issuer is an https address (http only on this machine)")
        return v

    @field_validator("public_url")
    @classmethod
    def _public_url(cls, v: str) -> str:
        v = v.removesuffix("/")
        if parse_origin(v) is None or not safe_address(v):
            raise ValueError("public_url is scheme, name and port only, and https "
                             "(https://harbor.example.lan; http only on this machine)")
        return v

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, v: list[str]) -> list[str]:
        return v if "openid" in v else ["openid", *v]


class DownloadsConfig(BaseModel):
    # Download staging: a folder per job, relative to the destination tier's root so the
    # final move is a rename on one filesystem. Never a folder an engine reads.
    staging_dir: str = ".modelharbor-staging"


class JobsConfig(BaseModel):
    interval_s: float = 30  # how often assignments are re-checked and local jobs run
    # Found models matched per worker pass, at most; the rest wait for the next pass, so a
    # scan that finds thousands neither holds the pass nor floods the source (issue 155).
    match_per_pass: int = Field(default=5, ge=1)


class AgentsConfig(BaseModel):
    """Host agents (docs/host-agent.md). Each value is sent to agents with `hello`."""

    ping_interval_s: float = 30     # three missed pings make an agent inactive
    poll_interval_s: float = 10     # how often an idle agent asks for a job
    lease_s: float = 600            # a claim without ping or progress for this long expires
    engine_interval_s: float = 15   # how often an agent reads its engines
    max_backoff_s: float = 900      # longest wait before a released job is handed out again
    # Agents below this are refused (`426`). Never below spec.MIN_PROTOCOL (5): an older
    # agent reads a tier's path as the model folder itself.
    min_protocol: int = 5
    # The public repository: the sidebar links to it, the release check reads its version
    # tags, and the Agents page sends someone installing an agent to it (issue 143), at the
    # git tag of the release this service runs. With no tag that page points at the default
    # branch and says so.
    repo_url: str = "https://github.com/cmacnichol/ModelHarbor"
    release_tag: str | None = None


class EngineConfig(BaseModel):
    """One engine on the service's own machine, watched by the local agent (step 10)."""

    name: str
    type: str
    url: str
    loads: Literal["itself", "at-start"] | None = None
    profile: str | None = None
    models: dict[str, str] = Field(default_factory=dict)  # engine id -> tier-relative folder
    key_env: str | None = None  # the environment variable holding its admin key
    config: str | None = None   # llama-swap: its config file, read for each model's `cmd`
    model_dir: str | None = None  # mlx-serve: the folder it was given as --model-dir
    ui_url: str | None = None   # its web UI, linked on the Engines page (issue 139)
    # the `berth` engine in this list that it is behind; an oMLX is then never refreshed here.
    # From Berth 1.0.0rc2 on, such an engine needs no entry; without one its tokens are not
    # counted and the folders oMLX lists are not seen
    front_door: str | None = None
    client_url: str | None = None  # the address clients may use, if any; only shown
    restrictions: str | None = None  # who may use it and how, in your own words; only shown


class Settings(BaseModel):
    database_url: str = "sqlite:///data/modelharbor.db"
    downloads: DownloadsConfig = Field(default_factory=DownloadsConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    hardware: HardwareConfig = Field(default_factory=HardwareConfig)
    tiers: list[TierConfig] = Field(default_factory=list)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    updates: UpdatesConfig = Field(default_factory=UpdatesConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    registry: RegistryConfig = Field(default_factory=RegistryConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    modelknots: ModelKnotsConfig = Field(default_factory=ModelKnotsConfig)
    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    oidc: OidcConfig | None = None      # sign-in for the browser; unset: there is none
    engines: list[EngineConfig] = Field(default_factory=list)
    # The local agent's root per tier name on this machine (a local folder or a mount
    # point); the model folder it opens is the root joined with the tier's folder. Overrides
    # the root kept in the database at the upgrade (docs/host-agent.md, "Tier paths").
    local_roots: dict[str, str] = Field(default_factory=dict)
    # The names and addresses this service is reached by, without scheme or port, as browsers,
    # host agents, other clients and a reverse proxy send them in `Host`. A request under any
    # other is refused (403); `localhost` and the loopback addresses are always known. Empty: a
    # service listening on the network, or behind a single-sign-on proxy, answers to every name
    # and warns at start; any other answers to the loopback names only.
    # MODELHARBOR_ALLOWED_HOSTS (comma-separated) overrides it.
    allowed_hosts: list[str] = Field(default_factory=list)
    # Origins (scheme, name and port, such as `https://harbor.example.lan`) whose pages may
    # change things, besides the service's own page. Needed when a reverse proxy does not pass
    # on the original `Host`: then the address the UI is opened at.
    # MODELHARBOR_ALLOWED_ORIGINS (comma-separated) overrides it.
    allowed_origins: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _allowed_from_environment(cls, data: Any) -> Any:
        """For an install without a harbor.yml, such as a container."""
        if isinstance(data, dict):
            for key, value in (("allowed_hosts", os.environ.get("MODELHARBOR_ALLOWED_HOSTS")),
                               ("allowed_origins",
                                os.environ.get("MODELHARBOR_ALLOWED_ORIGINS"))):
                if value:
                    data = data | {key: [v for v in map(str.strip, value.split(",")) if v]}
        return data

    # An entry that could never match would lock its user out without a word, so it is an error.
    @field_validator("allowed_hosts")
    @classmethod
    def _host_names(cls, value: list[str]) -> list[str]:
        out = []
        for entry in value:
            host = parse_host(entry) or parse_host(f"[{entry}]")   # an IPv6 address
            if host is None or host[1] is not None:
                raise ValueError(f"allowed_hosts: {entry!r} is not a host name or address; "
                                 "write it without scheme, port or path (harbor.example.lan)")
            out.append(host[0])
        return out

    @field_validator("allowed_origins")
    @classmethod
    def _origins(cls, value: list[str]) -> list[str]:
        out = [entry.removesuffix("/") for entry in value]
        for entry in out:
            if parse_origin(entry) is None:
                raise ValueError(f"allowed_origins: {entry!r} is not an origin; write scheme, "
                                 "name and port only (https://harbor.example.lan)")
        return out

    # Secrets: environment only, never config files or CLI arguments.
    @property
    def hf_token(self) -> str | None:
        return os.environ.get("HF_TOKEN") or None

    @property
    def llm_api_key(self) -> str | None:
        return os.environ.get("MODELHARBOR_LLM_API_KEY") or None

    @property
    def modelknots_token(self) -> str | None:
        """The one that ModelKnots has as MODELKNOTS_API_TOKEN. It only reads."""
        return os.environ.get("MODELHARBOR_MODELKNOTS_TOKEN") or None

    @property
    def admin_token(self) -> str | None:
        """When set, every route that is not a read requires it or a signed-in browser, with a
        few listed exceptions (api/auth.py)."""
        return os.environ.get("MODELHARBOR_ADMIN_TOKEN") or None

    @property
    def oidc_client_secret(self) -> str | None:
        return os.environ.get("MODELHARBOR_OIDC_CLIENT_SECRET") or None

    @property
    def behind_sso_proxy(self) -> bool:
        """MODELHARBOR_BEHIND_SSO_PROXY: the service sits behind a reverse proxy with single
        sign-on, which lets it listen beyond loopback without an admin token."""
        value = os.environ.get("MODELHARBOR_BEHIND_SSO_PROXY", "").strip().lower()
        return value in ("1", "true", "yes", "on")


def config_path() -> Path:
    """MODELHARBOR_CONFIG; else <home>/config/harbor.yml. A checkout (with no MODELHARBOR_HOME)
    without one falls back to the example; otherwise a missing file means the defaults."""
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env)
    local = home_dir() / "config" / "harbor.yml"
    if local.exists() or os.environ.get(HOME_ENV) or not in_checkout():
        return local
    return REPO_ROOT / "config" / "harbor.example.yml"


def config_source() -> str:
    """One line for the start-up log (issue 99): the locations checked, in order, and the
    file read or that the defaults are used. Paths only, never the file's content."""
    path = config_path()
    if os.environ.get(CONFIG_ENV):
        if path.exists():
            return f"config: reading {path} (named by {CONFIG_ENV})"
        return f"config: no file at {path} (named by {CONFIG_ENV}); using the defaults"
    local = home_dir() / "config" / "harbor.yml"
    if path == local and path.exists():
        return f"config: reading {path} ({CONFIG_ENV} is not set)"
    looked = f"{CONFIG_ENV} is not set and there is no file at {local}"
    if path != local:
        return f"config: {looked}; reading the example {path}"
    return f"config: {looked}; using the defaults"


def load_settings(path: Path | None = None) -> Settings:
    path = path or config_path()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    settings = Settings.model_validate(data or {})
    # A database password is a secret: never in the config file. It comes from the
    # environment, as PGPASSWORD or in a whole URL in MODELHARBOR_DATABASE_URL.
    if "database_url" in (data or {}) and make_url(settings.database_url).password:
        raise ValueError(f"{path}: database_url holds a password; set it in the environment "
                         "(PGPASSWORD, or the whole URL in MODELHARBOR_DATABASE_URL)")
    settings.database_url = os.environ.get("MODELHARBOR_DATABASE_URL") or settings.database_url
    # Resolve a relative SQLite path against the home folder so the DB lands in its data/.
    prefix = "sqlite:///"
    if settings.database_url.startswith(prefix):
        db = Path(settings.database_url.removeprefix(prefix))
        if not db.is_absolute():
            db = home_dir() / db
            db.parent.mkdir(parents=True, exist_ok=True)
            settings.database_url = prefix + db.as_posix()
    return settings


@lru_cache
def get_settings() -> Settings:
    return load_settings()
