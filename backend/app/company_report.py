"""The job panel's company report: what an international student would want to know about an employer before
applying, each fact with a link to where it comes from, and "not found" where we have nothing.

    GET /api/jobs/{id}/company-report

Sections: layoffs (the states' WARN notices, app/warn.py), H-1B history (DOL LCA filings and USCIS approvals),
E-Verify (needed for STEM OPT), employee reviews (links only: Glassdoor, Indeed and Blind forbid automated reading,
so nothing is fetched or quoted), red flags from what we already know about the job and employer, and three
questions to ask the recruiter, built by rules from those facts (no AI, so no made-up claims).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import warn
from app.auth import current_user
from app.db import get_session
from app.models import Job, User

router = APIRouter()

DOL_LCA = "https://www.dol.gov/agencies/eta/foreign-labor/performance"
USCIS_HUB = "https://www.uscis.gov/tools/reports-and-studies/h-1b-employer-data-hub"
EVERIFY_SEARCH = "https://www.e-verify.gov/e-verify-employer-search"
RECENT_LAYOFF_DAYS = 365
HIGH_DENIAL_SHARE = 0.2
DENIAL_MIN_PETITIONS = 10


def _search(base: str, q: str) -> str:
    return base + quote_plus(q)


def review_links(company: str) -> list[dict]:
    """Searches the person opens themselves; never fetched (the sites' terms forbid automated reading)."""
    quoted = f'"{company}"'
    return [
        {"label": "Glassdoor reviews", "url": _search("https://www.glassdoor.com/Search/results.htm?keyword=", company)},
        {"label": "Indeed company reviews", "url": _search("https://www.indeed.com/companies/search?q=", company)},
        {"label": "Blind posts", "url": _search("https://www.google.com/search?q=", f"site:teamblind.com {quoted}")},
        {"label": "Layoff news (past year)",
         "url": _search("https://www.google.com/search?tbm=nws&tbs=qdr:y&q=", f"{quoted} layoffs")},
        {"label": "layoffs.fyi tracker", "url": "https://layoffs.fyi/"},
    ]


def _month(d: date | None) -> str:
    return d.strftime("%B %Y") if d else "an unknown date"


def flags_and_questions(job: Job, facts: dict, today: date, needs_sponsorship: bool = True) -> tuple[list[dict], list[str]]:
    """Red flags (level warn/info/ok, text, source) and the three questions to ask, from the report's facts."""
    employer = facts["employer"]
    flags: list[dict] = []
    posting = {"label": "the posting", "url": job.url}
    layoffs = facts["layoffs"]
    recent = [n for n in layoffs if n["notice_date"] and n["notice_date"] >= today - timedelta(days=RECENT_LAYOFF_DAYS)]
    if recent:
        people = sum(n["employees"] for n in recent)
        flags.append({"level": "warn", "text": f"{len(recent)} WARN layoff notice{'s' if len(recent) > 1 else ''} in the "
                      f"last 12 months ({people:,} employees), latest {_month(recent[0]['notice_date'])}",
                      "source": {"label": f"{recent[0]['state_name']} WARN list", "url": recent[0]["source_url"]}})
    if job.no_sponsor:
        flags.append({"level": "warn", "text": "The posting rules out visa sponsorship" +
                      (" (you need it)" if needs_sponsorship else ""), "source": posting})
    if job.employer_kind in ("consultancy", "staffing"):
        flags.append({"level": "warn", "text": "A staffing firm: you'd likely work at a client" if job.employer_kind == "staffing"
                      else "A consultancy: you may be placed at client sites",
                      "source": {"label": "DOL H-1B filings", "url": DOL_LCA}})
    if job.listing_flag == "scam":
        flags.append({"level": "warn", "text": "The posting shows signs of a job scam", "source": posting})
    elif job.listing_flag == "mlm":
        flags.append({"level": "warn", "text": "Reads like MLM / commission-only sales recruiting", "source": posting})
    elif job.listing_flag == "blast":
        flags.append({"level": "warn", "text": "The same ad is posted in many cities", "source": None})
    fresh = facts.get("freshness") or {}
    if fresh.get("verdict") == "stale":
        flags.append({"level": "warn", "text": "Possibly stale: " + "; ".join(fresh.get("reasons") or [])[:200],
                      "source": None})
    if job.is_repost:
        flags.append({"level": "info", "text": "A repeat of an earlier posting", "source": None})
    h1b = facts["h1b"]
    if not h1b["filings"]:
        flags.append({"level": "info", "text": "No H-1B filings found under this name (it may file under another legal name)",
                      "source": {"label": "DOL H-1B filings", "url": DOL_LCA}})
    latest = (facts["uscis"] or {}).get("years", [None])[0] if facts["uscis"] else None
    if latest:
        decided = latest["approvals"] + latest["denials"]
        if decided >= DENIAL_MIN_PETITIONS and latest["denials"] / decided >= HIGH_DENIAL_SHARE:
            flags.append({"level": "warn", "text": f"USCIS denied {latest['denials']} of {decided} H-1B petitions "
                          f"in FY{latest['fiscal_year']}", "source": {"label": "USCIS H-1B Employer Data Hub", "url": USCIS_HUB}})
    ev = facts["everify"]
    if ev is None:
        flags.append({"level": "info", "text": "Not found in E-Verify (STEM OPT needs an E-Verify employer; it may be "
                      "enrolled under another name)", "source": {"label": "E-Verify employer search", "url": EVERIFY_SEARCH}})
    elif ev["status"] == "ended":
        flags.append({"level": "warn", "text": "Its E-Verify enrollment has ended (STEM OPT needs E-Verify)",
                      "source": {"label": "E-Verify employer search", "url": EVERIFY_SEARCH}})
    if job.sponsors_text:
        flags.append({"level": "ok", "text": "The posting says it sponsors visas", "source": posting})
    if h1b["filings"] >= 10:
        flags.append({"level": "ok", "text": f"{h1b['filings']:,} certified H-1B filings",
                      "source": {"label": "DOL H-1B filings", "url": DOL_LCA}})
    if (facts.get("momentum") or {}).get("surge"):
        flags.append({"level": "ok", "text": f"Hiring picked up: {facts['momentum']['week']} new IT jobs this week",
                      "source": None})

    questions: list[str] = []
    if layoffs:
        n = layoffs[0]
        questions.append(f"I saw {employer} filed a WARN layoff notice in {n['state_name']} in {_month(n['notice_date'])}. "
                         "How did that affect this team, and is this role new headcount or a backfill?")
    if job.no_sponsor:
        questions.append("The posting says sponsorship isn't available. Is that firm for someone on STEM OPT now who "
                         "would need H-1B sponsorship later?")
    elif job.sponsors_text or h1b["filings"] >= 10:
        questions.append(f"{employer} has sponsored H-1B visas before. Can this specific role support STEM OPT "
                         "(E-Verify) now and H-1B sponsorship later?")
    else:
        questions.append("Can this role support STEM OPT (E-Verify) now and H-1B sponsorship later?")
    if job.employer_kind == "staffing":
        questions.append(f"Is this a direct hire with {employer}, or a contract placement at a client? Who would sponsor?")
    elif fresh.get("verdict") == "stale" or job.is_repost:
        questions.append("This role seems to have been open for a while. What has made it hard to fill?")
    questions.append("What would success look like in the first 90 days, and how is the team measured?")
    questions.append("How many people has the team hired in the last year, and how long have they stayed?")
    return flags, questions[:3]


def build(session: Session, job: Job, user: User | None = None, today: date | None = None) -> dict:
    from app import employer_signals
    from app.everify import lookup as everify_lookup
    from app.h1b import role_history
    from app.main import _sponsor_info
    from app.recruiters import short_company
    from app.uscis import lookup as uscis_lookup

    today = today or datetime.now(timezone.utc).date()
    employer = job.company_name or job.company.name
    short = short_company(employer) or employer
    sponsor = _sponsor_info(session, employer) or {}
    history = role_history(session, employer, job.title) or {}
    match = history.get("match")
    facts = {
        "employer": short,
        "layoffs": warn.notices_for(session, employer, today=today),
        "h1b": {"filings": sponsor.get("filings", 0), "employers": sponsor.get("employers", []),
                "role": {"title": match["soc_title"], "filings": match["filings"], "median_wage": match["median_wage"],
                         "low_wage": match["low_wage"], "high_wage": match["high_wage"]} if match else None},
        "uscis": uscis_lookup(session, employer),
        "everify": everify_lookup(session, employer),
        "freshness": employer_signals.freshness(session, job),
        "momentum": employer_signals.momentum(session, [job.company_key]).get(job.company_key) if job.company_key else None,
    }
    needs = True
    if user is not None:
        from app.pipeline.scoring import get_profile

        profile = get_profile(session, user.id)
        needs = profile.needs_sponsorship if profile and profile.needs_sponsorship is not None else True
    flags, questions = flags_and_questions(job, facts, today, needs)
    ev = facts["everify"]
    uscis = facts["uscis"]
    states = warn.states_checked(session)
    loaded = {st["state"] for st in states}
    missing = sorted(code for code in warn.NOT_READ if code not in loaded)  # files fill some of them
    return {
        "employer": short,
        "layoffs": {"notices": facts["layoffs"], "states": states,
                    "note": "Only employers with 100+ staff must file, and some states can't be read ("
                            + ", ".join(missing) + "): no notice here is not proof there were no layoffs."},
        "h1b": {**facts["h1b"], "sources": [{"label": "DOL H-1B (LCA) disclosure data", "url": DOL_LCA},
                                            {"label": "USCIS H-1B Employer Data Hub", "url": USCIS_HUB}],
                "uscis_years": (uscis or {}).get("years", [])[:3]},
        "everify": {"status": ev["status"] if ev else "not_found", "since": ev["since"] if ev else None,
                    "ended": ev["ended"] if ev else None, "name": ev["name"] if ev else None,
                    "source": {"label": "E-Verify employer search", "url": EVERIFY_SEARCH}},
        "reviews": review_links(short),
        "flags": flags,
        "questions": questions,
    }


@router.get("/api/jobs/{job_id}/company-report")
def company_report(job_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return build(session, job, user)
