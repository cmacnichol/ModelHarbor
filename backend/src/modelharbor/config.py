"""Settings: config/harbor.yml (or MODELHARBOR_CONFIG) plus secrets from the environment."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[3]
GB = 1_000_000_000


class TierConfig(BaseModel):
    """Initial tiers, used only to seed an empty database; tiers are managed in the UI."""

    name: str
    level: int = Field(ge=1, le=10)  # 1 = hottest
    # serving | ready | archive. Unset: the hottest tier serves, the rest are ready.
    role: Literal["serving", "ready", "archive"] | None = None
    host: str
    root: str
    budget_gb: float | None = None
    high_water: float = 0.90
    low_water: float = 0.80


class HardwareConfig(BaseModel):
    host: str = "ai-01"
    memory_gb: float = 128
    memory_budget_gb: float = 96


class PolicyConfig(BaseModel):
    idle_days: int = 14
    schedule: str = "0 3 * * *"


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


class LocalAgentConfig(BaseModel):
    """The agent built into the service. It runs a job only when every tier the job touches
    has this host name, so it never reaches for another machine's storage."""

    # Only the default: the user switches the agent on and off in Settings, and that choice
    # (kept in the database) wins. Ask agent.switch whether it is on, not this field.
    enabled: bool = False
    host: str = "local"
    # Other hosts whose storage is mounted on this machine (for example a NAS share), so
    # this agent can do their file work too.
    also_hosts: list[str] = []

    @property
    def all_hosts(self) -> frozenset[str]:
        """Host names this agent works for when it is on."""
        return frozenset({self.host, *self.also_hosts})


class DownloadsConfig(BaseModel):
    # Download staging: a folder per job, relative to the destination tier's root so the
    # final move is a rename on one filesystem. Never a folder an engine reads.
    staging_dir: str = ".modelharbor-staging"


class JobsConfig(BaseModel):
    interval_s: float = 30  # how often assignments are re-checked and local jobs run


class Settings(BaseModel):
    database_url: str = "sqlite:///data/modelharbor.db"
    local_agent: LocalAgentConfig = Field(default_factory=LocalAgentConfig)
    downloads: DownloadsConfig = Field(default_factory=DownloadsConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    hardware: HardwareConfig = Field(default_factory=HardwareConfig)
    tiers: list[TierConfig] = Field(default_factory=list)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    registry: RegistryConfig = Field(default_factory=RegistryConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)

    # Secrets: environment only, never config files or CLI arguments.
    @property
    def hf_token(self) -> str | None:
        return os.environ.get("HF_TOKEN") or None

    @property
    def llm_api_key(self) -> str | None:
        return os.environ.get("MODELHARBOR_LLM_API_KEY") or None


def config_path() -> Path:
    env = os.environ.get("MODELHARBOR_CONFIG")
    if env:
        return Path(env)
    local = REPO_ROOT / "config" / "harbor.yml"
    return local if local.exists() else REPO_ROOT / "config" / "harbor.example.yml"


def load_settings(path: Path | None = None) -> Settings:
    path = path or config_path()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    settings = Settings.model_validate(data or {})
    # Resolve a relative SQLite path against the repo root so the DB lands in data/.
    prefix = "sqlite:///"
    if settings.database_url.startswith(prefix):
        db = Path(settings.database_url.removeprefix(prefix))
        if not db.is_absolute():
            db = REPO_ROOT / db
            db.parent.mkdir(parents=True, exist_ok=True)
            settings.database_url = prefix + db.as_posix()
    return settings


@lru_cache
def get_settings() -> Settings:
    return load_settings()
