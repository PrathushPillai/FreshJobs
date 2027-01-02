"""Following employers and saved searches (pipeline/watches.py delivers them).

GET    /api/watches                  what the user follows, newest first
POST   /api/watches                  {kind: "employer", job_id} follows that job's employer (every source of it);
                                     {kind: "search", query, name} saves a Feed search (its /api/jobs query string)
PATCH  /api/watches/{id}             {email?, push?, name?}
DELETE /api/watches/{id}
GET    /api/jobs/{id}/follow         {watch_id, name} when the user follows this job's employer, for the button
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.activity import record
from app.auth import current_user
from app.db import INT64_MAX, get_session
from app.models import Job, User, Watch
from app.pipeline.watches import MAX_WATCHES, search_args

router = APIRouter()


class WatchIn(BaseModel):
    kind: str = Field(pattern="^(employer|search)$")
    job_id: int | None = Field(default=None, ge=1, le=INT64_MAX)
    query: str = Field(default="", max_length=3000)
    name: str = Field(default="", max_length=120)
    email: bool = True
    push: bool = True


class WatchPatch(BaseModel):
    email: bool | None = None
    push: bool | None = None
    name: str | None = Field(default=None, max_length=120)


def _out(w: Watch) -> dict:
    return {"id": w.id, "kind": w.kind, "name": w.name, "query": w.query or "", "email": bool(w.email),
            "push": bool(w.push), "created_at": w.created_at, "last_sent_at": w.last_sent_at,
            "sent_count": w.sent_count or 0}


def _clean_query(query: str) -> str:
    """The saved query string without paging and page-only parameters (they'd be ignored anyway)."""
    from urllib.parse import parse_qsl, urlencode

    keep = [(k, v) for k, v in parse_qsl(query.lstrip("?"), keep_blank_values=False)
            if k not in ("limit", "offset", "fresh_counts", "since_hours", "sort", "company_id")]
    return urlencode(keep)


@router.get("/api/watches")
def list_watches(user: User = Depends(current_user), session: Session = Depends(get_session)):
    rows = session.scalars(select(Watch).where(Watch.user_id == user.id).order_by(Watch.id.desc())).all()
    return [_out(w) for w in rows]


@router.post("/api/watches")
def add_watch(body: WatchIn, user: User = Depends(current_user), session: Session = Depends(get_session)):
    if body.kind == "employer":
        if body.job_id is None:
            raise HTTPException(400, "Which job's employer?")
        job = session.get(Job, body.job_id)
        if job is None or not job.company_key:
            raise HTTPException(404, "Job not found")
        have = session.scalar(select(Watch).where(Watch.user_id == user.id, Watch.kind == "employer",
                                                  Watch.company_key == job.company_key))
        if have is not None:
            return _out(have)
        w = Watch(user_id=user.id, kind="employer", company_key=job.company_key,
                  name=(job.company_name or job.company_key)[:300], email=body.email, push=body.push)
    else:
        query = _clean_query(body.query)
        if not search_args(query):
            raise HTTPException(400, "Search for something or set a filter first.")
        have = session.scalar(select(Watch).where(Watch.user_id == user.id, Watch.kind == "search",
                                                  Watch.query == query))
        if have is not None:
            return _out(have)
        w = Watch(user_id=user.id, kind="search", query=query, name=(body.name.strip() or "Saved search")[:120],
                  email=body.email, push=body.push)
    count = session.scalar(select(func.count()).select_from(Watch).where(Watch.user_id == user.id)) or 0
    if count >= MAX_WATCHES:
        raise HTTPException(400, f"You can follow up to {MAX_WATCHES} employers and searches; remove one first.")
    w.created_at = w.watermark = datetime.now(timezone.utc)  # only jobs found from now on
    session.add(w)
    session.commit()
    record("watch_added", user.id, f"{w.kind}: {w.name}")
    return _out(w)


@router.patch("/api/watches/{watch_id}")
def edit_watch(watch_id: int, body: WatchPatch, user: User = Depends(current_user),
               session: Session = Depends(get_session)):
    w = session.get(Watch, watch_id)
    if w is None or w.user_id != user.id:
        raise HTTPException(404, "Not found")
    if body.email is not None:
        w.email = body.email
    if body.push is not None:
        w.push = body.push
    if body.name is not None and body.name.strip():
        w.name = body.name.strip()[:120]
    session.commit()
    return _out(w)


@router.delete("/api/watches/{watch_id}")
def delete_watch(watch_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    w = session.get(Watch, watch_id)
    if w is None or w.user_id != user.id:
        raise HTTPException(404, "Not found")
    session.delete(w)
    session.commit()
    record("watch_removed", user.id, f"{w.kind}: {w.name}")
    return {"ok": True}


@router.get("/api/jobs/{job_id}/follow")
def job_follow(job_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    w = session.scalar(select(Watch).where(Watch.user_id == user.id, Watch.kind == "employer",
                                           Watch.company_key == job.company_key)) if job.company_key else None
    return {"watch_id": w.id if w else None, "name": (w.name if w else job.company_name) or ""}
