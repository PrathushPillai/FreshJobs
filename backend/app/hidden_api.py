"""Removing jobs from your own feed, like LinkedIn's "Not interested" and Jobright's "Remove from list".

POST   /api/jobs/{id}/hide              {reason, employer}: this job, or (employer=true) every job of its employer
DELETE /api/jobs/{id}/hide              undo: the job comes back (and its employer, if it was removed with it)
GET    /api/hidden                      what the user removed, newest first, for My profile → Removed jobs
DELETE /api/hidden/employers/{key}      bring an employer back

Learning from the reasons (each change only when the user accepts it in the Undo toast, `suggest`):
- "Wrong location" twice for jobs in one state -> offer to leave that state out (UserPrefs.exclude_states; remote
  jobs stay);
- "Wrong level" twice for senior roles -> offer to hide senior roles (UserPrefs.hide_senior);
- "Not a fit" / "Not interested" twice for the same role ("QA Engineer", levels ignored) -> offer to stop showing
  it (added to the user's excluded title words, as in Settings); never one of the user's own roles. Apply today
  skips a role removed even once;
- "Already applied elsewhere" -> the job goes in the tracker as applied (no question needed).
POST   /api/feed-rules                  {kind: state|title|level, value}: accept a suggestion
DELETE /api/feed-rules/{kind}/{value}   drop a learned state or the senior rule

Removed jobs stay out of the Feed (list_jobs hide_removed), alerts and phone notifications (alerts.jobs_for) and
Apply today (its picks come from the Feed). The reason is kept: "spam" reports are logged for the admin
(activity job_reported), and the rest say what the user didn't want, for tuning the picks later.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.activity import record
from app.auth import current_user, viewing_as
from app.db import get_session
from app.models import Application, ApplyPick, HiddenEmployer, HiddenJob, Job, JobLocation, User
from app.pipeline.filters import US_STATES as _STATE_NAMES
from app.prefs import get_prefs
from app.recruiters import core_title

US_STATES = {k: v.title() for k, v in _STATE_NAMES.items()} | {"DC": "Washington, DC"}

router = APIRouter()

LEARN_AFTER = 2  # removals with the same reason and the same state / role before offering a rule
LEARN_DAYS = 90
_LEVEL_WORDS = re.compile(r"(?<![a-z])(senior|sr|junior|jr|lead|staff|principal|associate|entry[- ]level|mid[- ]level|"
                          r"i{1,3}|iv|[0-9]+|level|remote|hybrid|contract|intern(?:ship)?)(?![a-z])", re.I)


def role_of(title: str) -> str:
    """The role a title names, without level words: "Sr. QA Engineer II (Remote)" -> "qa engineer"."""
    core = _LEVEL_WORDS.sub(" ", core_title(title or "").lower().replace(".", " "))
    return re.sub(r"[^a-z0-9+#/ ]+", " ", re.sub(r"\s+", " ", core)).strip()


def _states_of(session: Session, job_id: int) -> list[str]:
    return sorted({s for s in session.scalars(select(JobLocation.state).where(
        JobLocation.job_id == job_id, JobLocation.country == "United States")) if s})


def _words(text: str) -> set[str]:
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z0-9+#.]+", text.lower())}


def too_broad(role: str, own_roles: list[str] | None) -> bool:
    """A role never worth leaving out of For you: one word ("engineer", "analyst"), or overlapping one of the
    user's own roles (its words all in that role, or that role's all in it): leaving out "engineer" would empty
    a data engineer's For you, and "senior data engineer" is still their role."""
    words = _words(role)
    if len(words) < 2:
        return True
    for mine in own_roles or []:
        m = _words(mine)
        if m and (words <= m or m <= words):
            return True
    return False


def suggest(session: Session, user: User, job: Job, reason: str) -> dict | None:
    """A rule worth offering after this removal, or None (nothing repeated yet, or already in place)."""
    prefs = get_prefs(session, user.id)
    since = datetime.now(timezone.utc) - timedelta(days=LEARN_DAYS)
    same = select(HiddenJob.job_id).where(HiddenJob.user_id == user.id, HiddenJob.reason == reason,
                                          HiddenJob.created_at >= since)
    if reason == "location" and not job.remote:
        have = set(prefs.exclude_states or [])
        for st in _states_of(session, job.id):
            if st in have:
                continue
            n = session.scalar(select(func.count(func.distinct(JobLocation.job_id))).where(
                JobLocation.job_id.in_(same), JobLocation.country == "United States", JobLocation.state == st)) or 0
            if n >= LEARN_AFTER:
                return {"kind": "state", "value": st, "label": f"Hide jobs in {US_STATES.get(st, st)}", "count": n,
                        "text": f"You've removed {n} jobs in {US_STATES.get(st, st)} for their location."}
    if reason == "seniority" and job.exp_level == "senior" and not prefs.hide_senior:
        n = session.scalar(select(func.count()).select_from(Job).where(Job.id.in_(same), Job.exp_level == "senior")) or 0
        if n >= LEARN_AFTER:
            return {"kind": "level", "value": "senior", "label": "Hide senior roles", "count": n,
                    "text": f"You've removed {n} senior roles for their level."}
    if reason in ("not_a_fit", "not_interested"):
        role = role_of(job.title)
        mine = {k.lower().strip() for k in prefs.include_keywords or []}
        if role and not too_broad(role, list(mine)) and role not in {k.lower() for k in prefs.exclude_keywords or []}:
            titles = session.scalars(select(Job.title).where(Job.id.in_(
                select(HiddenJob.job_id).where(HiddenJob.user_id == user.id, HiddenJob.created_at >= since,
                                               HiddenJob.reason.in_(("not_a_fit", "not_interested"))))))
            roles = [role_of(t) for t in titles]
            n = sum(1 for r in roles if r == role)
            if n >= LEARN_AFTER:
                return {"kind": "title", "value": role, "label": f"Leave “{role}” out of For you", "count": n,
                        "text": f"You've removed {n} “{role}” jobs."}
            # Titles worded differently that share a role: "Senior Sales Engineer, Cloud" and "Solutions Sales
            # Engineer" both name "sales engineer". The longest phrase of 2-3 words of this role found whole in
            # LEARN_AFTER removed roles, never one too broad for this user or already left out.
            left_out = {k.lower() for k in prefs.exclude_keywords or []}
            for phrase in _phrases(role):
                if phrase in left_out or too_broad(phrase, list(mine)):
                    continue
                pat = re.compile(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])")
                n = sum(1 for r in roles if pat.search(r))
                if n >= LEARN_AFTER:
                    return {"kind": "title", "value": phrase, "label": f"Leave “{phrase}” out of For you",
                            "count": n, "text": f"You've removed {n} “{phrase}” jobs."}
    return None


_FILLER = {"and", "or", "of", "the", "for", "in", "at", "to", "with", "a", "an", "on", "by", "&", "/", "-"}


def _phrases(role: str) -> list[str]:
    """Runs of 2-3 words of a role, longest first, that neither start nor end with a filler word."""
    words = role.split()
    out = []
    for size in (3, 2):
        for i in range(len(words) - size + 1):
            run = words[i:i + size]
            if run[0] in _FILLER or run[-1] in _FILLER or any(len(w) < 2 for w in run):
                continue
            phrase = " ".join(run)
            if phrase != role and phrase not in out:
                out.append(phrase)
    return out


APPLIED_NOTE = "Applied elsewhere (from Remove from my feed)"


def _applied_elsewhere(session: Session, user: User, job: Job) -> None:
    from app.main import follow_up_after

    now = datetime.now(timezone.utc)
    app_ = session.scalar(select(Application).where(Application.user_id == user.id, Application.job_id == job.id))
    if app_ is None:
        session.add(Application(user_id=user.id, job_id=job.id, company=job.company_name or "", title=job.title,
                                url=job.url or "", location=job.location or "", status="applied", applied_at=now,
                                notes=APPLIED_NOTE, contact="",
                                follow_up_on=follow_up_after("applied", None, now)))
    elif app_.status == "saved":
        app_.status, app_.applied_at = "applied", now
        app_.follow_up_on = follow_up_after("applied", app_.follow_up_on, now)


REASONS = ("not_interested", "not_a_fit", "not_it", "location", "seniority", "applied", "closed", "spam", "employer")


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
    if reason == "applied":
        _applied_elsewhere(session, user, job)
    hidden_same_title = 0
    if reason == "not_it" and user.is_admin:  # the admin's report fixes it for everyone: this title, now and later
        from app.pipeline.ai_titles import report_title
        hidden_same_title = report_title(session, job.title, now)
    session.commit()
    if reason == "not_it":  # everyone else's report reaches the admin (activity log) to decide on
        record("it_role_reported", user.id,
               f"job {job.id} ({job.it_role}): {job.title[:150]} | {(job.company_name or '')[:60]}"
               + (f" | hid {hidden_same_title} open jobs with this title" if user.is_admin else ""))
    else:
        record("job_reported" if reason == "spam" else "job_removed", user.id,
               f"job {job.id} ({job.company_name}: {job.title[:80]}): {reason}")
    return {"job_id": job.id, "reason": reason, "employer": body.employer, "company": job.company_name,
            "tracked": reason == "applied", "hidden_same_title": hidden_same_title,
            "suggest": None if reason == "not_it" else suggest(session, user, job, reason)}


@router.delete("/api/jobs/{job_id}/hide")
def unhide_job(job_id: int, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    job = _job(session, job_id)
    row = session.get(HiddenJob, (user.id, job.id))
    if row is not None and row.reason == "not_it" and user.is_admin:  # undo the report for everyone
        from app.pipeline.ai_titles import unreport_title
        unreport_title(session, job.title)  # (any non-GET request clears the page cache)
    if row is not None and row.reason == "applied":  # undo "Already applied elsewhere": the tracker row it made goes
        for a in session.scalars(select(Application).where(Application.user_id == user.id, Application.job_id == job.id,
                                                           Application.notes == APPLIED_NOTE)):
            session.delete(a)
    if row is not None:  # back in today's Apply today queue (it was skipped by the removal)
        for p in session.scalars(select(ApplyPick).where(ApplyPick.user_id == user.id, ApplyPick.job_id == job.id,
                                                         ApplyPick.status == "skipped",
                                                         ApplyPick.skip_reason == "not_for_me")):
            p.status, p.skip_reason = "new", ""
    if row is not None:
        if row.reason == "employer" and job.company_key:
            emp = session.get(HiddenEmployer, (user.id, job.company_key))
            if emp is not None:
                session.delete(emp)
        session.delete(row)
    session.commit()
    return {"job_id": job.id, "restored": True}


class RuleIn(BaseModel):
    kind: str = Field(max_length=10)  # state | title | level
    value: str = Field(default="", max_length=120)


def _roles_changed(session: Session, user: User, before: tuple[list, list]) -> None:
    """Exclusions changed: recheck For you as PUT /api/prefs does (the combined view only if it changed)."""
    from app import main
    from app.pipeline.poller import refresh_role_match

    after = get_prefs(session)
    include, exclude = list(after.include_keywords), list(after.exclude_keywords)
    if (include, exclude) != before:
        threading.Thread(target=refresh_role_match, args=(include, exclude), daemon=True).start()
    main._jobs_cache.clear()


@router.post("/api/feed-rules")
def add_rule(body: RuleIn, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    prefs = get_prefs(session, user.id)
    value = body.value.strip()
    if body.kind == "state":
        value = value.upper()
        if value not in US_STATES:
            raise HTTPException(400, "Not a US state.")
        prefs.exclude_states = sorted(set(prefs.exclude_states or []) | {value})
    elif body.kind == "level":
        prefs.hide_senior = True
    elif body.kind == "title":
        value = value.lower()
        if not value or too_broad(value, prefs.include_keywords):
            raise HTTPException(400, "That's one of your own roles, or too broad a word to leave out.")
        everyone = get_prefs(session)
        before = (list(everyone.include_keywords), list(everyone.exclude_keywords))
        if value not in {k.lower() for k in prefs.exclude_keywords or []}:
            prefs.exclude_keywords = list(prefs.exclude_keywords or []) + [value]
        session.commit()
        _roles_changed(session, user, before)
    else:
        raise HTTPException(400, "Unknown rule.")
    session.commit()
    from app import main

    main._jobs_cache.clear()
    record("feed_rule_added", user.id, f"{body.kind}: {value}")
    return {"kind": body.kind, "value": value, "learned": learned(session, user)}


@router.delete("/api/feed-rules/{kind}/{value}")
def drop_rule(kind: str, value: str, request: Request, session: Session = Depends(get_session),
              user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    prefs = get_prefs(session, user.id)
    if kind == "state":
        prefs.exclude_states = [s for s in prefs.exclude_states or [] if s != value.upper()]
    elif kind == "level":
        prefs.hide_senior = False
    else:
        raise HTTPException(400, "Title words are removed in Settings, with your other excluded words.")
    session.commit()
    from app import main

    main._jobs_cache.clear()
    return {"learned": learned(session, user)}


def learned(session: Session, user: User) -> dict:
    prefs = get_prefs(session, user.id)
    return {"states": [{"code": s, "name": US_STATES.get(s, s)} for s in prefs.exclude_states or []],
            "hide_senior": bool(prefs.hide_senior)}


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
        "learned": learned(session, user),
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


# --- "Did you apply?" (2026-12-18) ---------------------------------------------------------------------------
# Clicking Apply opens the employer's page; coming back, the Feed asks whether you applied (frontend ApplyPrompt).
# Each click and answer is kept in the activity log (apply_clicked, apply_answer: the answer and the job), the data
# a later "like jobs you applied to" boost in Best match learns from. The tracker and Remove changes themselves go
# through their own routes (/api/applications, /api/jobs/{id}/hide).
APPLY_EVENTS = ("clicked", "applied", "not_yet", "not_fit", "dismissed")


class ApplyEventIn(BaseModel):
    event: str = Field(max_length=20)


@router.post("/api/jobs/{job_id}/apply-event")
def apply_event(job_id: int, body: ApplyEventIn, request: Request, session: Session = Depends(get_session),
                user: User = Depends(current_user)):
    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    if body.event not in APPLY_EVENTS:
        raise HTTPException(400, "unknown event")
    job = _job(session, job_id)
    kind = "apply_clicked" if body.event == "clicked" else "apply_answer"
    record(kind, user.id, f"{body.event} | job {job.id} | {job.title} | {job.company_name or ''}"[:500], request)
    return {"recorded": body.event}

