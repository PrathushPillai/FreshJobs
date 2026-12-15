"""Removing jobs from your own feed, like LinkedIn's "Not interested" and Jobright's "Remove from list".

POST   /api/jobs/{id}/hide              {reason, employer}: this job, or (employer=true) every job of its employer
DELETE /api/jobs/{id}/hide              undo: the job comes back (and its employer, if it was removed with it)
GET    /api/hidden                      what the user removed, newest first, for My profile → Removed jobs
DELETE /api/hidden/employers/{key}      bring an employer back

Removed jobs stay out of the Feed (list_jobs hide_removed), alerts and phone notifications (alerts.jobs_for) and
Apply today (its picks come from the Feed). The reason is kept: "spam" reports are logged for the admin
(activity job_reported), and the rest say what the user didn't want, for tuning the picks later.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.activity import record
from app.auth import current_user, viewing_as
from app.db import get_session
from app.models import ApplyPick, HiddenEmployer, HiddenJob, Job, User

router = APIRouter()

REASONS = ("not_interested", "not_a_fit", "location", "seniority", "applied", "closed", "spam", "employer")


class HideIn(BaseModel):
    reason: str = Field(default="not_interested", max_length=30)
    employer: bool = False  # every job of this employer, from every source


def _job(session: Session, job_id: int) -> Job:
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    return job


@router.post("/api/jobs/{job_id}/hide")
def hide_job(job_id: int, body: HideIn, request: Request, session: Session = Depends(get_session),
             user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    job = _job(session, job_id)
    reason = "employer" if body.employer else (body.reason if body.reason in REASONS else "not_interested")
    now = datetime.now(timezone.utc)
    row = session.get(HiddenJob, (user.id, job.id))
    if row is None:
        session.add(HiddenJob(user_id=user.id, job_id=job.id, reason=reason, created_at=now))
    else:
        row.reason, row.created_at = reason, now
    if body.employer and job.company_key and session.get(HiddenEmployer, (user.id, job.company_key)) is None:
        session.add(HiddenEmployer(user_id=user.id, company_key=job.company_key, name=job.company_name or "",
                                   created_at=now))
    # Not in today's Apply today queue either
    for p in session.scalars(select(ApplyPick).where(ApplyPick.user_id == user.id, ApplyPick.job_id == job.id,
                                                     ApplyPick.status.in_(("new", "ready", "failed")))):
        p.status, p.skip_reason, p.updated_at = "skipped", "not_for_me", now
    session.commit()
    record("job_reported" if reason == "spam" else "job_removed", user.id,
           f"job {job.id} ({job.company_name}: {job.title[:80]}): {reason}")
    return {"job_id": job.id, "reason": reason, "employer": body.employer, "company": job.company_name}


@router.delete("/api/jobs/{job_id}/hide")
def unhide_job(job_id: int, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    job = _job(session, job_id)
    row = session.get(HiddenJob, (user.id, job.id))
    if row is not None:
        if row.reason == "employer" and job.company_key:
            emp = session.get(HiddenEmployer, (user.id, job.company_key))
            if emp is not None:
                session.delete(emp)
        session.delete(row)
    session.commit()
    return {"job_id": job.id, "restored": True}


@router.get("/api/hidden")
def list_hidden(session: Session = Depends(get_session), user: User = Depends(current_user)):
    rows = list(session.scalars(select(HiddenJob).where(HiddenJob.user_id == user.id)
                                .order_by(HiddenJob.created_at.desc()).limit(500)))
    jobs = {j.id: j for j in session.scalars(select(Job).where(Job.id.in_([r.job_id for r in rows])))} if rows else {}
    employers = list(session.scalars(select(HiddenEmployer).where(HiddenEmployer.user_id == user.id)
                                     .order_by(HiddenEmployer.created_at.desc())))
    counts = {}
    if employers:
        counts = dict(session.execute(select(Job.company_key, func.count()).where(
            Job.company_key.in_([e.company_key for e in employers]), Job.closed_at.is_(None))
            .group_by(Job.company_key)).all())
    total = session.scalar(select(func.count()).select_from(HiddenJob).where(HiddenJob.user_id == user.id)) or 0
    return {
        "jobs": [{"job_id": r.job_id, "reason": r.reason, "at": r.created_at,
                  "title": jobs[r.job_id].title if r.job_id in jobs else "(no longer listed)",
                  "company": jobs[r.job_id].company_name if r.job_id in jobs else "",
                  "closed": bool(jobs[r.job_id].closed_at) if r.job_id in jobs else True}
                 for r in rows if r.reason != "employer"],
        "employers": [{"key": e.company_key, "name": e.name, "at": e.created_at, "open_jobs": counts.get(e.company_key, 0)}
                      for e in employers],
        "total_jobs": total,
    }


@router.delete("/api/hidden/employers/{key}")
def unhide_employer(key: str, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    emp = session.get(HiddenEmployer, (user.id, key))
    if emp is None:
        raise HTTPException(404, "Not removed.")
    session.delete(emp)
    # the job they removed it from comes back too
    for r in session.scalars(select(HiddenJob).join(Job, Job.id == HiddenJob.job_id).where(
            HiddenJob.user_id == user.id, HiddenJob.reason == "employer", Job.company_key == key)):
        session.delete(r)
    session.commit()
    return {"key": key, "restored": True}
