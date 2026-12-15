"""The job panel's "Reach out" tab (see app/outreach.py).

GET  /api/jobs/{id}/outreach          who to contact (links), saved drafts, drafts left today, reached_out_on
GET  /api/jobs/{id}/outreach/live     the Hacker News poster and recent Bluesky hiring posts (app/live_posts.py)
POST /api/jobs/{id}/outreach/drafts   AI drafts from the resume and the posting (OUTREACH_PER_DAY a user)
POST /api/jobs/{id}/outreach/reached  "I reached out": the job goes in the tracker (saved if new) with today's
                                      date and a follow-up reminder FOLLOW_UP_DAYS out
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import live_posts, outreach
from app.activity import record
from app.auth import current_user, viewing_as
from app.db import get_session
from app.models import Activity, Application, OutreachDraft, User
from app.pipeline.alerts import EASTERN
from app.recruiters import hunter_configured
from app.resume_api import _ai_ready, _busy, _hash, _job, _profile

router = APIRouter()

OUTREACH_PER_DAY = 10  # draft sets per user a day (the admin: no limit); ~2,500 tokens each on the free AI plan
FOLLOW_UP_DAYS = 7  # follow up after about a week (90% of LinkedIn replies come within 7 days; Dalton's 3B7)


def _left(session: Session, user: User) -> int | None:
    if user.is_admin:
        return None
    since = datetime.now(timezone.utc) - timedelta(days=1)
    used = session.scalar(select(func.count()).select_from(Activity).where(
        Activity.user_id == user.id, Activity.kind == "outreach_drafted", Activity.at >= since)) or 0
    return max(0, OUTREACH_PER_DAY - used)


def _resume(session: Session, user: User):
    from app.pipeline.scoring import get_profile

    p = get_profile(session, user.id)
    return p if p and (p.resume_text or "").strip() else None


@router.get("/api/jobs/{job_id}/outreach")
def get_outreach(job_id: int, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    job = _job(session, job_id)
    profile = _resume(session, user)
    peek = viewing_as(request)
    r = profile.resume_structured if profile and profile.structured_hash == _hash(profile.resume_text) else None
    school = "" if peek else outreach.school_of(r, profile.resume_text if profile else "")
    saved = None
    if profile and not peek:
        row = session.scalar(select(OutreachDraft).where(OutreachDraft.user_id == user.id, OutreachDraft.job_id == job_id))
        if row and row.profile_hash == _hash(profile.resume_text):
            saved = row.result
    app_ = session.scalar(select(Application).where(Application.user_id == user.id, Application.job_id == job_id))
    past = [] if peek else outreach.past_employers(r)
    return {"links": outreach.contact_links(job.company_name, job.title, school, past, job.first_seen_at), "school": school,
            "manager_titles": outreach.manager_titles(job.title), "has_resume": profile is not None,
            "described": len(job.description or "") >= 100, "drafts": saved, "drafts_left": _left(session, user),
            "hunter": hunter_configured(), "reached_out_on": app_.reached_out_on if app_ else None,
            "follow_up_on": app_.follow_up_on if app_ else None}


@router.get("/api/jobs/{job_id}/outreach/live")
def get_live_posts(job_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """People posting about this job where reading is allowed: the Hacker News poster (for a "Who is hiring?"
    job) and recent Bluesky posts naming the employer as hiring. Asked separately so the tab opens at once."""
    job = _job(session, job_id)
    company = job.company_name or job.company.name
    hn = None
    if job.company.ats == "hackernews":
        hn = live_posts.hn_poster(job.external_id, job.description or "")
    return {"hn": hn, "team": live_posts.startup_team(session, job),
            "bluesky": live_posts.bluesky_posts(company, job.title)}


@router.post("/api/jobs/{job_id}/outreach/drafts")
def make_drafts(job_id: int, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "Resume content is private, even when viewing as this user.")
    profile = _profile(session, user)
    job = _job(session, job_id)
    if len(job.description or "") < 100:
        raise HTTPException(400, "This job has no description yet. Open it once to load the description.")
    if _left(session, user) == 0:
        raise HTTPException(429, f"You've used today's {OUTREACH_PER_DAY} draft sets. More tomorrow.")
    _ai_ready()
    try:
        r = profile.resume_structured if profile.structured_hash == _hash(profile.resume_text) else None
        school = outreach.school_of(r, profile.resume_text)
        result, tokens = outreach.draft(profile.resume_text, job.title, job.company_name, job.description or "", school)
    except httpx.HTTPStatusError as e:
        raise _busy(e)
    if not (result["email"] or result["linkedin_note"] or result["referral"] or result["follow_up"]):
        raise HTTPException(502, "The AI's drafts claimed things your resume doesn't say, so none are shown. Try again.")
    result |= {"at": datetime.now(timezone.utc).isoformat(), "job": {"id": job.id, "title": job.title, "company": job.company_name}}
    row = session.scalar(select(OutreachDraft).where(OutreachDraft.user_id == user.id, OutreachDraft.job_id == job_id))
    if row is None:
        row = OutreachDraft(user_id=user.id, job_id=job_id)
        session.add(row)
    row.created_at, row.profile_hash, row.result = datetime.now(timezone.utc), _hash(profile.resume_text), result
    session.commit()
    record("outreach_drafted", user.id, f"job {job_id}: {4 - len(result['rejected'])} drafts, "
                                        f"{len(result['rejected'])} thrown out, {tokens} tokens")
    return {"drafts": result, "drafts_left": _left(session, user)}


class ReachedIn(BaseModel):
    how: str = Field(default="", max_length=40)  # email, LinkedIn, referral
    contact: str = Field(default="", max_length=400)


@router.post("/api/jobs/{job_id}/outreach/reached")
def reached_out(job_id: int, body: ReachedIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    job = _job(session, job_id)
    today = datetime.now(timezone.utc).astimezone(EASTERN).date()
    app_ = session.scalar(select(Application).where(Application.user_id == user.id, Application.job_id == job_id))
    if app_ is None:
        app_ = Application(user_id=user.id, job_id=job.id, company=job.company_name, title=job.title, url=job.url or "",
                           location=job.location or "", status="saved", notes="", contact="")
        session.add(app_)
    app_.reached_out_on = today
    app_.follow_up_on = max(app_.follow_up_on or today, today + timedelta(days=FOLLOW_UP_DAYS))
    how = body.how.strip()
    who = body.contact.strip()
    if who and not app_.contact:
        app_.contact = who
    line = f"{today:%b %d}: reached out" + (f" by {how}" if how else "") + (f" to {who}" if who else "")
    app_.notes = ((app_.notes or "").rstrip() + "\n" + line).strip()
    session.commit()
    record("outreach_sent", user.id, f"job {job_id}" + (f" by {how}" if how else ""))
    return {"reached_out_on": app_.reached_out_on, "follow_up_on": app_.follow_up_on, "application_id": app_.id}
