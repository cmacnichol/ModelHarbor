"""Settings the user changes at run time. Config supplies the defaults; the database wins."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.catalog.models import Setting
from modelharbor.config import Settings
from modelharbor.db import get_session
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
    """What notes leave ModelHarbor through, and whether an MCP client may report usage.

    A database without this row (every install from before it) gets these defaults, so
    usage reports from MCP clients are off after an upgrade.
    """

    mcp_notes: bool = True        # the MCP server's model list includes each model's note
    assistant_notes: bool = True  # the assistant's prompt includes Library models' notes
    mcp_usage: bool = False       # a usage report with source "mcp" counts (else refused)


class SettingsOut(BaseModel):
    hardware: Hardware
    host: str
    fit_overhead: float  # a variant needs its size times this
    fits_below: float    # "fits" when the need is at most this share of the budget
    mcp_assistant: McpAssistant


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
def get_settings(hw: HardwareDep, cfg: SettingsDep, session: SessionDep) -> SettingsOut:
    return SettingsOut(hardware=hw, host=cfg.hardware.host,
                       fit_overhead=FIT_OVERHEAD, fits_below=FITS_BELOW,
                       mcp_assistant=mcp_assistant(session))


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
