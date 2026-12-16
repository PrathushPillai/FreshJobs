"""The "Apply today" tab and the FreshJobs browser extension (app/apply_queue.py does the work).

Logged-in routes (the site's cookie):
GET    /api/apply/today                 today's picks (made on first ask), preparation progress, answers state
POST   /api/apply/prepare               prepare today's unprepared picks in the background (PREPS_PER_DAY)
POST   /api/apply/picks                 add a job to today's queue by hand {job_id}
POST   /api/apply/picks/{id}/skip       {reason}: not for me / doesn't fit / applied elsewhere / closed ...
POST   /api/apply/picks/{id}/applied    "I applied": into the tracker as applied, follow-up in a week
GET    /api/apply/picks/{id}/resume     the tailored resume as .docx (else the ATS-friendly one)
GET|PUT /api/apply/answers              the saved application answers
GET|POST|DELETE /api/apply/extension    the extension's personal key (shown once) and the hands-off trial settings

Extension routes (Authorization: Bearer <key>; no cookie; only /api/ext/):
GET  /api/ext/queue    ready picks the extension can fill (Greenhouse, Lever, Ashby, Workday, iCIMS), with the trial settings
POST /api/ext/answers  answers for the questions the extension found on a form {url, job_id?, questions: [...]}
GET  /api/ext/resume   the resume file to attach for a job (base64)
POST /api/ext/result   what happened on the form (filled, missing, submitted or stopped and why)
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import apply_answers, apply_queue, resume_ats
from app.activity import record
from app.auth import current_user, viewing_as
from app.db import INT64_MAX, get_session
from app.models import (Activity, ApplyAnswers, ApplyPick, Application, Company, ExtensionToken, Job,
                        ResumeTailoring, User)
from app.pipeline.alerts import EASTERN

router = APIRouter()

TRIAL_DEFAULTS = {"auto_submit": False, "per_day": 5, "gap_seconds": 90}
TRIAL_MAX_PER_DAY = 10
SKIP_REASONS = ("not_for_me", "doesnt_fit", "visa", "applied_elsewhere", "closed", "other")


def _no_peek(request: Request) -> None:
    if viewing_as(request):
        raise HTTPException(403, "Application answers and resumes are private, even when viewing as this user.")


def _pick(session: Session, user: User, pick_id: int) -> ApplyPick:
    p = session.get(ApplyPick, pick_id)
    if not p or p.user_id != user.id:
        raise HTTPException(404, "Not in your queue.")
    return p


def _trial(session: Session, user: User) -> dict:
    row = session.get(ApplyAnswers, user.id)
    t = dict(TRIAL_DEFAULTS)
    if row and isinstance((row.answers or {}).get("_trial"), dict):
        t.update({k: v for k, v in row.answers["_trial"].items() if k in TRIAL_DEFAULTS})
    return t


def _pick_out(session: Session, p: ApplyPick, job: Job | None, company: Company | None) -> dict:
    out = {"id": p.id, "job_id": p.job_id, "day": p.day, "rank": p.rank, "added_by": p.added_by, "why": p.why,
           "status": p.status, "skip_reason": p.skip_reason, "applied_via": p.applied_via, "outcome": p.outcome,
           "prepared": p.prepared, "job": None, "apply_url": "", "autofill": False}
    if job:
        out["job"] = {"id": job.id, "title": job.title, "company": job.company_name, "location": job.location,
                      "listed_at": job.listed_at or job.first_seen_at, "closed_at": job.closed_at,
                      "no_sponsor": job.no_sponsor, "sponsors_text": job.sponsors_text, "h1b_filings": job.h1b_filings,
                      "min_years": job.min_years, "pay_min": job.pay_min, "pay_max": job.pay_max,
                      "pay_period": job.pay_period, "pay_currency": job.pay_currency, "source": company.ats if company else ""}
        out["apply_url"] = apply_queue.apply_url(job, company) if company else (job.url or "")
        out["autofill"] = apply_queue.autofill(company)
    return out


def _picks_out(session: Session, picks: list[ApplyPick]) -> list[dict]:
    jobs = {j.id: j for j in session.scalars(select(Job).where(Job.id.in_([p.job_id for p in picks])))} if picks else {}
    cos = {c.id: c for c in session.scalars(select(Company).where(Company.id.in_({j.company_id for j in jobs.values()})))} \
        if jobs else {}
    return [_pick_out(session, p, jobs.get(p.job_id), cos.get(jobs[p.job_id].company_id) if p.job_id in jobs else None)
            for p in picks]


# --- the tab ------------------------------------------------------------------------------------------------

@router.get("/api/apply/today")
def apply_today(request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    from app.pipeline.scoring import get_profile

    profile = get_profile(session, user.id)
    has_resume = bool(profile and (profile.resume_text or "").strip())
    picks = apply_queue.pick_for(session, user) if has_resume and not viewing_as(request) else \
        list(session.scalars(select(ApplyPick).where(ApplyPick.user_id == user.id, ApplyPick.day == apply_queue.today())
                             .order_by(ApplyPick.rank)))
    answers, confirmed = apply_queue.answers_of(session, user)
    applied_week = session.scalar(select(func.count()).select_from(ApplyPick).where(
        ApplyPick.user_id == user.id, ApplyPick.status == "applied",
        ApplyPick.day >= apply_queue.today() - timedelta(days=6))) or 0
    out = _picks_out(session, picks)
    if viewing_as(request):  # the admin viewing as this user: no cover letters, drafts or filled-in answers
        for p in out:
            p["prepared"] = {"readiness": (p["prepared"] or {}).get("readiness")} if p["prepared"] else None
    return {"day": apply_queue.today(), "has_resume": has_resume, "picks": out,
            "answers_confirmed": confirmed, "answers_missing": apply_answers.missing(answers),
            "preps_left": apply_queue.preps_left(session, user), "progress": apply_queue.progress(user.id),
            "applied_this_week": applied_week, "has_extension": session.scalar(
                select(func.count()).select_from(ExtensionToken).where(ExtensionToken.user_id == user.id)) > 0}


@router.post("/api/apply/prepare")
def apply_prepare(request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    from app.config import settings

    _no_peek(request)
    if not settings.groq_api_key:
        raise HTTPException(503, "The AI service isn't set up on this server.")
    if apply_queue.preps_left(session, user) <= 0:
        raise HTTPException(429, "Today's preparations are used up. More tomorrow.")
    started = apply_queue.start_preparing(user.id)
    return {"started": started, "progress": apply_queue.progress(user.id)}


class PickIn(BaseModel):
    job_id: int = Field(ge=1, le=INT64_MAX)


@router.post("/api/apply/picks")
def apply_add(body: PickIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    if not session.get(Job, body.job_id):
        raise HTTPException(404, "Job not found.")
    p = apply_queue.add_pick(session, user, body.job_id)
    return _picks_out(session, [p])[0]


class SkipIn(BaseModel):
    reason: str = Field(default="other", max_length=40)


@router.post("/api/apply/picks/{pick_id}/skip")
def apply_skip(pick_id: int, body: SkipIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    p = _pick(session, user, pick_id)
    p.status, p.skip_reason = "skipped", body.reason if body.reason in SKIP_REASONS else "other"
    p.updated_at = datetime.now(timezone.utc)
    session.commit()
    record("apply_skipped", user.id, f"job {p.job_id}: {p.skip_reason}")
    return _picks_out(session, [p])[0]


def mark_applied(session: Session, user: User, p: ApplyPick, via: str) -> Application:
    """The pick is applied to: the tracker gets it as "applied" with a follow-up date a week out."""
    from app.main import follow_up_after

    now = datetime.now(timezone.utc)
    job = session.get(Job, p.job_id)
    app_ = session.scalar(select(Application).where(Application.user_id == user.id, Application.job_id == p.job_id))
    if app_ is None:
        app_ = Application(user_id=user.id, job_id=p.job_id, company=job.company_name if job else "",
                           title=job.title if job else "", url=(job.url or "") if job else "",
                           location=(job.location or "") if job else "", status="saved", notes="", contact="")
        session.add(app_)
    if app_.status in ("saved", None, ""):
        app_.status, app_.applied_at = "applied", now
    app_.follow_up_on = follow_up_after(app_.status, app_.follow_up_on, now)
    line = f"{now.astimezone(EASTERN):%b %d}: applied" + (" (filled by the FreshJobs extension)" if via.startswith("extension") else "")
    app_.notes = ((app_.notes or "").rstrip() + "\n" + line).strip()
    p.status, p.applied_via, p.updated_at = "applied", via, now
    session.commit()
    return app_


@router.post("/api/apply/picks/{pick_id}/applied")
def apply_done(pick_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    p = _pick(session, user, pick_id)
    app_ = mark_applied(session, user, p, "self")
    record("apply_applied", user.id, f"job {p.job_id}: by hand")
    return _picks_out(session, [p])[0] | {"application_id": app_.id}


def _resume_file(session: Session, user: User, job_id: int | None, fmt: str = "docx") -> tuple[bytes, str, str] | None:
    """(bytes, filename, mime): the resume tailored to this job, else the ATS-friendly one (Word or PDF), else the
    upload."""
    from app.pipeline.scoring import get_profile
    from app.resume_api import _hash, build_file

    def built(sections: dict) -> tuple[bytes, str, str]:
        data, ext, mime = build_file(sections, fmt)
        return data, f"{name}_Resume.{ext}", mime

    profile = get_profile(session, user.id)
    if not profile or not (profile.resume_text or "").strip():
        return None
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    r = profile.resume_structured if profile.structured_hash == _hash(profile.resume_text) else None
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", ((r or {}).get("contact") or {}).get("name") or "Resume").strip("_") or "Resume"
    if job_id:
        t = session.scalar(select(ResumeTailoring).where(ResumeTailoring.user_id == user.id, ResumeTailoring.job_id == job_id))
        if t and t.profile_hash == _hash(profile.resume_text) and t.result.get("tailored"):
            return built(t.result["tailored"])
    if r:
        return built(r)
    if profile.resume_file:
        fn = profile.filename or "Resume.pdf"
        mime = "application/pdf" if fn.lower().endswith(".pdf") else docx if fn.lower().endswith(".docx") else "text/plain"
        return profile.resume_file, fn, mime
    return None


@router.get("/api/apply/picks/{pick_id}/resume")
def apply_resume(pick_id: int, request: Request, format: Literal["docx", "pdf"] = "docx",
                 session: Session = Depends(get_session), user: User = Depends(current_user)):
    _no_peek(request)
    p = _pick(session, user, pick_id)
    got = _resume_file(session, user, p.job_id, format)
    if not got:
        raise HTTPException(400, "Upload a resume in My profile first.")
    data, fn, mime = got
    return Response(data, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{fn}"'})


# --- answers ------------------------------------------------------------------------------------------------

@router.get("/api/apply/answers")
def get_answers(request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    _no_peek(request)
    answers, confirmed = apply_queue.answers_of(session, user)
    custom = answers.pop("_custom", {})
    return {"answers": answers, "custom": custom, "confirmed": confirmed, "missing": apply_answers.missing(answers),
            "fields": [{"key": k, "label": l, "kind": kind, "help": h, "visa": k in apply_answers.VISA_KEYS}
                       for k, (l, kind, h) in apply_answers.FIELDS.items()]}


class AnswersIn(BaseModel):
    answers: dict


@router.put("/api/apply/answers")
def put_answers(body: AnswersIn, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    _no_peek(request)
    clean = apply_answers.clean(body.answers)
    row = session.get(ApplyAnswers, user.id)
    now = datetime.now(timezone.utc)
    if row is None:
        row = ApplyAnswers(user_id=user.id, answers={})
        session.add(row)
    keep = {k: v for k, v in (row.answers or {}).items() if k in ("_trial", "_custom")}
    row.answers = clean | keep
    row.confirmed_at, row.updated_at = now, now
    session.commit()
    record("apply_answers_saved", user.id, "")
    return {"answers": clean, "confirmed": True, "missing": apply_answers.missing(clean)}


class CustomIn(BaseModel):
    label: str = Field(max_length=1000)
    value: str = Field(default="", max_length=3000)  # empty: forget it


@router.put("/api/apply/custom")
def put_custom(body: CustomIn, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Remember the user's own answer to a question no rule answers; it fills the same question on every form.
    Today's prepared picks asking it are updated at once."""
    _no_peek(request)
    key = apply_answers.norm_label(body.label)
    if not key:
        raise HTTPException(400, "Which question?")
    row = session.get(ApplyAnswers, user.id)
    if row is None:
        answers, _ = apply_queue.answers_of(session, user)
        row = ApplyAnswers(user_id=user.id, answers={k: v for k, v in answers.items() if k != "_custom"})
        session.add(row)
    custom = dict((row.answers or {}).get("_custom") or {})
    if body.value.strip():
        custom[key] = body.value.strip()
    else:
        custom.pop(key, None)
    row.answers = dict(row.answers or {}) | {"_custom": custom}
    row.updated_at = datetime.now(timezone.utc)
    answers, confirmed = apply_queue.answers_of(session, user)
    from app.pipeline.scoring import get_profile

    profile = get_profile(session, user.id)
    for p in session.scalars(select(ApplyPick).where(ApplyPick.user_id == user.id, ApplyPick.status == "ready")):
        prep = dict(p.prepared or {})
        qs = prep.get("questions")
        if not qs or not any(apply_answers.norm_label(q["label"]) == key for q in qs):
            continue
        new_qs = []
        for q in qs:
            if apply_answers.norm_label(q["label"]) == key and q.get("kind") != "file":
                q = dict(q) | apply_answers.answer(q["label"], q["kind"], q.get("options") or [], answers)
            new_qs.append(q)
        job = session.get(Job, p.job_id)
        prep["questions"] = new_qs
        if job and profile:
            prep["readiness"] = apply_queue.readiness(job, profile, new_qs, answers, confirmed, prep.get("cover_letter"))
        p.prepared = prep
    session.commit()
    return {"custom": custom}


# --- the extension's key and the trial ----------------------------------------------------------------------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@router.get("/api/apply/extension")
def get_extension(session: Session = Depends(get_session), user: User = Depends(current_user)):
    keys = session.scalars(select(ExtensionToken).where(ExtensionToken.user_id == user.id).order_by(ExtensionToken.id))
    since = datetime.now(timezone.utc) - timedelta(days=1)
    auto_today = session.scalar(select(func.count()).select_from(Activity).where(
        Activity.user_id == user.id, Activity.kind == "apply_ext_submitted", Activity.at >= since)) or 0
    return {"keys": [{"id": k.id, "label": k.label, "created_at": k.created_at, "last_used_at": k.last_used_at}
                     for k in keys], "trial": _trial(session, user), "auto_submitted_today": auto_today,
            "trial_max_per_day": TRIAL_MAX_PER_DAY}


class KeyIn(BaseModel):
    label: str = Field(default="Chrome", max_length=80)


@router.post("/api/apply/extension")
def new_extension_key(body: KeyIn, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    _no_peek(request)
    token = "fjx_" + secrets.token_urlsafe(32)
    session.add(ExtensionToken(user_id=user.id, token_hash=_hash_token(token), label=body.label.strip() or "Chrome",
                               created_at=datetime.now(timezone.utc)))
    session.commit()
    record("apply_ext_key", user.id, "created")
    return {"key": token}


@router.delete("/api/apply/extension/{key_id}")
def delete_extension_key(key_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    k = session.get(ExtensionToken, key_id)
    if not k or k.user_id != user.id:
        raise HTTPException(404, "No such key.")
    session.delete(k)
    session.commit()
    return {"ok": True}


class TrialIn(BaseModel):
    auto_submit: bool = False
    per_day: int = Field(default=5, ge=1, le=TRIAL_MAX_PER_DAY)
    gap_seconds: int = Field(default=90, ge=30, le=1800)


@router.put("/api/apply/trial")
def put_trial(body: TrialIn, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    _no_peek(request)
    row = session.get(ApplyAnswers, user.id)
    if row is None:
        answers, _ = apply_queue.answers_of(session, user)
        row = ApplyAnswers(user_id=user.id, answers=answers)
        session.add(row)
    row.answers = dict(row.answers or {}) | {"_trial": body.model_dump()}
    row.updated_at = datetime.now(timezone.utc)
    session.commit()
    record("apply_trial", user.id, f"auto_submit={body.auto_submit} per_day={body.per_day}")
    return _trial(session, user)


# --- extension routes (Bearer key) --------------------------------------------------------------------------

def ext_user(request: Request, session: Session = Depends(get_session)) -> User:
    auth = request.headers.get("authorization") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token.startswith("fjx_"):
        raise HTTPException(401, "Add your FreshJobs extension key (Apply today → Browser extension).")
    k = session.scalar(select(ExtensionToken).where(ExtensionToken.token_hash == _hash_token(token)))
    user = session.get(User, k.user_id) if k else None
    if user is None or user.disabled:
        raise HTTPException(401, "This extension key isn't valid any more. Make a new one in Apply today.")
    now = datetime.now(timezone.utc)
    if not k.last_used_at or now - k.last_used_at > timedelta(minutes=5):
        k.last_used_at = now
        session.commit()
    return user


def _ext_pick(session: Session, user: User, job_id: int | None, url: str) -> ApplyPick | None:
    if job_id:
        return session.scalar(select(ApplyPick).where(ApplyPick.user_id == user.id, ApplyPick.job_id == job_id))
    m = re.search(r"(?:greenhouse\.io/[^/]+/jobs/|gh_jid=)(\d+)|lever\.co/[^/]+/([0-9a-f-]{36})|ashbyhq\.com/[^/]+/([0-9a-f-]{36})"
                  r"|icims\.com/jobs/(\d+)", url or "", re.I)
    ext = next((g for g in m.groups() if g), None) if m else workday_req_id(url or "")
    if not ext:
        return None
    picks = session.scalars(select(ApplyPick).join(Job, Job.id == ApplyPick.job_id).where(
        ApplyPick.user_id == user.id, Job.external_id == ext))
    return next(iter(picks), None)


def workday_req_id(url: str) -> str | None:
    """A Workday posting's requisition id from any page of its application: ".../job/Houston/Title_JR100891/apply/
    applyManually" -> "JR100891" (the part after the last "_" of the segment after /job/<place>/)."""
    if not re.search(r"myworkday(?:jobs|site)\.com/", url, re.I):
        return None
    parts = url.split("?")[0].split("#")[0].split("/job/", 1)
    if len(parts) < 2:
        return None
    segs = [s for s in parts[1].split("/") if s]
    for s in segs[:3]:
        if "_" in s:
            return s.rsplit("_", 1)[1] or None
    return None


@router.get("/api/ext/queue")
def ext_queue(session: Session = Depends(get_session), user: User = Depends(ext_user)):
    picks = list(session.scalars(select(ApplyPick).where(
        ApplyPick.user_id == user.id, ApplyPick.day >= apply_queue.today() - timedelta(days=2),
        ApplyPick.status == "ready").order_by(ApplyPick.day.desc(), ApplyPick.rank)))
    out = [p for p in _picks_out(session, picks) if p["autofill"] and p["job"] and not p["job"]["closed_at"]]
    answers, confirmed = apply_queue.answers_of(session, user)
    since = datetime.now(timezone.utc) - timedelta(days=1)
    auto_today = session.scalar(select(func.count()).select_from(Activity).where(
        Activity.user_id == user.id, Activity.kind == "apply_ext_submitted", Activity.at >= since)) or 0
    return {"picks": [{"pick_id": p["id"], "job_id": p["job_id"], "title": p["job"]["title"],
                       "company": p["job"]["company"], "apply_url": p["apply_url"],
                       "complete": bool(((p["prepared"] or {}).get("readiness") or {}).get("complete"))
                       and (p["job"].get("source") in apply_queue.HANDS_OFF_ATS),
                       "level": ((p["prepared"] or {}).get("readiness") or {}).get("level")} for p in out],
            "trial": _trial(session, user), "auto_submitted_today": auto_today, "answers_confirmed": confirmed,
            "user": user.email}


class ExtQuestion(BaseModel):
    label: str = Field(max_length=1000)
    kind: str = Field(default="text", max_length=20)
    options: list[str] = Field(default_factory=list, max_length=300)
    required: bool = False


class ExtAnswersIn(BaseModel):
    url: str = Field(default="", max_length=2000)
    job_id: int | None = Field(None, ge=1, le=INT64_MAX)
    questions: list[ExtQuestion] = Field(default_factory=list, max_length=150)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


@router.post("/api/ext/answers")
def ext_answers(body: ExtAnswersIn, session: Session = Depends(get_session), user: User = Depends(ext_user)):
    answers, confirmed = apply_queue.answers_of(session, user)
    pick = _ext_pick(session, user, body.job_id, body.url)
    prepared = (pick.prepared or {}) if pick else {}
    drafts = {_norm(q["label"]): q.get("draft") for q in prepared.get("questions") or [] if q.get("draft")}
    cover = prepared.get("cover_letter") or ""
    out = []
    for q in body.questions:
        got = apply_answers.answer(q.label, q.kind, [o[:300] for o in q.options], answers)
        if not got["value"]:
            lab = _norm(q.label)
            if re.search(r"cover letter", lab) and cover:
                got |= {"value": cover, "source": "ai-draft", "note": "AI cover letter, checked against your resume"}
            elif lab in drafts:
                got |= {"value": drafts[lab], "source": "ai-draft", "note": "AI draft, checked against your resume"}
        out.append(got | {"label": q.label})
    return {"answers": out, "confirmed": confirmed, "pick_id": pick.id if pick else None,
            "job_id": pick.job_id if pick else None, "cover_letter": cover}


@router.get("/api/ext/resume")
def ext_resume(job_id: int | None = Query(None, ge=1, le=INT64_MAX), format: Literal["docx", "pdf"] = "docx",
               session: Session = Depends(get_session), user: User = Depends(ext_user)):
    got = _resume_file(session, user, job_id, format)
    if not got:
        raise HTTPException(400, "Upload a resume in FreshJobs first.")
    data, fn, mime = got
    return {"filename": fn, "mime": mime, "data_base64": base64.b64encode(data).decode()}


class ExtResultIn(BaseModel):
    url: str = Field(default="", max_length=2000)
    job_id: int | None = Field(None, ge=1, le=INT64_MAX)
    filled: int = 0
    missing: list[str] = Field(default_factory=list, max_length=100)
    submitted: bool = False
    confirmed: bool = False  # the employer's page said the application was received
    auto: bool = False  # submitted by the hands-off trial, not by the user's click
    stopped: str = Field(default="", max_length=300)  # why it stopped: a CAPTCHA, a required field, the cap...
    # Questions FreshJobs left blank that the user answered on the form, sent only when they tick "remember"
    learned: list[dict] = Field(default_factory=list, max_length=40)


@router.post("/api/ext/result")
def ext_result(body: ExtResultIn, session: Session = Depends(get_session), user: User = Depends(ext_user)):
    pick = _ext_pick(session, user, body.job_id, body.url)
    outcome = body.model_dump(exclude={"learned"}) | {"at": datetime.now(timezone.utc).isoformat()}
    if body.learned:
        row = session.get(ApplyAnswers, user.id)
        if row is not None:
            custom = dict((row.answers or {}).get("_custom") or {})
            for item in body.learned:
                key = apply_answers.norm_label(str(item.get("label") or ""))
                value = str(item.get("value") or "").strip()[:3000]
                if key and value and not re.search(r"sponsor|visa|authori[sz]ed|citizen", key):
                    custom[key] = value  # visa answers are only ever the saved ones, never learned from a form
            row.answers = dict(row.answers or {}) | {"_custom": custom}
            session.commit()
    if pick:
        pick.outcome = outcome
        session.commit()
        if body.submitted:
            mark_applied(session, user, pick, "extension-auto" if body.auto else "extension-fill")
    if body.submitted and body.auto:
        record("apply_ext_submitted", user.id, f"job {pick.job_id if pick else '?'}: confirmed={body.confirmed}")
    elif body.submitted:
        record("apply_ext_filled", user.id, f"job {pick.job_id if pick else '?'}: sent by the user")
    elif body.stopped:
        record("apply_ext_stopped", user.id, f"job {pick.job_id if pick else '?'}: {body.stopped[:120]}")
    return {"ok": True, "pick_id": pick.id if pick else None}
