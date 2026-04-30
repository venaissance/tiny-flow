"""Skill discovery + pending-skill confirmation endpoints.

The frontend uses these to render the "skills awaiting your review"
queue and to act on each entry.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.skills.pending import confirm_skill, list_pending, reject_skill

logger = logging.getLogger(__name__)
router = APIRouter()


class SkillNameRequest(BaseModel):
    name: str


@router.get("/skills/pending")
async def get_pending_skills():
    return {"items": list_pending()}


@router.post("/skills/confirm")
async def post_confirm_skill(req: SkillNameRequest):
    result = confirm_skill(req.name)
    if result["status"] == "not_found":
        raise HTTPException(status_code=404, detail=result)
    if result["status"] == "conflict":
        raise HTTPException(status_code=409, detail=result)
    return result


@router.post("/skills/reject")
async def post_reject_skill(req: SkillNameRequest):
    result = reject_skill(req.name)
    if result["status"] == "not_found":
        raise HTTPException(status_code=404, detail=result)
    return result
