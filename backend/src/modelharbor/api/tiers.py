"""Tier endpoints. Evaluation returns a proposal; nothing is executed here."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers.policy import OCCUPYING, Trigger, evaluate
from modelharbor.tiers.state import artifact_views, tier_specs

router = APIRouter(prefix="/api/tiers", tags=["tiers"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]


class EvaluateIn(BaseModel):
    kind: Literal["manual", "schedule", "watermark", "demand", "idle"] = "manual"
    aliases: list[str] = []
    op: Literal["promote", "demote"] | None = None
    tier: str | None = None


@router.get("")
def tiers(session: SessionDep, cfg: SettingsDep) -> list[dict]:
    views = artifact_views(session)
    out = []
    for t in tier_specs(cfg):
        used = sum(a.bytes for a in views if a.copies.get(t.name) in OCCUPYING)
        out.append(asdict(t) | {"used_bytes": used})
    return out


@router.post("/evaluate")
def evaluate_trigger(body: EvaluateIn, session: SessionDep, cfg: SettingsDep) -> dict:
    specs = tier_specs(cfg)
    if not specs:
        raise HTTPException(400, "no tiers configured")
    if body.tier and body.tier not in {t.name for t in specs}:
        raise HTTPException(400, f"unknown tier {body.tier}")
    trig = Trigger(body.kind, tuple(body.aliases), body.op, body.tier)
    # Workloads and active engine profiles already count as in use; agents add the models
    # engines report loaded in phase 1.
    prop = evaluate(specs, artifact_views(session), trig, idle_days=cfg.policy.idle_days)
    return asdict(prop)
