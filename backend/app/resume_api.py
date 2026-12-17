"""The ATS resume builder's API (app/resume_ats.py does the work, app/resume_docx.py writes the file).

GET  /api/resume/ats            the readiness check of the user's own resume (reads it into sections once, by AI)
PUT  /api/resume/structured     the user's edits to the sections; answers with the edited version's own check
DELETE /api/resume/structured   drop the edits: the sections are read from the uploaded resume again
POST /api/resume/fix            "Fix it for me": AI takes repeated skills out of the lines that need them least,
                                every edit checked to remove words only; nothing is saved until the user applies it
POST /api/resume/docx           an ATS-friendly .docx of the sections given (their resume, or a tailored version),
                                read back before it is sent; X-Roundtrip-Lost says what a parser would lose
GET  /api/jobs/{id}/resume-fit  the posting's skills against the resume, and the knockout questions it implies
POST /api/jobs/{id}/tailor      the resume reworded for that job by AI, every edit checked (TAILORINGS_PER_DAY)
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Literal
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import matching, resume_ats
from app.activity import record
from app.auth import current_user, viewing_as
from app.config import settings
from app.db import get_session
from app.models import Activity, Job, ResumeTailoring, User, UserProfile
from app.resume_docx import build_docx
from app.resume_pdf import build_pdf

log = logging.getLogger(__name__)
router = APIRouter()

FIXES_PER_DAY = 10  # "Fix it for me" runs per user a day (small requests; the admin: no limit)
TAILORINGS_PER_DAY = 5  # per user (the admin: no limit); the free AI plan has about 45 a day for everyone
DEGREE_RANK = {"": 0, "bachelors": 1, "masters": 2, "phd": 3}


def _profile(session: Session, user: User) -> UserProfile:
    from app.pipeline.scoring import get_profile

    profile = get_profile(session, user.id)
    if not profile or not (profile.resume_text or "").strip():
        raise HTTPException(400, "Upload a resume in My profile first.")
    return profile


def _hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "ignore")).hexdigest()


def _no_admin_peek(request: Request) -> None:
    if viewing_as(request):  # the admin viewing as a user never sees resume content
        raise HTTPException(403, "Resume content is private, even when viewing as this user.")


def _ai_ready() -> None:
    if not settings.groq_api_key:
        raise HTTPException(503, "The AI resume reader isn't set up on this server.")


def _busy(e: httpx.HTTPStatusError) -> HTTPException:
    if e.response.status_code == 429:
        return HTTPException(503, "The free AI service is busy right now. Try again in a minute.")
    log.warning("Resume AI call failed: %s", e)
    return HTTPException(502, "The AI service didn't answer. Try again shortly.")


def structured(session: Session, profile: UserProfile) -> tuple[dict | None, list[str]]:
    """The resume's sections, read by AI once per resume text and saved; problems lists anything the reader
    returned that isn't in the resume (shown to the user to fix)."""
    h = _hash(profile.resume_text)
    if profile.resume_structured and profile.structured_hash == h:
        return profile.resume_structured, []
    _ai_ready()
    try:
        r, problems, _tokens = resume_ats.structure(profile.resume_text)
    except httpx.HTTPStatusError as e:
        raise _busy(e)
    if r is not None:
        profile.resume_structured, profile.structured_hash = r, h
        session.commit()
    return r, problems


def version_check(r: dict | None) -> dict | None:
    """The ATS check of our own file of these sections, scored like any upload: the .docx is built, read back
    the way a parser reads it, and run through the same checks. lost: what the read-back of the Word file or the
    PDF missed (the PDF's marked "PDF: ")."""
    if not r:
        return None
    data = build_docx(r)
    text = matching.resume_text("resume.docx", data)
    check = resume_ats.readiness("resume.docx", data, text, r)
    pdf_lost = ["PDF: " + x for x in resume_ats.roundtrip(r, build_pdf(r))]
    return check | {"lost": resume_ats.roundtrip(r, data) + pdf_lost}


@router.get("/api/resume/ats")
def ats_check(request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """How reliably an applicant tracking system reads this resume, with each problem and the sections read."""
    _no_admin_peek(request)
    profile = _profile(session, user)
    r, problems = structured(session, profile)
    check = resume_ats.readiness(profile.filename, profile.resume_file, profile.resume_text, r)
    version = version_check(r)
    return {"readiness": check, "structured": r, "reader_problems": problems, "filename": profile.filename,
            "has_file": bool(profile.resume_file), "our_file_lost": version["lost"] if version else [],
            "version": version}


class StructuredIn(BaseModel):
    resume: dict


@router.put("/api/resume/structured")
def save_structured(body: StructuredIn, request: Request, session: Session = Depends(get_session),
                    user: User = Depends(current_user)):
    """The user's own edits to the sections (it's their resume: any change they make is theirs). Tailoring and the
    downloads use them from now on, until a new resume is uploaded."""
    _no_admin_peek(request)
    profile = _profile(session, user)
    profile.resume_structured = _clean_resume(body.resume)
    profile.structured_hash = _hash(profile.resume_text)
    session.commit()
    record("resume_sections_edited", user.id)
    return {"structured": profile.resume_structured, "version": version_check(profile.resume_structured)}


@router.delete("/api/resume/structured")
def reset_structured(request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Drops the edits; the next check reads the sections from the uploaded resume again."""
    _no_admin_peek(request)
    profile = _profile(session, user)
    profile.resume_structured, profile.structured_hash = None, ""
    session.commit()
    return {"ok": True}


def _clean_resume(r: dict) -> dict:
    """Keeps only the schema's fields, as strings and lists of strings, so a saved resume always builds."""
    def s(v) -> str:
        return str(v or "")[:2000]

    def strs(v) -> list[str]:
        return [s(x) for x in (v or []) if str(x or "").strip()][:60] if isinstance(v, list) else []

    def rows(v, n: int) -> list[dict]:  # a list of sections; anything else (a number, a string, an object) is none
        return [x for x in v[:n] if isinstance(x, dict)] if isinstance(v, list) else []

    c = r.get("contact") if isinstance(r.get("contact"), dict) else {}
    return {
        "contact": {"name": s(c.get("name")), "email": s(c.get("email")), "phone": s(c.get("phone")),
                    "location": s(c.get("location")), "links": strs(c.get("links"))},
        "summary": s(r.get("summary")),
        "experience": [{k: s(e.get(k)) for k in ("title", "company", "location", "start", "end")} | {"bullets": strs(e.get("bullets"))}
                       for e in rows(r.get("experience"), 30)],
        "projects": [{k: s(p.get(k)) for k in ("name", "detail")} | {"bullets": strs(p.get("bullets"))}
                     for p in rows(r.get("projects"), 30)],
        "education": [{k: s(e.get(k)) for k in ("degree", "school", "location", "start", "end", "detail")}
                      for e in rows(r.get("education"), 10)],
        "skills": [{"group": s(g.get("group")), "items": strs(g.get("items"))} for g in rows(r.get("skills"), 20)],
        "certifications": strs(r.get("certifications")),
    }


@router.post("/api/resume/fix")
def fix_resume(request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Proposed removals of repeated skills, checked to add nothing; the user picks which to keep and saves them
    through PUT /api/resume/structured."""
    _no_admin_peek(request)
    profile = _profile(session, user)
    r, _problems = structured(session, profile)
    if not r:
        raise HTTPException(502, "The resume couldn't be read into sections. Try again shortly.")
    if not user.is_admin:
        since = datetime.now(timezone.utc) - timedelta(days=1)
        used = session.scalar(select(func.count()).select_from(Activity).where(
            Activity.user_id == user.id, Activity.kind == "resume_fixed", Activity.at >= since)) or 0
        if used >= FIXES_PER_DAY:
            raise HTTPException(429, f"You've used today's {FIXES_PER_DAY} fixes. Edit the lines by hand, or try tomorrow.")
    text = matching.resume_text("resume.docx", build_docx(r))
    before = resume_ats.repeated_terms(text, r, at=1)
    if not before:
        return {"edits": [], "rejected": [], "before": {}, "after": {}}
    _ai_ready()
    try:
        edits, rejected, after, tokens = resume_ats.fix_repeats(r, text)
    except httpx.HTTPStatusError as e:
        raise _busy(e)
    record("resume_fixed", user.id, f"{len(edits)} edits, {len(rejected)} rejected, {tokens} tokens")
    return {"edits": edits, "rejected": rejected, "before": before, "after": after}


class DocxIn(BaseModel):
    resume: dict
    filename: str = ""
    format: Literal["docx", "pdf"] = "docx"


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def build_file(r: dict, fmt: str = "docx") -> tuple[bytes, str, str]:
    """(bytes, extension, mime) of the ATS-friendly file in the format asked for."""
    if fmt == "pdf":
        return build_pdf(r), "pdf", "application/pdf"
    return build_docx(r), "docx", DOCX_MIME


@router.post("/api/resume/docx")
def resume_docx(body: DocxIn, user: User = Depends(current_user)):
    """The ATS-friendly Word or PDF file of the sections given, checked by reading it back like a parser would."""
    r = _clean_resume(body.resume)
    data, ext, mime = build_file(r, body.format)
    lost = resume_ats.roundtrip(r, data)
    name = "".join(ch for ch in (body.filename or (r["contact"]["name"] or "Resume").replace(" ", "_") + "_Resume")
                   if ch.isalnum() or ch in "_-")[:80] or "Resume"
    return Response(data, media_type=mime,
                    headers={"Content-Disposition": f'attachment; filename="{name}.{ext}"',
                             "X-Roundtrip-Lost": str(len(lost)), "Access-Control-Expose-Headers": "X-Roundtrip-Lost"})


def _knockouts(job: Job, profile: UserProfile) -> list[dict]:
    """What the application form will likely ask that no resume changes: the real auto-rejection path."""
    out = []
    if job.no_sponsor and profile.needs_sponsorship:
        out.append({"level": "fail", "text": "The posting rules out visa sponsorship (or OPT/CPT). Application forms "
                    "usually ask this, and a \"yes, I need sponsorship\" answer is often rejected automatically. "
                    "Answer honestly; a referral or a recruiter message is the better route here."})
    if job.min_years and profile.years is not None and profile.years + 0.5 < job.min_years:
        out.append({"level": "warn", "text": f"Asks for {job.min_years:g}+ years; your resume shows about "
                    f"{profile.years:.1f}. Forms often ask for years of experience."})
    need = matching.required_degree(job.description or "")
    if need and DEGREE_RANK.get(need, 0) > DEGREE_RANK.get(profile.degree or "", 0):
        out.append({"level": "warn", "text": f"Asks for a {need.replace('s', '').replace('phd', 'PhD')} degree or higher; "
                    "your resume shows a lower one."})
    return out


def _job(session: Session, job_id: int) -> Job:
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    return job


@router.get("/api/jobs/{job_id}/resume-fit")
def resume_fit(job_id: int, request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """The posting's skills against the resume (no AI, instant), and the knockout questions it implies."""
    _no_admin_peek(request)
    profile = _profile(session, user)
    job = _job(session, job_id)
    r = profile.resume_structured if profile.structured_hash == _hash(profile.resume_text) else None
    fit = resume_ats.job_fit(r or {}, profile.resume_text, job.title, job.description or "")
    saved = session.scalar(select(ResumeTailoring).where(ResumeTailoring.user_id == user.id, ResumeTailoring.job_id == job_id))
    return {"fit": fit, "knockouts": _knockouts(job, profile), "described": len(job.description or "") >= 100,
            "tailored": saved.result if saved and saved.profile_hash == _hash(profile.resume_text) else None,
            "tailorings_left": _left(session, user)}


def _left(session: Session, user: User) -> int | None:
    if user.is_admin:
        return None
    since = datetime.now(timezone.utc) - timedelta(days=1)
    used = session.scalar(select(func.count()).select_from(Activity).where(
        Activity.user_id == user.id, Activity.kind == "resume_tailored", Activity.at >= since)) or 0
    return max(0, TAILORINGS_PER_DAY - used)


@router.post("/api/jobs/{job_id}/tailor")
def tailor_for_job(job_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """The resume reworded for this job. Every AI edit is checked: one that names a skill or figure the resume
    doesn't have is retried once, then dropped (listed in report.rejected)."""
    profile = _profile(session, user)
    job = _job(session, job_id)
    if len(job.description or "") < 100:
        raise HTTPException(400, "This job has no description to tailor to yet. Open it once to load the description.")
    left = _left(session, user)
    if left == 0:
        raise HTTPException(429, f"You've used today's {TAILORINGS_PER_DAY} tailorings. More tomorrow.")
    r, _problems = structured(session, profile)
    if not r:
        raise HTTPException(502, "The resume couldn't be read into sections. Try again shortly.")
    _ai_ready()
    try:
        new, report, tokens = resume_ats.tailor(r, job.title, job.company_name, job.description or "")
    except httpx.HTTPStatusError as e:
        raise _busy(e)
    if new is None:
        raise HTTPException(502, "The AI gave no usable answer. Try again.")
    before = resume_ats.job_fit(r, resume_ats.resume_text_of(r), job.title, job.description or "")
    after = resume_ats.job_fit(new, resume_ats.resume_text_of(new), job.title, job.description or "")
    lost = resume_ats.roundtrip(new, build_docx(new)) + ["PDF: " + x for x in resume_ats.roundtrip(new, build_pdf(new))]
    result = {"original": r, "tailored": new, "report": report, "fit_before": before, "fit_after": after,
              "our_file_lost": lost, "job": {"id": job.id, "title": job.title, "company": job.company_name},
              "at": datetime.now(timezone.utc).isoformat()}
    row = session.scalar(select(ResumeTailoring).where(ResumeTailoring.user_id == user.id, ResumeTailoring.job_id == job_id))
    if row is None:
        row = ResumeTailoring(user_id=user.id, job_id=job_id)
        session.add(row)
    row.created_at, row.profile_hash, row.result = datetime.now(timezone.utc), _hash(profile.resume_text), result
    session.commit()
    record("resume_tailored", user.id, f"job {job_id}: {report['changed']} edits, {len(report['rejected'])} rejected, {tokens} tokens")
    return result | {"tailorings_left": _left(session, user)}
