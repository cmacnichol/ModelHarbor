"""Settings the user changes at run time. Config supplies the defaults; the database wins."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from modelharbor import release
from modelharbor.api import deps
from modelharbor.catalog.models import Setting
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.llm import provider
from modelharbor.llm.client import LLMClient
from modelharbor.sources.variants import FIT_OVERHEAD, FITS_BELOW

router = APIRouter(prefix="/api/settings", tags=["settings"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]

HARDWARE_KEY = "hardware"


class Hardware(BaseModel):
    """Memory of the inference host, which decides the fit badge."""

    memory_gb: float = Field(gt=0, le=4096)         # installed (unified memory or VRAM)
    memory_budget_gb: float = Field(gt=0, le=4096)  # usable for weights and KV cache
    # manual: typed in. config: the default from the config file, never changed here.
    # detected: reported by an agent (not built yet).
    source: Literal["manual", "config", "detected"] = "manual"


class HardwareIn(BaseModel):
    memory_gb: float = Field(gt=0, le=4096)
    memory_budget_gb: float = Field(gt=0, le=4096)


MCP_ASSISTANT_KEY = "mcp_assistant"


class McpAssistant(BaseModel):
    """What notes and tags leave ModelHarbor through, and whether an MCP client may report
    usage.

    A database without this row (every install from before it) gets these defaults, so
    usage reports from MCP clients are off after an upgrade. A row saved before tags
    existed takes each tags switch from the notes switch beside it, so an upgrade sends no
    tags where the user had turned notes off.
    """

    mcp_notes: bool = True        # the MCP server's model list includes each model's note
    assistant_notes: bool = True  # the assistant's prompt includes Library models' notes
    mcp_tags: bool = True         # as mcp_notes, for the user's tags
    assistant_tags: bool = True   # as assistant_notes, for the user's tags
    mcp_usage: bool = False       # a usage report with source "mcp" counts (else refused)

    @model_validator(mode="before")
    @classmethod
    def _tags_follow_notes(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {to: data[of] for of, to in (("mcp_notes", "mcp_tags"),
                                            ("assistant_notes", "assistant_tags"))
                if of in data} | data


class LLMProviderOut(BaseModel):
    """The provider the assistant's LLM calls go to, and where each value comes from."""

    base_url: str
    model: str            # a model or workload name
    timeout_s: float
    enabled: bool         # llm.enabled in harbor.yml; not changed here
    # manual: saved in Settings, overriding the file. config: harbor.yml's `llm:` section.
    source: Literal["manual", "config"]
    file: provider.ProviderValues   # harbor.yml's values, what Reset goes back to
    key_env: str          # the environment variable holding the key; the key is never sent
    key_set: bool


class SettingsOut(BaseModel):
    hardware: Hardware
    host: str
    fit_overhead: float  # a variant needs its size times this
    fits_below: float    # "fits" when the need is at most this share of the budget
    mcp_assistant: McpAssistant
    llm: LLMProviderOut
    release_check: bool  # the weekly release check is on (off by default)


class ReleaseCheck(BaseModel):
    enabled: bool


def llm_provider(session: Session, request: Request) -> LLMProviderOut:
    file_cfg = request.app.state.llm.cfg   # built from harbor.yml at start
    cfg = provider.effective(session, file_cfg)
    return LLMProviderOut(
        base_url=cfg.base_url, model=cfg.model, timeout_s=cfg.timeout_s, enabled=cfg.enabled,
        source="manual" if provider.saved(session) is not None else "config",
        file=provider.file_values(file_cfg), key_env=provider.KEY_ENV,
        key_set=request.app.state.llm.key_set)


def mcp_assistant(session: Session) -> McpAssistant:
    row = session.get(Setting, MCP_ASSISTANT_KEY)
    return McpAssistant(**row.value) if row is not None else McpAssistant()


def hardware(session: SessionDep, cfg: SettingsDep) -> Hardware:
    """The memory budget in force: what the user saved, else the config default."""
    row = session.get(Setting, HARDWARE_KEY)
    if row is not None:
        return Hardware(**row.value)
    return Hardware(memory_gb=cfg.hardware.memory_gb,
                    memory_budget_gb=cfg.hardware.memory_budget_gb, source="config")


HardwareDep = Annotated[Hardware, Depends(hardware)]


@router.get("", response_model=SettingsOut)
def get_settings(hw: HardwareDep, cfg: SettingsDep, session: SessionDep,
                 request: Request) -> SettingsOut:
    return SettingsOut(hardware=hw, host=cfg.hardware.host,
                       fit_overhead=FIT_OVERHEAD, fits_below=FITS_BELOW,
                       mcp_assistant=mcp_assistant(session),
                       llm=llm_provider(session, request),
                       release_check=release.enabled(session))


@router.put("/release-check", response_model=ReleaseCheck)
def set_release_check(body: ReleaseCheck, session: SessionDep,
                      request: Request) -> ReleaseCheck:
    """Turn the weekly release check on or off. The worker reads the tags, not this
    request."""
    release.set_enabled(session, body.enabled)
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.wake()
    return body


# The assistant's provider. Saving, resetting and testing are not reads, so with an admin
# token set each needs it (api/auth.py); the key itself is never stored or sent back.
@router.put("/llm", response_model=LLMProviderOut)
def set_llm(body: provider.ProviderValues, session: SessionDep,
            request: Request) -> LLMProviderOut:
    provider.save(session, body)
    return llm_provider(session, request)


@router.delete("/llm", response_model=LLMProviderOut)
def reset_llm(session: SessionDep, request: Request) -> LLMProviderOut:
    """Forget the saved values and go back to harbor.yml's."""
    provider.reset(session)
    return llm_provider(session, request)


@router.post("/llm/test", response_model=provider.ProviderTest)
def test_llm(llm: Annotated[LLMClient, Depends(deps.llm)]) -> provider.ProviderTest:
    """`GET /models` on the provider in force (saved values over harbor.yml). It passes when
    the call succeeds and the configured model or workload name is listed."""
    return llm.check()


@router.put("/mcp-assistant", response_model=McpAssistant)
def set_mcp_assistant(body: McpAssistant, session: SessionDep) -> McpAssistant:
    row = session.get(Setting, MCP_ASSISTANT_KEY)
    if row is None:
        session.add(Setting(key=MCP_ASSISTANT_KEY, value=body.model_dump()))
    else:
        row.value = body.model_dump()
    session.commit()
    return body


@router.put("/hardware", response_model=Hardware)
def set_hardware(body: HardwareIn, session: SessionDep) -> Hardware:
    if body.memory_budget_gb > body.memory_gb:
        raise HTTPException(422, "the budget cannot be larger than the installed memory")
    hw = Hardware(**body.model_dump(), source="manual")
    row = session.get(Setting, HARDWARE_KEY)
    if row is None:
        session.add(Setting(key=HARDWARE_KEY, value=hw.model_dump()))
    else:
        row.value = hw.model_dump()
    session.commit()
    return hw


@router.delete("/hardware", response_model=Hardware)
def reset_hardware(session: SessionDep, cfg: SettingsDep) -> Hardware:
    """Forget the saved values and go back to the config default."""
    row = session.get(Setting, HARDWARE_KEY)
    if row is not None:
        session.delete(row)
        session.commit()
    return hardware(session, cfg)
