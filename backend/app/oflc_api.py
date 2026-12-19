"""The wage-level calculator (My profile): which OFLC prevailing-wage level a salary reaches for an occupation in a
few places, and so how many entries an H-1B registration would get in the FY2027 wage-weighted lottery.

GET /api/wage-levels?salary=&soc=&places=Austin, TX&places=San Jose, CA[&education=true]
GET /api/wage-levels/occupations?q=data engineer
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app import oflc
from app.auth import current_user
from app.db import get_session
from app.models import User

router = APIRouter()

_SOC = re.compile(r"^\d\d-\d{4}$")


@router.get("/api/wage-levels")
def wage_levels(salary: float = Query(..., gt=0, le=10_000_000), soc: str = Query(..., max_length=7),
                places: list[str] = Query(default=[], max_length=6), education: bool = False,
                session: Session = Depends(get_session), user: User = Depends(current_user)):
    if not _SOC.match(soc):
        raise HTTPException(400, "occupation code looks like 15-1252")
    places = [p[:80] for p in places if p and p.strip()]
    if not places:
        raise HTTPException(400, "add at least one place, like Austin, TX")
    return oflc.calculator(session, salary, soc, places, education=education)


@router.get("/api/wage-levels/occupations")
def occupations(q: str = Query("", max_length=80), session: Session = Depends(get_session),
                user: User = Depends(current_user)):
    return oflc.search_occupations(session, q)
