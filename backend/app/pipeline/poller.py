"""Fetch every source, record new/closed/reposted jobs, and send alerts.

Run one poll by hand:  python -m app.pipeline.poller --once
"""

import argparse
import asyncio
import contextlib
import logging
import math
import re
import socket
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func, inspect, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.util import identity_key

from app.config import settings
from app.db import SessionLocal, init_db, is_sqlite
from app.h1b import job_employer_kind, sponsor_index
from app.models import Company, Job, JobEvent, JobLocation, UserPrefs
from app.pipeline.dedupe import find_original, fingerprint
from app.pipeline.listing_quality import listing_flag
from app.pipeline.tech_roles import classify_job, ruled_out as tech_ruled_out
from app.pipeline.visa_reader import apply_verdict, verdict_for
from app.pipeline.discovery import discover
from app.pipeline.harvest import harvest
from app.pipeline.liveness import verify_due
from app.pipeline.startup_lists import maybe_sync_lists
from app.pipeline.startups import maybe_sync_yc
from app.pipeline.filters import foreign_region, is_us_location, role_matches
from app.pipeline.locations import parse_locations
from app.pipeline.pay import per_year, sane_pay, stated_pay
from app.pipeline.normalize import clean_title, company_key, experience_level, experience_years, listed_window, seniority
from app.everify import status_for as everify_status
from app.pipeline.sponsorship import find_no_sponsor_phrase, mentions_everify, says_sponsors, student_visa_signal
from app.prefs import get_prefs, sync_companies
from app.sources import ADAPTERS, NormalizedJob, http_util

log = logging.getLogger(__name__)

USER_AGENT = "job-portal-personal/0.1 (personal job search tool)"
# How stale a still-listed job's last_seen_at may get before it is rewritten (see process_company).
LAST_SEEN_RESOLUTION = timedelta(hours=24)  # was 6 h: on the cloud server's slow disk those rewrites (~80 a second
# across 1.8M jobs) were a quarter of the fast lane's saving time; aggregators close after stale_days (14), so a day is enough



UNDATED_BASELINE_AGE = timedelta(days=7)  # a first-scan job with no date: see process_company
# A board back after a long outage (iCIMS, 2026-12-17 to -24) lists everything posted meanwhile at once. Such a job is
# "found" at its best estimate of going live (its posted date in the gap, else the gap's middle), not "now", when
# that is more than CATCH_UP_NEW old: else a week of postings tops "newest found" and alerts as new.
CATCH_UP_GAP = timedelta(hours=6)
CATCH_UP_NEW = timedelta(hours=24)


def caught_up_found_at(posted_at, now, gap_start):
    """When a job first seen after a gap of CATCH_UP_GAP+ in a board's checks should count as found (see above)."""
    if gap_start is None or now - gap_start < CATCH_UP_GAP:
        return now
    if posted_at is not None and gap_start <= posted_at <= now:
        est = posted_at
    else:
        est = gap_start + (now - gap_start) / 2
    return est if now - est > CATCH_UP_NEW else now

def _ai_rescued(session: Session, title: str) -> bool:
    """Whether pipeline/ai_titles' nightly review called this title IT (cached; never fails a save)."""
    from app.pipeline import ai_titles

    try:
        with session.no_autoflush:
            return ai_titles.rescued(session, title)
    except Exception:
        return False


def _reported_not_it(session: Session, title: str) -> bool:
    """Whether the admin reported this title "Not an IT job" (cached; never fails a save)."""
    from app.pipeline import ai_titles

    try:
        with session.no_autoflush:
            return ai_titles.reported(session, title)
    except Exception:
        return False


def _ai_rejected(session: Session, title: str) -> bool:
    """Whether the nightly AI review called this "could be IT" title clearly not IT (cached; never fails a save)."""
    from app.pipeline import ai_titles

    try:
        with session.no_autoflush:
            return ai_titles.rejected(session, title)
    except Exception:
        return False


def _board_setting(session: Session, which: str, company_id: int | None):
    """A nightly step's per-board verdict (cached in each process; never fails a save): "staffing" gives
    staffing_review.label_for, "store" store_boards.is_store_board."""
    try:
        with session.no_autoflush:
            if which == "staffing":
                from app.pipeline.staffing_review import label_for
                return label_for(session, company_id)
            from app.pipeline.store_boards import is_store_board
            return is_store_board(session, company_id)
    except Exception:
        return None


def apply_flags(session: Session, job: Job, prefs: UserPrefs) -> None:
    """Compute every derived field of a job from its raw data."""
    # A blank line (Lever) or a stub ("Category: … Terms: …" from the SimplifyJobs list) isn't a description.
    job.described = len((job.description or "").strip()) >= MIN_DESCRIPTION_CHARS
    job.company_key = company_key(job.company_name or "")
    job.fingerprint = fingerprint(job.company_key, job.title, job.location)
    job.seniority = seniority(job.title)
    job.min_years = experience_years(job.description)
    job.exp_level = experience_level(job.min_years, job.seniority)
    job.role_match = role_matches(job.title, prefs.include_keywords, prefs.exclude_keywords)
    job.us_eligible = is_us_location(job.location, job.remote)
    job.student_visa = student_visa_signal(job.description)
    # Ruling out OPT/CPT ("not eligible for visa sponsorship (H1B, OPT/CPT)") rules out an F-1 student too.
    job.no_sponsor = find_no_sponsor_phrase(job.description) is not None or job.student_visa == "excluded"
    job.everify_text = mentions_everify(job.description)
    job.sponsors_text = not job.no_sponsor and says_sponsors(job.description)
    apply_verdict(job, verdict_for(session, job.id))  # the AI visa reader's additions, once it has read the job
    job.everify = everify_status(session, job.company_name or "")
    job.h1b_filings = sponsor_index(session).filings(job.company_name or "")
    job.employer_kind = job_employer_kind(job.company_name or "", job.company.ats if job.company else "",
                                          sponsor_index(session))
    if (ai_kind := _board_setting(session, "staffing", job.company_id)) is not None:
        job.employer_kind = ai_kind  # the AI staffing review's verdict on this board (pipeline/staffing_review)
    # "blast" (copies of one posting in many cities) is decided across jobs by pipeline/blasting, not from this
    # job's text: re-reading the job keeps it.
    job.listing_flag = listing_flag(job.title, job.description) or ("blast" if job.listing_flag == "blast" else None)
    if job.it_role != "kept":  # a person marked it as IT ("This is an IT job"): never relabelled
        job.it_role = classify_job(job.title, job.description)
        if job.it_role == "other" and _ai_rescued(session, job.title) and not tech_ruled_out(job.title):  # the nightly AI review called this title IT
            job.it_role = "edge"
        elif job.it_role == "edge" and _board_setting(session, "store", job.company_id):
            job.it_role = "other"  # a vague title on a store/plant chain's board (pipeline/store_boards)
        elif job.it_role == "edge" and _ai_rejected(session, job.title):
            job.it_role = "other"  # the nightly AI review called this title clearly not IT
        if job.it_role != "other" and _reported_not_it(session, job.title):
            job.it_role = "other"  # the admin reported this title "Not an IT job" in the Feed
    job.places =[JobLocation(city=p.city, state=p.state, country=p.country) for p in parse_locations(job.location)]
    if not job.places and (region := foreign_region(job.location)):
        # A remote job open only in "Europe", "Asia", "EMEA" has no city to parse, and the US feed shows remote jobs
        # with no place: 12 of the newest 3,000 were abroad (2026-12-19). The region becomes its place.
        job.places = [JobLocation(country=region)]
    if job.pay_source != "ats" and job.description:  # the ATS's own pay field wins over the text
        if found := stated_pay(job.description):
            job.pay_min, job.pay_max, job.pay_period = found
            job.pay_currency, job.pay_source = "USD", "text"
    if job.pay_min is not None:
        job.pay_min, job.pay_max, job.pay_period = sane_pay(job.pay_min, job.pay_max, job.pay_period)
        if job.pay_min is None:
            job.pay_currency = job.pay_source = None
    job.pay_year = per_year(job.pay_min, job.pay_max, job.pay_period, job.pay_currency)
    job.listed_at, job.listed_until = listed_window(job.posted_at, job.first_seen_at, job.baseline, job.listed_earliest)


def drop_description_if_not_it(job: Job) -> None:
    """Keep no description for a job that is clearly not IT (it_role "other") and in nobody's For you, once its
    flags are derived from it (2026-12-07, the user's decision; scripts/drop_non_it_descriptions.py did the saved
    ones). Non-IT jobs were ~78% of open jobs and their descriptions ~9 GB of the database. described = NULL marks
    "dropped on purpose": enrichment asks only for described = 0, so it never fetches them again, and opening such a
    job in the Feed fetches its description on demand (POST /api/jobs/{id}/describe, which re-runs apply_flags)."""
    if job.it_role == "other" and not job.role_match and job.described:
        job.description = ""
        job.described = None


def refresh_role_match(include: list[str], exclude: list[str], batch: int = 50_000) -> int:
    """Recompute role_match for every job from its title; returns how many changed.

    Reads only (id, title, role_match) and writes only the rows whose answer changes, in batches, so it
    takes seconds over a million jobs. Loading whole Job rows (with descriptions) took minutes and held
    the write lock. Runs at startup (the matching rules may have changed) and when the keywords do.
    """
    changed, last_id = 0, 0
    verdicts: dict[str, bool] = {}  # many jobs share a title: match each distinct title once
    while True:
        with SessionLocal() as session:
            rows = session.execute(
                select(Job.id, Job.title, Job.role_match).where(Job.id > last_id).order_by(Job.id).limit(batch)).all()
            if not rows:
                return changed
            last_id = rows[-1][0]
            updates = []
            for i, t, old in rows:
                m = verdicts.get(t or "")
                if m is None:
                    m = verdicts[t or ""] = role_matches(t or "", include, exclude)
                if m != bool(old):
                    updates.append({"i": i, "m": m})
            if updates:
                session.execute(text("UPDATE jobs SET role_match = :m WHERE id = :i"), updates)
                session.commit()
                changed += len(updates)


def refresh_role_match_for(terms: list[str], include: list[str], exclude: list[str], batch: int = 5_000) -> int | None:
    """Recheck role_match only for jobs whose title contains one of `terms` (role keywords just added or removed).

    Every other job's answer can't change, so this finds the candidates through the title index (jobs_fts)
    and takes a second or two where refresh_role_match reads all 1.7M titles (about a minute). Returns how
    many changed, or None when there's no title index (not SQLite) and the full refresh is needed instead.
    """
    from app.db import is_sqlite
    from app.pipeline.search import fts_any_term

    match = fts_any_term([t for t in terms if t.strip()])
    if not is_sqlite or not match:
        return None
    with SessionLocal() as session:
        rows = session.execute(
            text("SELECT id, title, role_match FROM jobs WHERE id IN (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH :m)"),
            {"m": match},
        ).all()
        updates = [{"i": i, "m": m} for i, t, old in rows if (m := role_matches(t or "", include, exclude)) != bool(old)]
        for start in range(0, len(updates), batch):
            session.execute(text("UPDATE jobs SET role_match = :m WHERE id = :i"), updates[start : start + batch])
            session.commit()
    return len(updates)


# Shorter than this, a job counts as having no description (enrichment and the UI fetch it again).
MIN_DESCRIPTION_CHARS = 100

# Failed polls in a row after which a never-working board is switched off, by its answer: "not found" (404,
# 410) and "no such site" (422: Workday's unknown tenant or site, Polymer) are dead links; 403 may be a
# temporary block, so it takes longer. On 2026-11-10, 160 Workday 422s, 54 Workday 403s and 10 Polymer 422s
# from discovery had never worked and were retried every 3 hours. A board that ever worked is never switched off.
# Since 2026-11-12 also 400 and 401 (a wrong slug or a private board: Check24, Gensler, Mercari, a SmartRecruiters
# "board" named robots.txt from crawl data), and server errors after 20 tries in a row (about 2.5 days at one try
# every 3 hours: three Whole Foods Workday sites had answered 502 every time since they were found).
DEAD_BOARD_FAILS = 3
SERVER_ERROR_FAILS = 20
DEAD_BOARD_RULES = {"HTTP 404": DEAD_BOARD_FAILS, "HTTP 410": DEAD_BOARD_FAILS, "HTTP 422": DEAD_BOARD_FAILS,
                    "HTTP 400": DEAD_BOARD_FAILS, "HTTP 401": DEAD_BOARD_FAILS, "HTTP 403": 10,
                    "HTTP 500": SERVER_ERROR_FAILS, "HTTP 502": SERVER_ERROR_FAILS, "HTTP 503": SERVER_ERROR_FAILS,
                    "HTTP 504": SERVER_ERROR_FAILS}


# Any other error on a board that has never worked, after this many tries in a row (about 30 hours at one try
# every 3 hours). Adapters say "this isn't a board" with a ValueError ("no Avature job sitemap for ...", "no Taleo
# REST career section at ..."), and a host that no longer exists fails to resolve. On 2026-11-15, 15 Avature and
# Taleo "boards" from discovery had failed 7 to 37 times each and were still retried: loan and IT-support
# sign-in portals taken for Avature, sites behind a bot challenge, and front ends of boards tracked already.
# Timeouts and rate limits are left out: those boards may well work.
NEVER_WORKED_FAILS = 10
TEMPORARY_ERRORS = ("ReadTimeout", "ConnectTimeout", "PoolTimeout", "WriteTimeout", "HTTP 429")


def is_dead_board(company: Company, error: str) -> bool:
    if company.last_ok_at is not None:
        return False
    code = " ".join(str(error).split()[:2])  # "HTTP 404"
    if code in DEAD_BOARD_RULES:
        return company.fail_streak >= DEAD_BOARD_RULES[code]
    if str(error).startswith(TEMPORARY_ERRORS) or code.startswith("HTTP"):
        return False
    return company.fail_streak >= NEVER_WORKED_FAILS


# A board that worked before but now says "not found" has usually moved: the employer switched ATS (Parloa,
# Mindbody, Kayak and ClassPass went from Greenhouse to Ashby) or took its board down. Failed fetches close no
# jobs, so its open jobs stayed in the Feed for good (ClassPass: 51, from a board gone since 2026-11-12), and
# it was retried every 3 hours. After MOVED_BOARD_DAYS of nothing but "not found" (at least MOVED_BOARD_FAILS
# tries, so a short outage never counts), it's switched off and its open jobs are closed. Discovery and
# harvesting add the new board when they meet it.
# 401 too ("Unable to verify": a Workday career site the employer unpublished, whose page redirects to Workday's
# "outage" page: BDO, Magellan Health, Mount Holyoke), and Workday's own 403 ("permission denied", 23andMe,
# Marmon). A 403 from other platforms is more often a temporary block (Rippling's Cloudflare, 2026-11-14), so it
# doesn't count there; Workday's blocks come as 429.
MOVED_BOARD_DAYS = 3
MOVED_BOARD_FAILS = 10
GONE_ERRORS = ("HTTP 404", "HTTP 410", "HTTP 401")
GONE_ERRORS_BY_ATS = {"workday": ("HTTP 403",)}


def is_gone_board(company: Company, error: str, now: datetime) -> bool:
    if company.last_ok_at is None:
        return False
    code = " ".join(str(error).split()[:2])
    gone = code in GONE_ERRORS or code in GONE_ERRORS_BY_ATS.get(company.ats, ())
    return (gone and (company.fail_streak or 0) >= MOVED_BOARD_FAILS
            and company.last_ok_at <= now - timedelta(days=MOVED_BOARD_DAYS))


def close_gone_board(session: Session, company: Company, now: datetime) -> int:
    """Switch off a board that's gone and close its open jobs (one 'closed' event each). Commits."""
    ids = list(session.scalars(select(Job.id).where(Job.company_id == company.id, Job.closed_at.is_(None))))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        session.execute(update(Job).where(Job.id.in_(chunk)).values(closed_at=now)
                        .execution_options(synchronize_session=False))
        session.add_all(JobEvent(job_id=j, kind="closed", at=now, detail="its board is gone (not found for days)")
                        for j in chunk)
    closed = set(ids)
    for obj in list(session.identity_map.values()):
        if isinstance(obj, Job) and obj.id in closed:
            session.expire(obj)
    company.enabled = False
    session.commit()
    return len(ids)


def close_stale_of_disabled(session: Session, now: datetime) -> int:
    """Close open jobs of switched-off sources not seen for stale_days. A source that's off is never polled, so
    its jobs never closed: The Muse's 1,275 and Adzuna's 640 stayed in the Feed for good (2026-11-15). Commits."""
    cutoff = now - timedelta(days=settings.stale_days)
    off = list(session.scalars(select(Company.id).where(Company.enabled.is_(False))))
    ids: list[int] = []
    # Index-only through ix_jobs_company_sync (company_id, ..., last_seen_at, ..., closed_at). Left alone, SQLite
    # took ix_jobs_by_sponsor (closed_at=?) and read every open job's row once per 500 sources: on the server
    # (4,244 switched-off sources, 2.1M open jobs) it ran for hours and read the disk flat out, and the slow lane's
    # saves queued behind it, so no Workday board finished a check for over an hour (2026-11-16).
    cutoff_text = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    for i in range(0, len(off), 500):
        chunk = off[i:i + 500]
        ids += session.scalars(text(
            f"SELECT id FROM jobs INDEXED BY ix_jobs_company_sync WHERE company_id IN ({','.join(map(str, chunk))}) "
            "AND closed_at IS NULL AND last_seen_at < :cutoff"), {"cutoff": cutoff_text}) if is_sqlite else \
            session.scalars(select(Job.id).where(Job.company_id.in_(chunk), Job.closed_at.is_(None),
                                                 Job.last_seen_at < cutoff))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        session.execute(update(Job).where(Job.id.in_(chunk)).values(closed_at=now)
                        .execution_options(synchronize_session=False))
        session.add_all(JobEvent(job_id=j, kind="closed", at=now,
                                 detail=f"its source is switched off and it wasn't seen for {settings.stale_days} days")
                        for j in chunk)
    session.commit()
    return len(ids)


# A failed name lookup ("getaddrinfo failed") is either a dead host or this machine being offline (Wi-Fi not
# back after sleep). On 2026-11-10 one poll right after waking failed 15,973 boards that way, and the idle
# rule then left them unchecked for 3 hours. So a lookup failure is first checked against a few hosts that
# are always up: if those fail too, the machine is offline and the board is simply tried again next poll.
_LOOKUP_FAILED = re.compile(r"getaddrinfo failed|Name or service not known|nodename nor servname|"
                            r"Temporary failure in name resolution|No address associated with hostname", re.I)
ONLINE_PROBE_HOSTS = ("www.google.com", "boards-api.greenhouse.io", "www.cloudflare.com")
_online_cache: tuple[float, bool] | None = None


def _resolves(host: str) -> bool:
    try:
        socket.getaddrinfo(host, 443)
        return True
    except OSError:
        return False


async def is_offline(error: str) -> bool:
    """True if `error` is a failed name lookup and this machine can't resolve well-known hosts either.
    Answers are cached for 30 s, so a poll with thousands of such errors checks only a few times."""
    global _online_cache
    if not _LOOKUP_FAILED.search(error or ""):
        return False
    now = time.monotonic()
    if _online_cache is None or now - _online_cache[0] > 30:
        results = await asyncio.gather(*(asyncio.to_thread(_resolves, h) for h in ONLINE_PROBE_HOSTS))
        _online_cache = (now, any(results))
    return not _online_cache[1]


def is_alert_worthy(job: Job, prefs: UserPrefs) -> bool:
    return (
        job.role_match
        and job.us_eligible
        and not job.is_repost
        and not job.baseline
        and job.closed_at is None
        and not (prefs.hide_no_sponsor and job.no_sponsor)
        and not (prefs.exclude_senior and job.exp_level == "senior")
    )


def _is_aggregator(company: Company) -> bool:
    return bool(getattr(ADAPTERS.get(company.ats), "aggregator", False))


# Employers left out of multi-employer sources (JazzHR, Workable...), by the start of their company_key. A
# single-employer board is switched off instead. Syms Strategic Group (JazzHR, 2026-12-03, the user's call): 246
# open jobs that were 5 IT titles copied across many cities, 8% of the newest US jobs (location blasting). Their
# saved jobs were closed by hand; jobs no longer listed close after stale_days anyway.
BLOCKED_EMPLOYERS = ("symsstrategicgroup",)


def is_blocked_employer(name: str | None) -> bool:
    key = company_key(name or "")
    return bool(key) and key.startswith(BLOCKED_EMPLOYERS)


# Apply-by dates (Job.valid_through, from the posting's schema.org validThrough or its ATS's close date). A calendar
# day is stored as noon UTC (sources.base.parse_deadline), so with DEADLINE_GRACE a job closes once that day is over
# in Hawaii-to-Pacific time (08:00 UTC the next day); a deadline with a time of day gets the same 20 hours. Dates
# no source means seriously are dropped: placeholders far ahead (2099, "+10 years", and iCIMS's posting date + 1 year,
# on 28 of 63 sampled iCIMS pages on 2026-12-12) and dates months before we saw the job, or before it was posted.
DEADLINE_GRACE = timedelta(hours=20)
DEADLINE_MAX_AHEAD = timedelta(days=300)
DEADLINE_MAX_BEHIND = timedelta(days=90)  # a company site listed a job "valid through" 2025-12-31 on 2026-12-12
DEADLINE_MAX_AFTER_POSTING = timedelta(days=330)


def sane_deadline(value: datetime | None, now: datetime, posted_at: datetime | None = None) -> datetime | None:
    if value is None or value > now + DEADLINE_MAX_AHEAD or value < now - DEADLINE_MAX_BEHIND:
        return None
    if posted_at is not None and not (posted_at - timedelta(days=1) <= value < posted_at + DEADLINE_MAX_AFTER_POSTING):
        return None
    return value


def deadline_passed(value: datetime | None, now: datetime) -> bool:
    return value is not None and value + DEADLINE_GRACE < now


def board_vouches(ats: str) -> bool:
    """True if this platform's listing is complete, so a job it still lists is open whatever its apply-by date says.

    Measured 2026-12-12 (see close_past_deadline): boards keep listing jobs whose validThrough has passed, and those
    jobs still take applications, so a working complete board's word wins; the job then shows its passed date."""
    adapter = ADAPTERS.get(ats)
    return bool(adapter and adapter.complete_feed and not adapter.capped_ages_out)


def close_past_deadline(session: Session, now: datetime, *, limit: int = 5000) -> dict:
    """Close open jobs whose apply-by date has passed (with DEADLINE_GRACE), except jobs a complete board that
    fetched fine in the last day still lists (board_vouches): those close when the board drops them. So this
    closes aggregator jobs (Google Jobs, remote boards, Hacker News...) and jobs of boards we can't read any more
    (Workday's refusals), which otherwise lingered for stale_days or until a liveness check. Commits.

    Index-only through the partial index ix_jobs_open_deadline (valid_through, company_id, closed_at: open jobs
    with a date; without closed_at as a column SQLite read each row to test it),
    so the jobs kept for their boards cost nothing to read again each hour. At most `limit` close per run."""
    cutoff = now - DEADLINE_GRACE
    if is_sqlite:  # left alone, SQLite walks a feed index over every open job (closed_at IS NULL)
        rows = session.execute(text(
            "SELECT id, company_id, valid_through FROM jobs INDEXED BY ix_jobs_open_deadline WHERE closed_at IS NULL "
            "AND valid_through IS NOT NULL AND valid_through < :cutoff ORDER BY valid_through")
            .columns(Job.id, Job.company_id, Job.valid_through), {"cutoff": cutoff.strftime("%Y-%m-%d %H:%M:%S")}).all()
    else:
        rows = session.execute(
            select(Job.id, Job.company_id, Job.valid_through)
            .where(Job.closed_at.is_(None), Job.valid_through.is_not(None), Job.valid_through < cutoff)
            .order_by(Job.valid_through)).all()
    if not rows:
        return {"closed": 0, "still_listed": 0}
    companies = {c.id: c for c in session.scalars(select(Company).where(Company.id.in_({r.company_id for r in rows})))}
    fresh = now - timedelta(hours=24)
    to_close: list[tuple[int, datetime]] = []
    kept = 0
    for r in rows:
        c = companies.get(r.company_id)
        if c is not None and c.enabled and board_vouches(c.ats) and c.last_ok_at and c.last_ok_at >= fresh:
            kept += 1
        elif len(to_close) < limit:
            to_close.append((r.id, r.valid_through))
    for i in range(0, len(to_close), 500):
        chunk = to_close[i:i + 500]
        session.execute(update(Job).where(Job.id.in_([j for j, _ in chunk])).values(closed_at=now)
                        .execution_options(synchronize_session=False))
        session.add_all(JobEvent(job_id=j, kind="closed", at=now,
                                 detail=f"its apply-by date ({vt:%b %d, %Y}) has passed") for j, vt in chunk)
    session.commit()
    return {"closed": len(to_close), "still_listed": kept}


# A full scan of a complete board that misses a large share of its open jobs is usually cut short (a refused page,
# an unsorted list read halfway), not the employer closing them: Wipro, DSV, Allied Universal, Northrop Grumman,
# ManTech and Tesco closed and reopened thousands of jobs again and again (136,750 reopens in 11 days, 2026-12-13
# audit). Such a scan closes nothing until SHRINK_CONFIRM of them come in a row; then the board really shrank.
SHRINK_MIN_OPEN = 30
SHRINK_SHARE = 0.3
SHRINK_CONFIRM = 3
_shrinks: dict[int, int] = {}  # company id -> suspicious full scans in a row (per worker process)


def suspicious_shrink(company_id: int, existing: dict, seen_ids: set) -> bool:
    """True if this full scan misses too many open jobs to be trusted yet (and counts it)."""
    open_ids = [ext for ext, row in existing.items() if row.closed_at is None]
    missing = sum(1 for ext in open_ids if ext not in seen_ids)
    if len(open_ids) < SHRINK_MIN_OPEN or missing <= SHRINK_SHARE * len(open_ids):
        _shrinks.pop(company_id, None)
        return False
    _shrinks[company_id] = _shrinks.get(company_id, 0) + 1
    if _shrinks[company_id] >= SHRINK_CONFIRM:
        return False  # the same shortfall again and again: believe it
    log.info("Full scan of source %s misses %d of %d open jobs: closing nothing this time", company_id, missing,
             len(open_ids))
    return True


# A board that keeps reopening jobs (closed by one scan, listed again by a later one) has scans that miss jobs now
# and then: pages in no fixed order, a hub listing links two ways, a sitemap split in parts, a site's own churn.
# Each such site was fixed by hand (Wipro, DSV, Allied Universal, Navistar, Bright Horizons...) while ~4,000 jobs a
# day still blinked out of the feed and back (2026-12-16). So once a board reopened FLAP_REOPENS jobs in FLAP_DAYS,
# a job must be missing from its full scans for FLAP_HOURS of scans in a row before it closes, whatever the cause.
FLAP_DAYS = 7
FLAP_REOPENS = 10
FLAP_HOURS = 24
FLAP_MAX_MISSES = 200
_flaps: dict[int, int] = {}  # company id -> jobs reopened in FLAP_DAYS (per worker process, refreshed hourly)


def event_id_at(session: Session, when: datetime) -> int:
    """The first job_events id at or after `when` (ids grow with time): a binary search by id, ~20 lookups."""
    lo = 1
    hi = session.execute(text("SELECT coalesce(max(id), 0) + 1 FROM job_events")).scalar()
    target = when.replace(tzinfo=None).isoformat(sep=" ")
    while lo < hi:
        mid = (lo + hi) // 2
        at = session.execute(text("SELECT at FROM job_events WHERE id >= :i ORDER BY id LIMIT 1"), {"i": mid}).scalar()
        if at is None or str(at) >= target:
            hi = mid
        else:
            lo = mid + 1
    return lo


def load_flaps(session: Session, now: datetime) -> dict[int, int]:
    """Jobs reopened per board in the last FLAP_DAYS (the reopens index-only, then each one's board)."""
    start = event_id_at(session, now - timedelta(days=FLAP_DAYS))
    hint = "INDEXED BY ix_job_events_kind_job " if session.get_bind().dialect.name == "sqlite" else ""
    rows = session.execute(text(
        f"SELECT j.company_id, count(*) FROM job_events e {hint}JOIN jobs j ON j.id = e.job_id "
        "WHERE e.kind = 'reopened' AND e.id >= :start GROUP BY j.company_id"), {"start": start}).all()
    return {cid: n for cid, n in rows}


def misses_to_close(company: Company) -> int:
    """Full scans in a row a job must be missing from before it closes: normally `missed_polls_to_close`; on a
    board that keeps reopening jobs, enough scans to span FLAP_HOURS at its pace."""
    base = settings.missed_polls_to_close
    if _flaps.get(company.id, 0) < FLAP_REOPENS:
        return base
    adapter = ADAPTERS.get(company.ats)
    interval = (adapter.interval_for(company.slug) if adapter else 0) or settings.poll_minutes
    return min(FLAP_MAX_MISSES, max(base, math.ceil(FLAP_HOURS * 60 / interval)))


# A save with commit_every set commits at least this often, so the API never waits long for the write lock.
COMMIT_SECONDS = 2.0


def _id_siblings(session: Session, company: Company):
    """A function giving the ids of the other enabled boards whose job ids this board shares (Adapter.id_scope),
    read on first use; an empty list for most platforms."""
    adapter = ADAPTERS.get(company.ats)
    scope = adapter.id_scope(company.slug or "") if adapter else None
    cache: list[list[int]] = []

    def ids() -> list[int]:
        if scope is None:
            return []
        if not cache:
            cache.append([i for i, slug in session.execute(select(Company.id, Company.slug).where(
                Company.ats == company.ats, Company.id != company.id, Company.slug.startswith(scope)))])
        return cache[0]
    return ids


def process_company(
    session: Session, company: Company, fetched: list[NormalizedJob], prefs: UserPrefs, now: datetime,
    *, complete: bool = True, commit_every: int | None = None,
) -> list[Job]:
    """Reconcile one source's current listing with the database. Returns the newly added jobs.

    complete: the listing contains every open job, so jobs missing from it can be closed.
    """
    first_poll = company.poll_count == 0
    if BLOCKED_EMPLOYERS and _is_aggregator(company):
        fetched = [nj for nj in fetched if not is_blocked_employer(nj.company_name)]
    # After a gap in checking (server off, source polled rarely), new jobs went live some time since the
    # previous successful check, not just now (see normalize.listed_window).
    gap_start = company.last_ok_at or (company.last_polled_at if (company.last_status or "").startswith("ok") else None)
    if gap_start is not None and now - gap_start <= timedelta(minutes=settings.listed_exact_gap_minutes):
        gap_start = None
    # The few columns the reconcile needs, read from the covering index ix_jobs_company_sync: loading every job
    # as a full row (even with the description deferred) read past each description's overflow pages and was
    # 95% of a save. Changes are written as UPDATEs by id; a full Job is loaded only to fill in a description.
    existing = {r.external_id: r for r in session.execute(
        select(Job.external_id, Job.id, Job.last_seen_at, Job.missed_polls, Job.closed_at, Job.described)
        .where(Job.company_id == company.id))}
    refresh_seen: list[int] = []  # last_seen_at older than LAST_SEEN_RESOLUTION
    reset_missed: list[int] = []
    reopened: list[int] = []
    seen_ids = set()
    new_jobs: list[Job] = []
    same_poll_ids: set[int] = set()
    titles: dict = {}  # dedupe.find_original's per-employer title index, built once per save
    aggregator = _is_aggregator(company)
    flip_later: list[tuple[int, Job, str]] = []  # (aggregator copy's id, the board's new job, board name)
    pending: deque[Job] = deque()  # new jobs whose ids haven't been moved into same_poll_ids yet
    deadlines: dict[datetime, list[int]] = {}  # apply-by date -> known jobs to give it (written with other changes)
    vouches = board_vouches(company.ats)
    lists_gone = bool(getattr(ADAPTERS.get(company.ats), "lists_gone_jobs", False))
    siblings = _id_siblings(session, company)  # boards sharing this one's job ids (Adapter.id_scope)

    last_commit = time.monotonic()
    for nj in fetched:
        if commit_every and time.monotonic() - last_commit > COMMIT_SECONDS:
            # Commit by time too: a save that mostly fills in descriptions of known jobs (JazzHR's enrichment,
            # thousands a poll) never reaches commit_every new jobs, and once its first change was flushed it
            # held the write lock for its whole run (2026-12-18: a bulk-lane save made a 2FA setup wait 23 s
            # and its confirm 42 s, and a login failed after 120 s right after a restart).
            session.commit()
            last_commit = time.monotonic()
        if nj.external_id in seen_ids:
            continue
        seen_ids.add(nj.external_id)
        row = existing.get(nj.external_id)
        valid_through = sane_deadline(nj.valid_through, now, nj.posted_at)
        if row is not None:
            if row.closed_at is not None and (lists_gone or (not vouches and deadline_passed(valid_through, now))):
                continue  # closed, and still listed only by a source whose listing doesn't vouch for it
            # Only write when something changed. Rewriting last_seen_at on every job every poll rewrote
            # ~900k rows (with their descriptions) per pass and held the write lock for tens of seconds.
            # last_seen_at only has to be accurate to the day (aggregators close after stale_days).
            if row.last_seen_at is None or now - row.last_seen_at > LAST_SEEN_RESOLUTION:
                refresh_seen.append(row.id)
                if valid_through is not None:  # rewritten with last_seen_at, so a moved date costs no extra write
                    deadlines.setdefault(valid_through, []).append(row.id)
            if row.missed_polls:
                reset_missed.append(row.id)
            if row.described is False and nj.description:  # NULL: dropped on purpose (drop_description_if_not_it)
                # Enrichment: saved without its details (e.g. a Workday first scan), fetched now.
                job = session.get(Job, row.id)
                job.description = nj.description
                job.posted_at = job.posted_at or nj.posted_at
                job.valid_through = valid_through or job.valid_through
                job.location = nj.location[:400] or job.location
                job.remote = job.remote or nj.remote
                with session.no_autoflush:
                    apply_flags(session, job, prefs)
                drop_description_if_not_it(job)
            if row.closed_at is not None:
                reopened.append(row.id)
                session.add(JobEvent(job_id=row.id, kind="reopened", at=now))
                if valid_through is not None and row.id not in deadlines.get(valid_through, ()):
                    deadlines.setdefault(valid_through, []).append(row.id)  # a moved date reopens it
            continue

        job = Job(
            company=company,
            external_id=nj.external_id,
            title=clean_title(nj.title)[:400],
            company_name=(nj.company_name or company.name)[:200],
            location=nj.location[:400],
            remote=nj.remote,
            url=nj.url,
            description=nj.description,
            department=(nj.department or "")[:200],  # an adapter may leave it None
            pay_min=nj.pay_min, pay_max=nj.pay_max, pay_period=nj.pay_period, pay_currency=nj.pay_currency,
            pay_source="ats" if nj.pay_min is not None else None,
            posted_at=nj.posted_at,
            valid_through=valid_through,
            # On a source's first scan we can't tell when jobs appeared, so fall back to the posted date; an undated
            # one was already open before we looked, so it is dated UNDATED_BASELINE_AGE back and doesn't top
            # "newest found" (2026-12-13: 546 of the newest 2,000 feed jobs were first-scan jobs of new Comeet and
            # Taleo boards: VAST Data 108, UT Southwestern 129).
            # A date in the future isn't a posting date (Stony Brook's Taleo board, 2026-12-14: 20 first-scan jobs
            # "posted" Dec 24 topped "newest found"): such a job counts as undated.
            first_seen_at=((nj.posted_at if nj.posted_at and nj.posted_at <= now + timedelta(hours=1) else
                            now - UNDATED_BASELINE_AGE) if first_poll else caught_up_found_at(nj.posted_at, now, gap_start)),
            last_seen_at=now,
            listed_earliest=None if first_poll else gap_start,
            baseline=first_poll,
            alerted=first_poll,
            is_repost=False,  # set here: column defaults only apply at the (batched) flush
            missed_polls=0,
        )
        # Jobs added earlier in this poll that are in the database by now (a batch commit, or an autoflush)
        # must not count as originals. Unflushed ones aren't visible to find_original's queries anyway.
        while pending and pending[0].id is not None:
            same_poll_ids.add(pending.popleft().id)
        with session.no_autoflush:  # the half-built job is already attached via job.company
            apply_flags(session, job, prefs)
            if job.listed_until is not None and job.first_seen_at < now:  # caught up after an outage: live by now
                job.listed_until = now
            original = find_original(
                session, job.company_key, nj.title, nj.location, nj.description, now,
                settings.repost_window_days, same_poll_ids, company.id, titles,
                url=nj.url, aggregator=aggregator,
            )
            if original is None and siblings():
                original = session.scalars(select(Job).where(
                    Job.company_id.in_(siblings()), Job.external_id == nj.external_id,
                    Job.closed_at.is_(None)).limit(1)).first()
        drop_description_if_not_it(job)  # after the repost check, which compares descriptions
        kind, detail = "seen", ""
        if (original is not None and original.closed_at is None and original.company_id != company.id
                and not aggregator and _is_aggregator(original.company)):
            # The employer's own board has the job an aggregator listed first (SimplifyJobs, Google Jobs): keep
            # this copy, with its full description and direct link, and mark the aggregator's as the duplicate.
            flip_later.append((original.id, job, company.name))
        elif original is not None:
            job.is_repost = True
            job.repost_of_id = original.id
            if original.closed_at is None and original.company_id != company.id:
                kind, detail = "duplicate", f"also listed via {original.company.name} (job {original.id})"
            else:
                kind, detail = "repost", f"repost of job {original.id}"
        elif not first_poll and nj.posted_at and nj.posted_at < now - timedelta(days=settings.resurfaced_days):
            # Newly listed, but the source says it was posted long ago: an old job re-listed or refreshed.
            job.is_repost = True
            kind, detail = "resurfaced", f"originally posted {nj.posted_at:%b %d, %Y}"
        # No flush per job: flushing each insert made a big first scan's save take minutes.
        session.add(job)
        session.add(JobEvent(job=job, kind=kind, at=now, detail=detail))
        new_jobs.append(job)
        pending.append(job)
        if commit_every and len(new_jobs) % commit_every == 0:
            # A big board's first scan adds thousands of jobs: commit in batches so the
            # SQLite write lock is never held long enough to block the other lane or the API.
            session.commit()
            last_commit = time.monotonic()

    missed: dict[int, list[int]] = {}  # new missed_polls -> job ids still short of closing
    to_close: list[int] = []
    if complete and suspicious_shrink(company.id, existing, seen_ids):
        complete = False  # treated like a partial scan: nothing is counted missing this time
    need_misses = misses_to_close(company)
    for ext_id, row in existing.items():
        if ext_id in seen_ids or row.closed_at is not None:
            continue
        if complete:
            # Gone from a complete listing: close after enough misses in a row.
            misses = (row.missed_polls or 0) + 1
            if misses >= need_misses:
                to_close.append(row.id)
                session.add(JobEvent(job_id=row.id, kind="closed", at=now))
            missed.setdefault(misses, []).append(row.id)
        elif ((not ADAPTERS[company.ats].complete_feed or ADAPTERS[company.ats].ages_out(company.slug))
              and row.last_seen_at < now - timedelta(days=settings.stale_days)):
            # Aggregators (and capped newest-N feeds) only list recent jobs, so age jobs out instead.
            to_close.append(row.id)
            session.add(JobEvent(job_id=row.id, kind="closed", at=now, detail=f"not seen for {settings.stale_days} days"))

    touched: set[int] = set()

    def bulk(ids: list[int], **values) -> None:
        touched.update(ids)
        for i in range(0, len(ids), 500):  # SQLite's limit on bound parameters
            session.execute(update(Job).where(Job.id.in_(ids[i:i + 500])).values(**values)
                            .execution_options(synchronize_session=False))

    bulk(refresh_seen, last_seen_at=now)
    bulk(reset_missed, missed_polls=0)
    bulk(reopened, closed_at=None)
    for misses, ids in missed.items():
        bulk(ids, missed_polls=misses)
    bulk(to_close, closed_at=now)
    for valid_through, ids in deadlines.items():
        bulk(ids, valid_through=valid_through)
    # Jobs this session already holds (added in an earlier poll of the same session, as in tests, or loaded
    # for enrichment) would keep their old values: let them reload on next access.
    for job_id in touched:
        obj = session.identity_map.get(identity_key(Job, job_id))
        if obj is not None:
            session.expire(obj, ["last_seen_at", "missed_polls", "closed_at", "valid_through"])

    if flip_later:
        session.flush()  # the board's new jobs need their ids
        for copy_id, job, board_name in flip_later:
            session.execute(update(Job).where(Job.id == copy_id).values(is_repost=True, repost_of_id=job.id)
                            .execution_options(synchronize_session=False))
            obj = session.identity_map.get(identity_key(Job, copy_id))
            if obj is not None:
                session.expire(obj, ["is_repost", "repost_of_id"])
            session.add(JobEvent(job_id=copy_id, kind="duplicate", at=now,
                                 detail=f"also listed on {board_name}'s own board (job {job.id})"))

    people = next((nj.people for nj in fetched if nj.people), None)
    if people and company.people != people:
        company.people = people
    company.poll_count += 1
    note_recovery(company, now)
    company.last_polled_at = now
    company.last_ok_at = now
    company.last_status = f"ok ({len(seen_ids)} {'open' if complete else 'fetched'})"
    return new_jobs


RETRY_FAILS = 2  # failures in a row a previously working board is retried at its normal pace
RATE_LIMITED_RETRY_MINUTES = 30  # after that, a rate-limited (429) board is retried this often, not every 3 hours
REFUSED_MAX_MINUTES = 1440  # ...doubling each refusal, up to once a day (2026-12-14: Workday's block)


# Activity-paced polling (2026-11-12). Checking all ~13,600 fast-lane boards every 5 minutes needed more CPU than
# the 2-vCPU cloud server has in the US daytime (a poll saved ~8,350 of ~12,400 due boards, so Greenhouse boards
# waited ~76 minutes), while only ~2,000 of them had posted in the last day. A board's pace now follows how
# recently it posted: within a day, its normal interval; within a week, twice that; otherwise (or empty) four
# times (fast lane: 5 / 10 / 20 minutes). A board that posts something new is back at full pace at once.
ACTIVITY_REFRESH_SECONDS = 3600
QUIET_FACTORS = ((1, 1), (7, 2))  # (posted within N days, interval factor); older or empty boards: QUIET_FACTOR
QUIET_FACTOR = 4
# Per worker process: each board's newest job id, and the job-id boundaries of 1 and 7 days ago.
_activity: dict = {"at": None, "max_id": {}, "cuts": {}}
_activity_lock = threading.Lock()


def _load_activity() -> None:
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        cuts = {days: session.scalar(select(func.max(JobEvent.job_id)).where(
            JobEvent.kind == "seen", JobEvent.at < now - timedelta(days=days))) or 0 for days, _ in QUIET_FACTORS}
        hint = "INDEXED BY ix_jobs_company_described " if session.get_bind().dialect.name == "sqlite" else ""
        max_id = dict(session.execute(text(f"SELECT company_id, max(id) FROM jobs {hint}GROUP BY company_id")).all())
        flaps = load_flaps(session, now)
    _activity.update(max_id=max_id, cuts=cuts)
    _flaps.clear()
    _flaps.update(flaps)


def refresh_activity(*, wait: bool = False) -> None:
    """Refresh _activity at most every ACTIVITY_REFRESH_SECONDS, in a background thread (the boundary lookup takes
    ~20 s on the cloud server) unless wait. Until the first load finishes every board keeps its normal pace."""
    with _activity_lock:
        at = _activity["at"]
        if at is not None and time.monotonic() - at < ACTIVITY_REFRESH_SECONDS:
            return
        _activity["at"] = time.monotonic()

    def load() -> None:
        try:
            _load_activity()
        except Exception:
            log.warning("Board activity not refreshed", exc_info=True)
            _activity["at"] = None  # try again next poll

    if wait:
        load()
    else:
        threading.Thread(target=load, daemon=True).start()


def note_new_jobs(company_id: int) -> None:
    """A board just posted something new: full pace until the next refresh shows it anyway."""
    _activity["max_id"][company_id] = sys.maxsize


def activity_factor(company: Company) -> int:
    """How many times its normal interval a board waits, from how recently it posted (QUIET_FACTORS); 1 unless
    activity_pacing is on or the board's platform is paced_by_activity."""
    adapter = ADAPTERS.get(company.ats)
    paced = settings.activity_pacing or (adapter is not None and adapter.paced_by_activity)
    if not paced:
        return 1
    cls = activity_class(company)
    if cls == QUIET_FACTOR and adapter is not None and adapter.quiet_factor:
        return adapter.quiet_factor
    return cls


def activity_class(company: Company) -> int:
    """1 if the board posted within a day, 2 within a week, else QUIET_FACTOR. While the database holds less than
    that much history (a boundary of 0) or before the first load, 1."""
    cuts = _activity["cuts"]
    if not cuts:
        return 1
    newest = _activity["max_id"].get(company.id, 0)
    for days, factor in QUIET_FACTORS:
        if newest > cuts[days] or cuts[days] == 0:
            return factor
    return QUIET_FACTOR


def fetch_order(companies: list[Company], now: datetime, *, by_activity: bool) -> list[Company]:
    """The order fetch slots are handed out in. Longest-waiting first, so if the poll's deadline cuts it short the
    sources left over are the ones checked most recently. With by_activity, the wait is divided by the board's
    activity_class: a board that posted today and waited 6 minutes goes before a board silent for a week that waited
    20. Never-polled boards go first either way."""
    def key(c: Company) -> float:
        if c.last_polled_at is None:
            return float("inf")
        waited = (now - c.last_polled_at).total_seconds()
        return waited / activity_class(c) if by_activity else waited

    return sorted(companies, key=key, reverse=True)


# A platform coming back after an outage (iCIMS and Jibe failed for everyone from 2026-12-17): failing boards are
# retried every idle_poll_minutes (3 h), so its boards would have trickled back over 3 hours. When a board that had
# failed for over OUTAGE_HOURS answers again, every failing board of its platform (not rate-limited ones: Workday's
# 429s stay paced) is due at once, in this worker.
OUTAGE_HOURS = 1
_platform_back: dict[str, datetime] = {}


def note_recovery(company: Company, now: datetime) -> None:
    status = company.last_status or ""
    if (status.startswith("error") and "HTTP 429" not in status and company.last_ok_at is not None
            and now - company.last_ok_at > timedelta(hours=OUTAGE_HOURS)):
        if company.ats not in _platform_back:
            log.warning("%s answers again after %s: its failing boards are due now", company.ats,
                        now - company.last_ok_at)
        _platform_back[company.ats] = now


def _due(company: Company, now: datetime) -> bool:
    adapter = ADAPTERS.get(company.ats)
    if adapter is None or not adapter.is_configured():
        return False
    if company.last_polled_at is None:
        return True
    interval = adapter.interval_for(company.slug or "")
    factor = activity_factor(company)
    if factor > 1:  # boards with no interval of their own (Greenhouse, Lever...) go at the lane's poll pace
        interval = max(interval, settings.poll_minutes) * factor
    # Boards with no open jobs, or whose last fetch failed, are checked less often: with thousands of
    # discovered boards, most are small companies that post rarely. But a board that has worked before gets
    # RETRY_FAILS tries at its normal pace first: one timeout or 502 used to park Accenture, Micron and
    # Prime Healthcare (2-3k jobs each) for 3 hours, and all of them answered fine minutes later.
    # Empty boards are checked at the normal pace too (except in the rate-limited bulk lane): a small company's
    # first new job is exactly the kind found hours late on LinkedIn, and since polls save every due board
    # (lanes in their own processes, 2026-11-10) the 1,678 empty fast-lane boards cost about a minute a poll.
    status = company.last_status or ""
    failing = status.startswith("error")
    retry_soon = failing and company.last_ok_at is not None and (company.fail_streak or 0) <= RETRY_FAILS
    empty_and_slowed = status.startswith("ok (0 ") and adapter.lane == "bulk"
    # A rate limit (429) passes in minutes: such a board waits RATE_LIMITED_RETRY_MINUTES, not 3 hours. On Monday
    # 2026-11-16, Workday's 429s on the week's first wave of postings parked 2,461 of 4,937 Workday boards, and the
    # median Workday board went 8 hours without a good check.
    # A board refused again and again backs off (30, 60, 120, then 180 minutes): during Workday's block (from
    # 2026-11-16) ~2,800 refused Workday boards were all due every 30 minutes, the slow lane cut ~4,900 boards
    # short per pass, and the health monitor warned that it couldn't keep up.
    # The back-off now goes on to once a day (REFUSED_MAX_MINUTES; 2026-12-14): with 3,349 Workday boards refused
    # for weeks and all due every 3 hours, the workday lane tried ~54 boards a 45-minute pass, mostly refused
    # ones, while the ~370 boards that still answer waited their turn behind them.
    rate_limited = failing and company.last_ok_at is not None and "HTTP 429" in status
    if rate_limited and not retry_soon:
        extra = max((company.fail_streak or 0) - RETRY_FAILS - 1, 0)
        interval = max(interval, min(RATE_LIMITED_RETRY_MINUTES * 2 ** min(extra, 6), REFUSED_MAX_MINUTES))
    elif empty_and_slowed:
        interval = max(interval, adapter.empty_interval_minutes or settings.idle_poll_minutes)
    elif failing and not retry_soon:
        back = _platform_back.get(company.ats)
        if not (back and company.last_polled_at < back):
            interval = max(interval, settings.idle_poll_minutes)
    if interval <= 0:
        return True
    # A little slack so a 15-minute source doesn't slip to every 20 minutes with 5-minute polls.
    return now - company.last_polled_at >= timedelta(minutes=interval - 1)


def _source_info(company: Company) -> tuple[str, str, int, str]:
    """What a fetch needs to know about its source, read when the poll starts: (ats, slug, poll_count, name)."""
    return company.ats, company.slug, company.poll_count or 0, company.name


async def _fetch(client: httpx.AsyncClient, sem: asyncio.Semaphore, company: Company, known_ids: set[str],
                 info: tuple[str, str, int, str] | None = None):
    """Fetch one source. It never touches the database session: `info` is read before the poll's saves begin.

    Saves run in a worker thread and commit, which expires every company in the session. Reading company.slug
    here after waiting for a fetch slot then loaded it on the event loop while that thread was flushing the
    same session: on the cloud server's slower disk (2026-11-11) that corrupted it ("Session.add() is not
    supported within the execution stage of the flush", then an INSERT of a job with a stale id: UNIQUE
    constraint failed: jobs.id), and every later query in the slow and bulk lanes' runs failed.
    """
    ats, slug, poll_count, name = info or _source_info(company)
    adapter = ADAPTERS[ats]
    full = poll_count % adapter.full_scan_every == 0
    async with sem:
        try:
            jobs = await adapter.fetch(client, slug, full=full, known_ids=known_ids, first_scan=poll_count == 0)
            complete = adapter.complete_feed and full and adapter.last_fetch_complete(slug)
            return company, jobs, complete, None
        except httpx.HTTPStatusError as e:
            return company, None, False, f"HTTP {e.response.status_code}"
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            return company, None, False, f"{type(e).__name__}: {e}"[:300]
        except Exception as e:  # an adapter bug must only fail its own source, never the whole poll
            log.exception("Unexpected error fetching %s (%s/%s)", name, ats, slug)
            return company, None, False, f"{type(e).__name__}: {e}"[:300]


def switched_off_meanwhile(session: Session, company: Company) -> bool:
    """The board was switched off after this poll read its sources (by hand, by the copy-board or board review
    steps): saving it now would reopen every job it lists, which had to be closed again by hand each time (AO
    Garcia 3,156, Sanmar, Allied Universal's copy portal 1,990 on 2026-12-14). A column read, so the database's
    value, not the copy the session loaded at the start of the poll."""
    return session.execute(select(Company.enabled).where(Company.id == company.id)).scalar() is False


def _save(session: Session, company: Company, fetched: list[NormalizedJob], prefs: UserPrefs, now: datetime, complete: bool) -> list[Job] | None:
    if switched_off_meanwhile(session, company):
        session.expire(company)  # keep the database's enabled = False and status
        session.commit()
        log.info("%s (%s/%s) was switched off during the poll: not saved", company.name, company.ats, company.slug)
        return None
    new_jobs = process_company(session, company, fetched, prefs, now, complete=complete, commit_every=200)
    if new_jobs:
        try:
            from app.employer_signals import record_new_jobs

            with session.begin_nested():  # a savepoint: a failed count rolls back alone
                record_new_jobs(session, new_jobs, now.date())  # hiring momentum: new IT jobs per employer and day
        except Exception:  # a count must never lose the save
            log.warning("Counting new jobs for hiring momentum failed", exc_info=True)
    session.commit()  # per source, so the write lock is held only briefly
    return new_jobs


SAVE_TRIES = 3  # a save that failed only because the database stayed locked is tried again


def _recover_failed_save(session: Session, company: Company) -> Company | None:
    """After a save failed: roll back, and return the source (None if it no longer exists)."""
    company_id = inspect(company).identity[0]
    session.rollback()
    return session.get(Company, company_id)


def _record_save_error(session: Session, company: Company | None, error: Exception) -> None:
    if company is None:
        return
    company.last_status = f"error: save failed ({type(error).__name__})"
    try:
        session.commit()
    except SQLAlchemyError:  # still locked: the status waits for the next save
        session.rollback()


async def poll_once(lane: str | None = None) -> dict:
    """Poll every enabled source that's due (only sources in `lane`, if given). Returns a summary."""
    now = datetime.now(timezone.utc)
    # Seconds spent in each phase, reported in the summary (GET /api/status shows the last poll's).
    clock, timings = time.monotonic(), {}

    def lap(phase: str) -> None:
        nonlocal clock
        timings[phase] = round(time.monotonic() - clock, 1)
        clock = time.monotonic()

    with SessionLocal() as session:
        if lane in (None, "fast"):  # one lane adds new companies, so two lanes starting together can't both insert them
            sync_companies(session, settings.companies_file)
        prefs = get_prefs(session)
        by_activity = lane in settings.activity_order_lanes
        if settings.activity_pacing or by_activity or any(a.paced_by_activity for a in ADAPTERS.values()):
            refresh_activity()  # background, hourly: how recently each board posted (activity_class)
        companies = [
            c for c in session.scalars(select(Company).where(Company.enabled.is_(True)))
            if _due(c, now) and (lane is None or ADAPTERS[c.ats].lane == lane)
        ]
        companies = fetch_order(companies, now, by_activity=by_activity)
        known: dict[int, set[str]] = {}
        for company_id, ext_id in session.execute(
            select(Job.company_id, Job.external_id).where(Job.company_id.in_([c.id for c in companies]))
        ):
            known.setdefault(company_id, set()).add(ext_id)
        # Jobs saved without a description are left out of known_ids (a batch per source per poll), so
        # adapters fetch their details again and process_company fills them in: without a description
        # there's no sponsorship or experience check.
        undescribed: dict[int, int] = {}
        # Newest first, and jobs found after tracking began before the ones already listed then: in database
        # order, a board's new jobs waited behind tens of thousands of old ones (JazzHR: 93k).
        for company_id, ext_id in session.execute(
            select(Job.company_id, Job.external_id).where(
                Job.company_id.in_([c.id for c in companies]), Job.closed_at.is_(None),
                Job.described.is_(False),
            ).order_by(Job.company_id, Job.baseline, Job.id.desc())
        ):
            if undescribed.get(company_id, 0) < settings.enrich_per_poll:
                known.get(company_id, set()).discard(ext_id)
                undescribed[company_id] = undescribed.get(company_id, 0) + 1

        # One pool of fetch slots per ATS, so a few slow Workday boards can't hold every slot.
        lap("prepare")
        sems_size = {ats: ADAPTERS[ats].max_concurrency or settings.poll_concurrency for ats in {c.ats for c in companies}}
        sems = {ats: asyncio.Semaphore(n) for ats, n in sems_size.items()}
        # One client per ATS, its pool sized to that ATS's fetch slots (http_util.platform_client). With one shared
        # 300-connection pool, httpcore checked every pooled connection on each request; platforms that give each
        # employer its own host (BambooHR, Breezy, Recruitee) filled it with one-off connections, and on 2026-11-13
        # the fast lane's event loop spent ~65% of its CPU there and saved ~450 of ~15,900 boards a poll.
        async with contextlib.AsyncExitStack() as stack:
            clients = {ats: await stack.enter_async_context(http_util.platform_client(
                sems_size[ats], timeout=30, headers={"User-Agent": USER_AGENT}, follow_redirects=True))
                for ats in sems}
            # Harvest, YC/list syncs, liveness checks and discovery: many hosts, a few requests each.
            client = await stack.enter_async_context(http_util.platform_client(
                settings.poll_concurrency, timeout=30, headers={"User-Agent": USER_AGENT}, follow_redirects=True))
            # Each fetch gets its source's details now, before any save can expire them (see _fetch).
            fetches = [asyncio.ensure_future(_fetch(clients[c.ats], sems[c.ats], c, known.get(c.id, set()),
                                                    _source_info(c)))
                       for c in companies]
            # A poll ends by its deadline so the next one starts on time: one slow batch of boards
            # mustn't keep every other board from being checked again for an hour. Sources not
            # reached keep their last_polled_at, so they're first in line next time.
            deadline = settings.poll_deadline_minutes.get(lane) if lane else None  # --once polls everything

            new_total, errors, skipped_off = 0, 0, 0
            to_alert: list[Job] = []
            employers: list[str] = []
            links: list[tuple[str, str]] = []  # (employer, job URL) from aggregators, to find their boards
            # Save each source as soon as it's fetched, so fast boards show up while slow ones are still going.
            cut_short, saving, offline, taken = 0, 0.0, 0, 0
            loop_started = time.monotonic()
            for next_done in asyncio.as_completed(fetches, timeout=deadline * 60 if deadline else None):
                try:
                    company, fetched, complete, error = await next_done
                except TimeoutError:
                    cut_short = sum(not f.done() for f in fetches)
                    for f in fetches:
                        f.cancel()
                    log.info("%s lane hit its %d-minute deadline; %d sources wait for the next poll", lane, deadline, cut_short)
                    break
                taken += 1
                if deadline and time.monotonic() - loop_started > deadline * 60:
                    # The deadline covers saving too: on 2026-11-10 a poll after a 3-hour backlog had every
                    # fetch done in minutes, then spent 72 minutes saving 12,603 boards, and no fast board was
                    # rechecked meanwhile. Unsaved sources keep their last check, so they're first next time.
                    cut_short = len(fetches) - taken + 1
                    for f in fetches:
                        f.cancel()
                    log.info("%s lane hit its %d-minute deadline while saving; %d sources wait for the next poll",
                             lane, deadline, cut_short)
                    break
                if error is not None and await is_offline(error):
                    # This machine is offline: the board isn't failing. Leave its last check as it was,
                    # so it's due again (and first in line) on the next poll.
                    offline += 1
                    continue
                if error is not None:
                    # Don't touch the source's jobs: a failed fetch says nothing about whether they closed.
                    errors += 1
                    company.last_polled_at = now
                    company.last_status = f"error: {error}"
                    company.fail_streak = (company.fail_streak or 0) + 1
                    if is_dead_board(company, error):
                        # A board that has never worked and keeps saying "not found" is a dead link from
                        # discovery or a list (2,078 of them were retried every 3 hours): switch it off.
                        company.enabled = False
                        company.last_status = f"error: {error} (switched off: this board never worked)"
                    elif is_gone_board(company, error, now):
                        # Awaited here like a save, so the session is never used by two threads at once.
                        closed = await asyncio.to_thread(close_gone_board, session, company, now)
                        company.last_status = (f"error: {error} (switched off: gone for "
                                               f"{MOVED_BOARD_DAYS}+ days; {closed} open jobs closed)")
                        log.warning("%s (%s/%s) is gone: switched off, %d open jobs closed",
                                    company.name, company.ats, company.slug, closed)
                    log.warning("%s (%s/%s): %s", company.name, company.ats, company.slug, error)
                    # Commit now (in the save thread, like a save): reading company.fail_streak can autoflush
                    # earlier failed boards' status changes, which takes the write lock, and nothing committed it
                    # until the next successful save. In the slow lane, with ~3,000 Workday boards refused, that
                    # held the lock for many minutes and every other writer got "database is locked" (2026-11-19).
                    try:
                        await asyncio.to_thread(session.commit)
                    except SQLAlchemyError:
                        await asyncio.to_thread(session.rollback)  # still locked: the status waits for the next save
                    continue
                # Read before saving: after a failed save, touching the board's attributes would flush it.
                label = f"{company.name} ({company.ats}/{company.slug})"
                new_jobs = None
                for attempt in range(SAVE_TRIES):
                    try:
                        # In a worker thread: saving a big board takes seconds, and on the event loop it froze
                        # every download in flight. One save at a time, so the session is never shared.
                        started_save = time.monotonic()
                        new_jobs = await asyncio.to_thread(_save, session, company, fetched, prefs, now, complete)
                        saving += time.monotonic() - started_save
                        if new_jobs is None:  # switched off meanwhile: nothing saved, nothing to record
                            skipped_off += 1
                        break
                    except Exception as e:  # noqa: BLE001
                        # One source failing (e.g. the database stayed locked, or an adapter's odd field: NEOGOV's
                        # None department, 2026-12-24, failed the whole bulk lane) mustn't break the rest of the poll.
                        company = await asyncio.to_thread(_recover_failed_save, session, company)
                        if company is not None and "database is locked" in str(e) and attempt + 1 < SAVE_TRIES:
                            log.warning("Saving %s: database locked, trying again", label)
                            await asyncio.sleep(5 * (attempt + 1))
                            continue
                        errors += 1
                        log.exception("Saving %s failed", label)
                        await asyncio.to_thread(_record_save_error, session, company, e)
                        break
                if new_jobs is None:
                    continue
                company.fail_streak = 0
                if new_jobs:
                    note_new_jobs(company.id)
                new_total += len(new_jobs)
                to_alert += [j for j in new_jobs if is_alert_worthy(j, prefs)]
                if ADAPTERS[company.ats].aggregator:
                    employers += [j.company_name for j in new_jobs if j.company_name]
                    links += [(j.company_name, j.url) for j in fetched if j.url]
            session.commit()

            lap("fetch_and_save")
            timings["of_which_saving"] = round(saving, 1)
            harvested = []
            verified_closed = 0
            if lane in (None, "fast"):  # only the fast lane adds sources and checks apply pages
                harvested = harvest(session, links, settings.harvest_per_poll)
                harvested += await maybe_sync_yc(session, client)
                harvested += await maybe_sync_lists(session, client)
                session.commit()
                lap("harvest")
                verified_closed = await verify_due(session, client, settings.verify_per_poll, now)
                lap("verify")
            session.commit()

            discovered = []
            if employers and settings.discovery_per_poll > 0:
                discovered = await discover(session, client, employers, settings.discovery_per_poll)
            lap("discover")

        emailed = False  # alerts are per user and opt-in now: pipeline/alerts.deliver_alerts, after each fast poll
        for j in to_alert:
            j.alerted = True
        session.commit()

    summary = {
        "lane": lane or "all",
        "sources": len(companies), "errors": errors, "new_jobs": new_total, "matches": len(to_alert),
        "emailed": emailed, "discovered": [c.name for c in discovered],
        "harvested": len(harvested), "closed_by_check": verified_closed, "cut_short": cut_short, "offline": offline, "switched_off_meanwhile": skipped_off, "timings": timings,
    }
    log.info("Poll finished: %s", summary)
    return summary


ONCE_MARKER = "backfill:once-v1"  # probe_cache key: the one-time column fills below are done


def backfill(batch: int = 500) -> int:
    """Compute fields added in later versions (locations, experience, employer) for older jobs."""
    done = 0
    with SessionLocal() as session:
        prefs = get_prefs(session)
        while True:
            jobs = list(session.scalars(select(Job).where(Job.exp_level.is_(None)).options(selectinload(Job.text_row)).limit(batch)))
            if not jobs:
                break
            for job in jobs:
                job.company_name = job.company_name or job.company.name
                with session.no_autoflush:
                    apply_flags(session, job, prefs)
            session.commit()
            done += len(jobs)
    # The passes below filled columns added in November for the rows of that time; every insert has set them
    # since. They ran on every start anyway: `described IS NULL` is a scan of the whole jobs table (26 GB on the
    # server) and the listed_at pass rewrote the same ~136k undated baseline jobs to NULL each time, so a warm
    # restart took 9.5 minutes (2026-12-06). Now they run once per database, marked in probe_cache.
    from app.models import ProbeCache

    with SessionLocal() as session:
        if session.get(ProbeCache, ONCE_MARKER) is not None:
            if done:
                log.info("Backfilled %d jobs", done)
            return done
    filled = 0
    with SessionLocal() as session:  # described (added later): one pass over the descriptions, once
        filled_described = session.execute(text(
            "UPDATE jobs SET described = EXISTS (SELECT 1 FROM job_texts t WHERE t.job_id = jobs.id AND t.description != '') "
            "WHERE described IS NULL")).rowcount
        session.commit()
        if filled_described:
            log.info("Marked %d jobs as having a description or not", filled_described)
    with SessionLocal() as session:  # last_ok_at (added later): the last poll, if it succeeded
        session.execute(text("UPDATE companies SET last_ok_at = last_polled_at WHERE last_ok_at IS NULL AND last_status LIKE 'ok%'"))
        session.commit()
    with SessionLocal() as session:  # listed_at (added later) for older jobs, same rule as normalize.listed_at
        filled = session.execute(text("""
            UPDATE jobs SET listed_at = CASE
                WHEN posted_at IS NULL AND baseline THEN NULL
                WHEN posted_at IS NULL OR posted_at > first_seen_at THEN first_seen_at
                WHEN baseline THEN posted_at
                WHEN time(posted_at) = '00:00:00' AND julianday(first_seen_at) - julianday(posted_at) < 2 THEN first_seen_at
                ELSE posted_at END
            WHERE listed_at IS NULL""")).rowcount
        # Rows filled by an older rule that gave undated baseline jobs our first-scan time.
        session.execute(text("UPDATE jobs SET listed_at = NULL WHERE baseline AND posted_at IS NULL AND listed_at IS NOT NULL"))
        session.commit()
    with SessionLocal() as session:
        session.merge(ProbeCache(company_key=ONCE_MARKER, probed_at=datetime.now(timezone.utc), found="done"))
        session.commit()
    done += filled or 0
    if done:
        log.info("Backfilled %d jobs", done)
    return done


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run a single poll and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    init_db()
    backfill()
    if args.once:
        print(asyncio.run(poll_once()))
        return

    async def forever():
        while True:
            await poll_once()
            await asyncio.sleep(settings.poll_minutes * 60)

    asyncio.run(forever())


if __name__ == "__main__":
    main()
