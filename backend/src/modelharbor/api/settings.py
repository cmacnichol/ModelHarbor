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


class SettingsOut(BaseModel):
    hardware: Hardware
    host: str
    fit_overhead: float  # a variant needs its size times this
    fits_below: float    # "fits" when the need is at most this share of the budget


def hardware(session: SessionDep, cfg: SettingsDep) -> Hardware:
    """The memory budget in force: what the user saved, else the config default."""
    row = session.get(Setting, HARDWARE_KEY)
    if row is not None:
        return Hardware(**row.value)
    return Hardware(memory_gb=cfg.hardware.memory_gb,
                    memory_budget_gb=cfg.hardware.memory_budget_gb, source="config")


HardwareDep = Annotated[Hardware, Depends(hardware)]


@router.get("", response_model=SettingsOut)
def get_settings(hw: HardwareDep, cfg: SettingsDep) -> SettingsOut:
    return SettingsOut(hardware=hw, host=cfg.hardware.host,
                       fit_overhead=FIT_OVERHEAD, fits_below=FITS_BELOW)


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
