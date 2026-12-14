"""The provider the assistant's LLM calls go to: the `llm:` section of harbor.yml, overridden
by the values saved in Settings (docs/adr/0005-ui-settings-override-harbor-yml.md).

One provider: any OpenAI-compatible endpoint, normally the LLM gateway. The key is never
stored here; it comes from MODELHARBOR_LLM_API_KEY in the environment only."""

from __future__ import annotations

from typing import Literal

import httpx
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Setting
from modelharbor.config import LLMConfig

SETTING_KEY = "llm_provider"
KEY_ENV = "MODELHARBOR_LLM_API_KEY"


class ProviderValues(BaseModel):
    """The values Settings may override. `enabled` stays in harbor.yml only."""

    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=200)   # a model or workload name
    timeout_s: float = Field(gt=0, le=600)

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        v = v.strip()
        if not v.lower().startswith(("http://", "https://")) or len(v.split("//", 1)[1]) == 0:
            raise ValueError("the base URL must start with http:// or https://")
        if "@" in v.split("//", 1)[1].split("/", 1)[0]:
            # A user:password@host URL would put a secret in the database.
            raise ValueError("the base URL must not hold a user name or password; the key "
                             f"comes from {KEY_ENV}")
        try:
            # The parser the client uses: a bad port or host would make every assistant
            # call fail when the saved client is built, not here.
            url = httpx.URL(v)
        except httpx.InvalidURL as e:
            raise ValueError(f"the base URL is not valid: {e}") from e
        if not url.host:
            raise ValueError("the base URL has no host")
        return v.rstrip("/")

    @field_validator("model")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("the model or workload name is empty")
        return v


def file_values(cfg: LLMConfig) -> ProviderValues:
    return ProviderValues.model_construct(base_url=cfg.base_url, model=cfg.model,
                                          timeout_s=cfg.timeout_s)


def saved(session: Session) -> ProviderValues | None:
    """The values saved in Settings, or None when harbor.yml is in force."""
    row = session.get(Setting, SETTING_KEY)
    return ProviderValues(**row.value) if row is not None else None


def save(session: Session, values: ProviderValues) -> None:
    row = session.get(Setting, SETTING_KEY)
    if row is None:
        session.add(Setting(key=SETTING_KEY, value=values.model_dump()))
    else:
        row.value = values.model_dump()
    session.commit()


def reset(session: Session) -> None:
    """Forget the saved values: harbor.yml is in force again."""
    row = session.get(Setting, SETTING_KEY)
    if row is not None:
        session.delete(row)
        session.commit()


def effective(session: Session, file_cfg: LLMConfig) -> LLMConfig:
    """The configuration the assistant uses: the saved values over the file's."""
    values = saved(session)
    if values is None:
        return file_cfg
    return file_cfg.model_copy(update=values.model_dump())


# ------------------------------------------------------------------ Test button
TestResult = Literal["ok", "unreachable", "unauthorized", "model_not_listed", "error"]


class ProviderTest(BaseModel):
    ok: bool
    result: TestResult
    message: str
    base_url: str
    model: str
    models: list[str] = Field(default_factory=list)  # names the provider listed (first 100)
