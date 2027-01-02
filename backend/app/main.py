import asyncio
import base64
import hashlib
import logging
import re

import httpx
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator

from app.pipeline.sponsorship import LIKELY_FILINGS, sponsor_likelihood
from sqlalchemy import Integer, and_, case, column, exists, false, func, literal_column, or_, select, text, true
from sqlalchemy import insert as sa_insert
from sqlalchemy import table as sa_table
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.db import INT64_MAX, SessionLocal, engine, checkpoint as db_checkpoint, get_session, indexed_by, init_db, is_sqlite
from app.everify import lookup as everify_lookup
from app.logos import logo_domain
from app.uscis import lookup as uscis_lookup
from app import employer_signals
from app.h1b import role_history, sponsor_index
from app.models import APPLICATION_STATUSES, Application, Company, H1BSponsor, HiddenEmployer, HiddenJob, Job, JobEvent, JobLocation, JobMatch, UnseenJob, User, UserProfile
from app.notify.email import email_configured, email_mode, send_test
from app.pipeline.detect import detect_from_page
from app.pipeline import liveness
from app.pipeline import employer_sponsorship
from app import matching
from app import place_counts, warm_pages
from app import role_suggestions as role_suggestions_file
from app import api_timings
from app.pipeline import scoring
from app.pipeline.alerts import EASTERN, deliver_alerts
from app.pipeline.reminders import ACTIVE_STATUSES, FOLLOW_UP_DAYS, deliver_reminders
from app.pipeline.describe import fetch_description
from app.pipeline.pay import per_year
from app.pipeline.filters import exclude_terms
from app.pipeline.scoring import ensure_scores, get_profile, stored_scores
from app.activity import record
from app.admin import router as admin_router
from app.support import router as support_router
from app.resume_api import router as resume_router
from app.ask import router as ask_router
from app.push_api import router as push_router
from app.outreach_api import router as outreach_router
from app.apply_api import router as apply_router
from app.hidden_api import router as hidden_router
from app.watch_api import router as watch_router
from app.oflc_api import router as oflc_router
from app.company_report import router as company_report_router
from app.auth import COOKIE, admin_user, current_user, require_login, router as auth_router
from app.pipeline.poller import (
    MIN_DESCRIPTION_CHARS, USER_AGENT, apply_flags, backfill, poll_once, refresh_role_match, refresh_role_match_for,
)
from app.pipeline.search import distinct_roles, expand_query, fts_all_words, fts_any_term, fts_company
from app.prefs import get_prefs, sync_companies
from app.recruiters import hiring_posts_url, hunter_configured, hunter_lookup, search_links
from app.sources import ADAPTERS
from app.sources.http_util import public_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# Fast boards (Greenhouse, Lever, Ashby, aggregators) and slow ones (Workday, SmartRecruiters: a request
# per job) poll in separate lanes with their own locks, so a long Workday scan never delays the fast boards.
# Each lane runs in its own worker process (app/lanes.py, settings.poll_workers); without workers, in a thread
# of this process with its own lock.
from app.lanes import LANES  # noqa: E402

_poll_locks = {lane: threading.Lock() for lane in LANES}
_last_poll: dict[str, dict] = {}


def _lane_busy(lane: str) -> bool:
    """Whether a lane (or "discovery") is polling right now: its worker's status file, or this process's lock."""
    if not settings.poll_workers:
        return _discovery_lock.locked() if lane == "discovery" else _poll_locks[lane].locked()
    from app import lanes

    st = lanes.lane_status(lane)
    try:  # a worker that stopped mid-poll left polling=true behind: trust it only with a recent heartbeat
        fresh = datetime.now(timezone.utc) - datetime.fromisoformat(st["heartbeat"]) < timedelta(minutes=2)
    except (KeyError, ValueError):
        fresh = False
    return bool(st.get("polling")) and fresh


WARM_AFTER_START_SECONDS = 20  # the server answers by then; the index warm-up runs alongside


def _after_poll(lane: str, summary: dict) -> None:
    """The API process's share of a finished poll (the worker does scoring and alerts)."""
    _last_poll[lane] = summary
    if lane == "fast":
        # Cached result pages would miss this poll's jobs. Only the fast lane's: pages live JOBS_CACHE_SECONDS (60)
        # anyway, and with five lanes finishing every few minutes the cache rarely lived a minute (2026-12-13).
        _jobs_cache.clear()
        _refresh_place_counts_if_old()  # location picker counts catch up with new jobs, at most every 20 minutes
        threading.Thread(target=_warm_suggestions, daemon=True).start()
        if settings.scheduler_enabled:
            warm_pages.warm_in_background()  # people's first pages read ahead, in their own process


# Counting stops here ("2,000+"): counting further meant reading up to 10,000 matching jobs (42 s cold).
COUNT_CAP = 2_000
MATCH_RECENT_DAYS = 30  # Best match lists jobs listed within this many days first


def _unseen():
    """An open IT job its board hasn't listed for 14+ days (table unseen_jobs, pipeline/unseen.py): Best match lists
    these last, after older jobs we've seen recently (2026-12-15: 31% of open IT jobs, nearly all Workday's)."""
    return exists().where(UnseenJob.job_id == Job.id)


def _match_recent():
    """A job listed (or, undated, found) within MATCH_RECENT_DAYS: Best match puts these first."""
    return func.coalesce(Job.listed_at, Job.first_seen_at) >= datetime.now(timezone.utc) - timedelta(days=MATCH_RECENT_DAYS)


def _checkpoint() -> None:
    """Fold the WAL back into the database. With the API reading nonstop, SQLite's automatic checkpoints
    never get to reset it, and a WAL that grows to gigabytes slows every read."""
    try:
        db_checkpoint()  # never stalls writers (app.db.checkpoint)
    except Exception:
        log.warning("WAL checkpoint failed", exc_info=True)


def run_poll(lane: str) -> dict:
    """Run one poll of a lane in this thread; skip if that lane is already polling."""
    lock = _poll_locks[lane]
    if not lock.acquire(blocking=False):
        return {"skipped": f"the {lane} lane is already polling"}
    try:
        started = datetime.now(timezone.utc)
        summary = asyncio.run(poll_once(lane))
        _last_poll[lane] = {**summary, "started_at": started.isoformat(), "finished_at": datetime.now(timezone.utc).isoformat()}
        _checkpoint()
        _jobs_cache.clear()  # cached result pages would miss this poll's jobs
        if lane == "fast":
            _refresh_place_counts_if_old()
            threading.Thread(target=_warm_suggestions, daemon=True).start()
            scoring.refresh_in_background()  # score this poll's new jobs against the resume
            deliver_alerts()  # each user's due alerts (opt-in, per their frequency and daily cap)
            deliver_reminders()  # tracker follow-ups due today (once a morning)
            from app.pipeline.push import deliver_push

            deliver_push()  # phone notifications: new jobs within minutes
            from app.pipeline.watches import deliver_watches

            deliver_watches()  # followed employers and saved searches
            from app.pipeline.digest import deliver_digests

            try:
                deliver_digests()  # the Sunday digest email (pipeline/digest.py)
            except Exception:
                log.warning("Weekly digest failed", exc_info=True)
        return summary
    except Exception:
        log.exception("Poll of %s lane failed", lane)
        return {"error": "poll failed, see server logs"}
    finally:
        lock.release()


_discovery_lock = threading.Lock()


def run_discovery() -> dict:
    """One run of the always-on board discovery (pipeline/autodiscover.py) in this thread; skipped if one is
    already running. Its own lock, so it never holds up a polling lane."""
    from app.pipeline import autodiscover

    if not _discovery_lock.acquire(blocking=False):
        return {"skipped": "discovery is already running"}
    try:
        summary = asyncio.run(autodiscover.run_once())
        summary["jobdiva_added"] = asyncio.run(autodiscover.jobdiva_portals())  # weekly
        summary["crawl_added"] = asyncio.run(autodiscover.crawl_new_index())  # only when a new index is out
        from app.pipeline import sbir

        summary["sbir_added"] = asyncio.run(sbir.maybe_import())  # only when SBIR.gov publishes a new award file
        summary.update(_upkeep())
        return summary
    except Exception:
        log.exception("Board discovery failed")
        return {"error": "discovery failed, see server logs"}
    finally:
        _discovery_lock.release()


def _upkeep() -> dict:
    from app.pipeline import upkeep

    return upkeep.run()


def _backfill_until_done(wait_seconds: int = 60) -> None:
    while True:
        time.sleep(wait_seconds)
        try:
            backfill()
            log.info("Postponed backfill finished")
            return
        except OperationalError as e:
            log.warning("Backfill still waiting for the database (%s)", e.orig)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with SessionLocal() as session:
        sync_companies(session, settings.companies_file)
    try:
        backfill()
    except OperationalError as e:
        # Another process held the write lock past the busy timeout (2026-11-10: a visa_signals re-read). That
        # used to end the startup ("Application startup failed. Exiting."), so the site stayed down; the backfill
        # only fills older rows, so retry it in the background instead.
        log.warning("Startup backfill postponed (%s); retrying in the background", e.orig)
        threading.Thread(target=_backfill_until_done, daemon=True).start()
    scheduler = BackgroundScheduler()
    workers = settings.scheduler_enabled and settings.poll_workers
    if settings.scheduler_enabled:
        from app.db import keep_indexes_warm

        threading.Thread(target=keep_indexes_warm, daemon=True).start()  # first searches fast, not cold disk reads
        from app import stall_watch

        stall_watch.start()  # logs every thread's stack if the API ever freezes (2026-12-23: 8-9 s freezes)
        threading.Thread(target=employer_signals.keep_cap_exempt_keys_fresh, daemon=True).start()  # cap-exempt filter never waits
        # Location picker counts, off the startup path: the last saved file at once, a fresh count in its own process
        # (in a thread where there is no database file)
        _load_place_file()
        _recount_places()
        threading.Thread(target=matching.model, daemon=True).start()  # the embedding model (1.7 s): late scores never wait for it
        with SessionLocal() as s:
            p = get_prefs(s)
            include, exclude = list(p.include_keywords), list(p.exclude_keywords)
        threading.Thread(target=refresh_role_match, args=(include, exclude), daemon=True).start()  # rules may have changed
        threading.Thread(target=_warm_suggestions, daemon=True).start()  # the "Your roles" bar's counts
        warm_pages.warm_in_background(delay=WARM_AFTER_START_SECONDS)  # each person's first page
        scoring.refresh_in_background()  # jobs found while the backend was off
        _open_counts_lock.acquire()
        threading.Thread(target=_recount_open_jobs, daemon=True).start()  # the Sources page's counts
    if workers:
        from app import lanes

        for lane in lanes.WORKERS:  # what the workers last reported, until their next poll
            if lanes.lane_status(lane).get("last"):
                _last_poll[lane] = lanes.lane_status(lane)["last"]
        lanes.start_workers()
        threading.Thread(target=lanes.watch_lanes, args=(_after_poll,), daemon=True).start()
    elif settings.scheduler_enabled:
        first_run = datetime.now() if settings.poll_on_startup else None
        for lane in LANES:
            scheduler.add_job(run_poll, "interval", args=[lane], minutes=settings.poll_minutes,
                              next_run_time=first_run, max_instances=1, coalesce=True)
        if settings.autodiscover_minutes > 0:  # finds new employers' boards by itself, a batch an hour
            scheduler.add_job(run_discovery, "interval", minutes=settings.autodiscover_minutes,
                              next_run_time=datetime.now() + timedelta(minutes=10), max_instances=1, coalesce=True)
        scheduler.start()
    yield
    if scheduler.running:
        scheduler.shutdown(wait=False)
    if workers:
        lanes.stop_workers()


def ids_in_range(request: Request) -> None:
    """App-wide: a numeric path id too big for the database names nothing (404). Binding it raised
    OverflowError, a 500, on every route with an id ({job_id}, {app_id}, {user_id}, ...)."""
    for value in request.path_params.values():
        digits = str(value).strip().lstrip("+-")
        if digits.isdigit() and (len(digits) > 19 or int(digits) > INT64_MAX):
            raise HTTPException(404, "not found")


app = FastAPI(title="Job Portal", lifespan=lifespan, dependencies=[Depends(ids_in_range), Depends(require_login)],
              # The automatic API pages (/docs, /openapi.json) show every route: off unless API_DOCS=true.
              docs_url="/docs" if settings.api_docs else None, redoc_url=None,
              openapi_url="/openapi.json" if settings.api_docs else None)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(support_router)
app.include_router(resume_router)
app.include_router(ask_router)
app.include_router(push_router)
app.include_router(outreach_router)
app.include_router(apply_router)
app.include_router(hidden_router)
app.include_router(watch_router)
app.include_router(oflc_router)
app.include_router(company_report_router)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])

# GET /api/jobs responses by query string. The Feed asks for the same pages again and again (its
# 60-second refresh, going back to an earlier filter, the freshness counts), and a page takes seconds on
# 1.6M jobs. Cleared after every poll and by any change the user makes (tracking a job, editing prefs).
JOBS_CACHE_SECONDS = 60
_jobs_cache: dict[str, tuple[float, bytes]] = {}


SLOW_REQUEST_SECONDS = 3.0


@app.middleware("http")
async def _log_slow(request: Request, call_next):
    """A warning for any API request slower than SLOW_REQUEST_SECONDS, with its path and query, so a slow page a
    user reports can be found in the journal (uvicorn's access log has no timings). No user is named."""
    start = time.monotonic()
    response = await call_next(request)
    took = time.monotonic() - start
    if request.headers.get(warm_pages.REPLAY_HEADER):
        return response  # the warm-up's own replay of someone's first page: nobody waited for it
    api_timings.record(request.method, request.url.path, str(request.url.query), took)  # the health check's speed line
    if took > SLOW_REQUEST_SECONDS and request.url.path.startswith("/api/"):
        log.warning("slow request %.1fs %s %s?%s", took, request.method, request.url.path, str(request.url.query)[:400])
    return response


@app.middleware("http")
async def _rate_limit(request: Request, call_next):
    """At most settings.api_requests_per_minute API requests a minute per visitor (app/ratelimit.py).

    A visitor is their login cookie, else their address (behind Caddy, the real one via --proxy-headers). A
    person clicking around makes a few dozen a minute; a script could keep the 2-vCPU server's CPUs busy and the
    pollers would fall behind. /api/status is exempt: every open tab asks for it every 10 seconds.
    """
    from fastapi.responses import JSONResponse

    from app.ratelimit import limits

    path = request.url.path
    if path.startswith("/api/") and path != "/api/status" and settings.api_requests_per_minute > 0:
        cookie = request.cookies.get(COOKIE)
        ip_key = "api:ip:" + (request.client.host if request.client else "?")
        if cookie:
            # The cookie isn't checked here, so a script sending a new made-up cookie each time would never hit the
            # per-visitor limit: the address is counted too, at 10x (a campus or office network puts many people behind one address).
            key = "api:s:" + hashlib.sha256(cookie.encode()).hexdigest()[:24]
            ok = limits.allow(key, settings.api_requests_per_minute, 60)
            if ok and not limits.allow(ip_key + ":cookies", settings.api_requests_per_minute * 10, 60):
                ok, key = False, ip_key + ":cookies"
        else:
            key = ip_key
            ok = limits.allow(key, settings.api_requests_per_minute, 60)
        if not ok:
            return JSONResponse({"detail": "Too many requests. Please wait a minute and try again."}, status_code=429,
                                headers={"Retry-After": str(limits.retry_after(key, 60))})
    return await call_next(request)


@app.middleware("http")
async def _cache_job_lists(request: Request, call_next):
    if request.method != "GET":
        # Opening a job checks its apply page (POST .../verify) every time: that mustn't empty the cache. A job
        # it finds closed drops out of cached pages at the next poll.
        if request.url.path.startswith("/api/") and not request.url.path.endswith(("/verify", "/describe")):
            _jobs_cache.clear()
        return await call_next(request)
    if request.url.path != "/api/jobs":
        return await call_next(request)
    key = request.cookies.get(COOKIE, "") + "|" + request.url.query  # pages are personal: one cache per login
    if settings.scheduler_enabled and warm_pages.changed(request.cookies.get(COOKIE, ""), request.url.query):
        # This person's first page, replayed after restarts and polls so it opens warm (app/warm_pages.py)
        threading.Thread(target=warm_pages.remember, args=(request.cookies[COOKIE], request.url.query),
                         daemon=True).start()
    hit = _jobs_cache.get(key)
    if hit and time.monotonic() - hit[0] < JOBS_CACHE_SECONDS:
        return Response(content=hit[1], media_type="application/json", headers={"X-Cache": "hit"})
    response = await call_next(request)
    if response.status_code != 200:
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    if len(_jobs_cache) > 500:
        _jobs_cache.clear()
    _jobs_cache[key] = (time.monotonic(), body)
    return Response(content=body, status_code=200, media_type="application/json", headers={"X-Cache": "miss"})


# ---------- schemas ----------

class PlaceOut(BaseModel):
    city: str | None
    state: str | None
    country: str | None


class TrackedOut(BaseModel):
    id: int
    status: str


class JobOut(BaseModel):
    id: int
    company: str
    company_id: int
    source: str
    title: str
    location: str
    places: list[PlaceOut]
    remote: bool
    url: str
    department: str
    posted_at: datetime | None
    first_seen_at: datetime
    listed_at: datetime | None
    listed_until: datetime | None
    valid_through: datetime | None = None  # the posting's own apply-by date (Job.valid_through)
    checked_at: datetime | None
    closed_at: datetime | None
    is_repost: bool
    repost_of_id: int | None
    repost_kind: str | None  # "repost", "duplicate" or "resurfaced" (see process_company); None if not a repeat
    no_sponsor: bool
    student_visa: str | None  # "welcome" / "excluded": what the description says about OPT/CPT (F-1)
    everify_text: bool  # the description says the employer uses E-Verify
    sponsors_text: bool = False  # the description says it sponsors visas (and doesn't rule it out anywhere)
    everify: str | None  # the employer in USCIS's E-Verify list: "yes" (enrolled), "ended", None (not found)
    logo_domain: str | None  # the employer's website, for its logo (app/logos.py); None shows initials
    match: dict | None = None  # resume match (app/matching.py): score, matched/missing skills; None without a resume
    seniority: str
    min_years: int | None
    exp_level: str
    baseline: bool
    h1b_filings: int | None
    employer_kind: str | None = None  # "consultancy", "staffing" or empty (h1b.job_employer_kind): a badge
    listing_flag: str | None = None  # "scam" or "mlm" (pipeline/listing_quality): a red badge; "blast" (pipeline/blasting): amber
    it_role: str | None = None  # "tech", "edge", "other" (hidden by default), "kept" (a person said it's IT)
    # Employer signals (app/employer_signals.py, 2026-12-10): likely cap-exempt (no lottery), this week's new IT
    # jobs against the usual week, whether this job looks stale from our history, and the usual H-1B wage level of
    # the employer's filings for this occupation (the FY2027 lottery is weighted by it).
    cap_exempt: bool = False
    momentum: dict | None = None
    stale: bool = False
    wage_level: str | None = None
    # The OFLC prevailing-wage level the stated pay reaches in the job's county for its occupation (app/oflc.py):
    # level 0 (below Level I) to 4, the lottery entries it would get, and the place it was judged in.
    pay_level: dict | None = None
    # Days since the job was last listed on its own board, when that is UNSEEN_DAYS or more (else None): the board
    # has been failing (Workday's block) or no longer lists it in the scans we can do, so it may have closed. A badge.
    unseen_days: int | None = None
    # For a job with no description and no flag: how often the employer's described IT postings rule sponsorship
    # out ({rules_out, described, share}; pipeline/employer_sponsorship.py, 50%+ of 10+ postings). A badge only.
    employer_no_sponsor: dict | None = None
    # The pay the posting states (Job.pay_*): in pay_period units; pay_source "ats" (the ATS's own field) or "text"
    pay_min: float | None = None
    pay_max: float | None = None
    pay_period: str | None = None
    pay_currency: str | None = None
    pay_source: str | None = None
    application: TrackedOut | None
    # How likely the employer is to sponsor (pipeline/sponsorship.sponsor_likelihood): likely, possible,
    # unlikely or ruled_out. Derived from the fields above, so it never disagrees with them.
    sponsor_likely: str = "unlikely"

    @model_validator(mode="after")
    def _sponsor_likely(self):
        self.sponsor_likely = sponsor_likelihood(self.no_sponsor, self.sponsors_text, self.h1b_filings, self.everify)
        self.location = tidy_location(self.location)
        return self


def tidy_location(location: str) -> str:
    """A place part repeated right after itself, as some boards send it ("Austin, TX, TX, US"), shown once.
    Only for display: the stored text feeds fingerprints and place parsing."""
    parts = (location or "").split(",")
    if len(parts) < 2:
        return location
    out = [parts[0]]
    for p in parts[1:]:
        if p.strip() and p.strip().lower() == out[-1].strip().lower():
            continue
        out.append(p)
    return ",".join(out)


class EventOut(BaseModel):
    kind: str
    at: datetime
    detail: str


class SponsorOut(BaseModel):
    filings: int
    employers: list[str]  # DOL employer names that matched, biggest first
    top_titles: list[str]
    source: str


class OriginalOut(BaseModel):
    id: int
    title: str
    company: str
    url: str
    first_seen_at: datetime
    closed_at: datetime | None


class WageLevelOut(BaseModel):
    usual: str  # "I".."IV": the commonest prevailing-wage level of the employer's filings for this occupation
    entries: int  # lottery entries a registration at that level gets (FY2027 weighted lottery: I=1 ... IV=4)
    filings: int  # filings with a level
    mix: dict[str, float]  # share of filings per level


class H1BRoleOut(BaseModel):
    soc_code: str
    soc_title: str
    filings: int
    median_wage: int | None
    low_wage: int | None
    high_wage: int | None
    top_titles: list[str]
    top_cities: list[str]
    wage_level: WageLevelOut | None = None


class H1BMatchOut(H1BRoleOut):
    matched_by: str  # "title" (similar LCA job titles) or "occupation" (the usual occupation for the title)


class H1BHistoryOut(BaseModel):
    total: int
    match: H1BMatchOut | None
    roles: list[H1BRoleOut]


class EVerifyOut(BaseModel):
    status: str  # "yes" or "ended"
    since: date | None  # earliest enrollment
    ended: date | None  # when the last account ended ("ended" only)
    name: str  # the enrolled name that matched
    workforce: str
    accounts: int


class USCISYearOut(BaseModel):
    fiscal_year: int
    new_approvals: int
    new_denials: int
    approvals: int
    denials: int


class USCISOut(BaseModel):
    years: list[USCISYearOut]  # newest first
    names: list[str]  # petitioner names that matched


class JobDetailOut(JobOut):
    description: str
    repost_of: OriginalOut | None
    h1b_roles: H1BHistoryOut | None  # the employer's H-1B filings by occupation, and the one fitting this job
    everify_info: EVerifyOut | None
    uscis: USCISOut | None  # H-1B petitions USCIS approved and denied, per fiscal year
    events: list[EventOut]
    sponsor: SponsorOut | None
    hiring_posts_url: str  # LinkedIn posts saying they're hiring for this role at this company (a link, never fetched)
    # The AI visa reader's verdict (pipeline/visa_reader.py): sponsorship, opt_cpt, us_persons_only,
    # clearance_required, evidence (the sentence it relied on) and model. None until the job has been read.
    visa_ai: dict | None = None
    removed: dict | None = None  # {"reason", "employer"} when the user removed this job or its employer
    pay_levels: dict | None = None  # oflc.job_levels with detail: thresholds, the raise to the next level, last year
    freshness: dict | None = None  # employer_signals.freshness: verdict, reasons, open days, usual time to close


class JobPage(BaseModel):
    total: int
    total_capped: bool = False  # more than COUNT_CAP matches; total is COUNT_CAP
    # With fresh_counts=true: matches posted in the last 1, 6 and 24 hours ({"1": n, "6": n, "24": n}).
    fresh: dict[str, int] | None = None
    related_terms: list[str]
    items: list[JobOut]


class CompanyOut(BaseModel):
    id: int
    name: str
    ats: str
    slug: str
    enabled: bool
    last_polled_at: datetime | None
    last_status: str | None
    open_jobs: int


class CompanyIn(BaseModel):
    name: str
    ats: str
    slug: str


class CareersUrlIn(BaseModel):
    url: str
    name: str = ""


class CompanyPatch(BaseModel):
    enabled: bool


class PrefsModel(BaseModel):
    include_keywords: list[str]
    exclude_keywords: list[str]
    email_alerts: bool = False  # read-only here: switched on in /api/alerts/settings (needs a confirmed email)
    hide_no_sponsor: bool = True
    exclude_senior: bool = True


class AlertSettingsIn(BaseModel):
    email_alerts: bool | None = None
    alert_frequency: Literal["instant", "hourly", "daily"] | None = None
    alert_min_score: int | None = Field(None, ge=0, le=100)
    alert_min_pay: int | None = Field(None, ge=0, le=2_000_000)
    alert_daily_cap: int | None = Field(None, ge=1, le=50)
    hide_no_sponsor: bool | None = None
    exclude_senior: bool | None = None
    tracker_reminders: bool | None = None
    weekly_digest: bool | None = None


class ApplicationOut(BaseModel):
    id: int
    job_id: int | None
    company: str
    title: str
    url: str
    location: str
    status: str
    applied_at: datetime | None
    notes: str
    contact: str
    created_at: datetime
    updated_at: datetime
    job_closed: bool | None
    job_closed_at: datetime | None = None
    follow_up_on: date | None = None
    reached_out_on: date | None = None


class ApplicationIn(BaseModel):
    job_id: int | None = Field(None, ge=1, le=INT64_MAX)
    company: str | None = Field(None, max_length=500)
    title: str | None = Field(None, max_length=500)
    url: str = Field("", max_length=3000)
    location: str = Field("", max_length=500)
    status: str = Field("applied", max_length=40)
    notes: str = Field("", max_length=20_000)
    contact: str = Field("", max_length=3000)


class ApplicationPatch(BaseModel):
    status: str | None = Field(None, max_length=40)
    notes: str | None = Field(None, max_length=20_000)
    contact: str | None = Field(None, max_length=3000)
    applied_at: datetime | None = None
    follow_up_on: date | None = None


REPEAT_KINDS = ("repost", "duplicate", "resurfaced")


def _repeat_kinds(session: Session, jobs: list[Job]) -> dict[int, str]:
    """Which kind of repeat each flagged job is, from the JobEvent written when it was found."""
    ids = [j.id for j in jobs if j.is_repost]
    if not ids:
        return {}
    rows = session.execute(
        select(JobEvent.job_id, JobEvent.kind).where(JobEvent.job_id.in_(ids), JobEvent.kind.in_(REPEAT_KINDS))
    )
    return {job_id: kind for job_id, kind in rows}


def repeats_page(session: Session, parts: list, order: tuple, sort: str, limit: int, offset: int) -> list[int]:
    """One page from several queries that each walk the sort index (the repeats view's normal jobs and its
    repeats): the first offset+limit of each, merged in the page's sort order."""
    n = offset + limit
    ids = [i for part in parts for i in session.scalars(part.order_by(*order).limit(n))]
    if not ids:
        return []
    rows = {r.id: r for r in session.execute(
        select(Job.id, Job.first_seen_at, Job.listed_at, Job.company_name, Job.h1b_filings, Job.pay_year)
        .where(Job.id.in_(ids)))}

    def desc_nulls_last(col):
        return lambda i: (getattr(rows[i], col) is not None, getattr(rows[i], col) or 0)

    # (key, reverse) from the least to the most significant: Python's sort is stable.
    keys = {
        "newest": [(lambda i: i, True), (lambda i: rows[i].first_seen_at, True)],
        "posted": [(lambda i: i, True), (desc_nulls_last("listed_at"), True)],
        "company": [(lambda i: rows[i].first_seen_at, True), (lambda i: rows[i].company_name or "", False)],
        "sponsor": [(lambda i: rows[i].first_seen_at, True), (desc_nulls_last("h1b_filings"), True)],
        "pay": [(lambda i: rows[i].first_seen_at, True), (desc_nulls_last("pay_year"), True)],
    }.get(sort, [(lambda i: i, True), (lambda i: rows[i].first_seen_at, True)])
    for key, reverse in keys:
        ids.sort(key=key, reverse=reverse)
    return ids[offset:offset + limit]


def _match_brief(m: JobMatch | None) -> dict | None:
    """What a job card shows of a match: the score and a few matched and missing skills."""
    if m is None:
        return None
    d = m.detail or {}
    return {"score": m.score, "matched": (d.get("matched") or [])[:4], "missing": (d.get("missing") or [])[:3],
            "skills_asked": d.get("skills_asked", 0), "notes": d.get("notes") or []}


UNSEEN_DAYS = 14


def unseen_days(job: Job, now: datetime | None = None) -> int | None:
    """Whole days since an open job was last seen listed by its source, if UNSEEN_DAYS or more. last_seen_at is
    rewritten at most daily (poller.LAST_SEEN_RESOLUTION). A liveness check isn't counted: it records unclear
    answers (429s) too, and a page that answers 200 isn't proof the job is still listed."""
    if job.closed_at is not None or job.last_seen_at is None:
        return None
    days = ((now or datetime.now(timezone.utc)) - job.last_seen_at).days
    return days if days >= UNSEEN_DAYS else None


def _job_out(job: Job, repeat_kind: str | None = None, application: Application | None = None) -> dict:
    skip = ("company", "source", "places", "application", "repost_kind", "logo_domain", "match", "sponsor_likely",
            "cap_exempt", "momentum", "stale", "wage_level", "pay_level", "unseen_days", "employer_no_sponsor")
    data = {k: getattr(job, k) for k in JobOut.model_fields if k not in skip}
    data["unseen_days"] = unseen_days(job)
    if job.is_repost:  # jobs flagged before kinds were recorded: no original means resurfaced
        data["repost_kind"] = repeat_kind or ("repost" if job.repost_of_id else "resurfaced")
    else:
        data["repost_kind"] = None
    data["company"] = job.company_name or job.company.name
    data["logo_domain"] = logo_domain(job.url or "", job.company.ats, job.company.slug, data["company"])
    data["source"] = job.company.ats
    data["exp_level"] = job.exp_level or "unknown"
    data["places"] = [{"city": p.city, "state": p.state, "country": p.country} for p in job.places]
    data["application"] = {"id": application.id, "status": application.status} if application else None
    return data


def _applications_for(session: Session, user: User, job_ids: list[int]) -> dict[int, Application]:
    """This user's tracker entries for these jobs: job id -> entry."""
    if not job_ids:
        return {}
    return {a.job_id: a for a in session.scalars(
        select(Application).where(Application.user_id == user.id, Application.job_id.in_(job_ids)))}


def _own_roles_match(session: Session, user: User) -> str | bool | None:
    """The full-text match of this user's own For-you roles (see _own_roles); None when role_match already is exactly
    their roles, False when they have none."""
    from app.pipeline.search import fts_any_term

    mine, everyone = get_prefs(session, user.id), get_prefs(session)
    if mine is everyone or (sorted(mine.include_keywords or []) == sorted(everyone.include_keywords or [])
                            and set(mine.exclude_keywords or []) <= set(everyone.exclude_keywords or [])):
        return None
    include = fts_any_term(mine.include_keywords or [])
    if include is None:
        return False
    extra_exclude = [w for w in mine.exclude_keywords or [] if w not in set(everyone.exclude_keywords or [])]
    exclude = fts_any_term(exclude_terms(extra_exclude)) if extra_exclude else None
    return f"({include}) NOT ({exclude})" if exclude else include


def _own_roles(session: Session, user: User):
    """The extra condition for this user's For you, or None when Job.role_match already is exactly their roles.

    Job.role_match is everyone's roles together (prefs.get_prefs); a user's own roles, minus the words only they
    exclude, are a full-text match on titles (an id set, so the sort-index walk stays index-only)."""
    match = _own_roles_match(session, user)
    if match is None:
        return None
    if match is False:
        return false()
    if session.get_bind().dialect.name != "sqlite":
        return _fts("fts_own_roles", match)
    # "+jobs.id", so SQLite walks the sort index (role_match and it_role are in it: index-only) and checks each id
    # against the match list; as a plain IN it started from every job ever matching the roles and read each row past
    # its description, then sorted them: 4-50 s for a For you page after each poll (2026-12-17).
    matches = text("SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH :fts_own_roles AND rowid > :fts_lo").bindparams(
        fts_own_roles=match, fts_lo=0)
    return literal_column("+jobs.id").in_(matches.columns(column("rowid", Integer)))


def _company_out(company: Company, open_jobs: int) -> dict:
    return {**{k: getattr(company, k) for k in CompanyOut.model_fields if k != "open_jobs"}, "open_jobs": open_jobs}


def _title_matches(term: str):
    """Title contains the term; short terms ("hr", "sre", "bi") must be whole words."""
    if len(term) > 4:
        return Job.title.ilike(f"%{term}%")
    patterns = [term, f"{term} %", f"% {term}", f"% {term} %", f"%({term})%", f"% {term},%", f"%/{term}%", f"%{term}/%"]
    return or_(*(Job.title.ilike(p) for p in patterns))


def _has_all_words(q: str):
    """Title contains every word of the query, in any order ("Analyst, Data" matches "data analyst")."""
    words = [w for w in re.findall(r"[\w+#&.-]+", q.lower()) if w not in ("and", "or", "of", "the", "a", "an", "in")]
    return and_(*(_title_matches(w) for w in words)) if words else true()


def _fts(name: str, match: str):
    """jobs whose title/company FTS5 entry matches (db._ensure_title_search keeps jobs_fts in sync)."""
    # A real IN expression (not raw SQL), so a search's ranking tiers can negate it ("typed but not the phrase").
    # fts_lo: only matches with a newer id (0 = all); FTS5 seeks there instead of reading every older id. Set per query
    # with .params(fts_lo=...) by _recent_first, the same for every full-text list in the statement.
    matches = text(f"SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH :{name} AND rowid > :fts_lo").bindparams(
        **{name: match, "fts_lo": 0})
    return Job.id.in_(matches.columns(column("rowid", Integer)))


# Recent-first windows for a broad search (ids newer than the newest id minus this; then all of them). Job ids grow with
# the time we found the job (~100k a day with first scans), and a page sorted newest or posted shows recent jobs.
RECENT_WINDOWS = (100_000, 400_000)
RECENT_MARGIN = timedelta(hours=2)
RECENT_SPARE = 3  # a window needs this many times the jobs wanted in raw matches before it's tried  # lanes save in parallel, so ids and found times are only nearly in step


def _recent_first(session: Session, stmt, sort_col, need: int | None, match: str):
    """Rows of a walk ordered by sort_col DESC (limit need), looked for among recent jobs first. A window's answer is
    taken only when it fills the page and its last job is newer than anything outside the window (the newest found or
    posted time of the ids just below it, plus a margin), so the result is the same as the full query's. Else the next
    window, and last the full query. need=None counts instead: a window with more than COUNT_CAP matches is the capped
    count. "engineer" 5 s -> 0.4 s: every "jobs.id IN (MATCH)" list is built only for the window (2026-12-19)."""
    top = session.scalar(select(func.max(Job.id))) or 0
    # A window is tried only when its raw full-text matches (counted up to a cap: cheap) are several times what the
    # page or the capped count needs; filters drop many. "data engineer" (25k matches, few recent) tried both windows
    # and the full count: three counts for one.
    enough = RECENT_SPARE * (COUNT_CAP + 1 if need is None else need)
    for size in RECENT_WINDOWS:
        lo = top - size
        if lo <= 0:
            break
        # The size check over a window rounded down to a 1,000-id step, so it's remembered between polls (a slightly
        # bigger window: at worst a window is tried that can't fill the page, and the next one runs).
        if _fts_count(session, match, enough, lo - lo % 1000) < enough:
            continue
        windowed = stmt.where(Job.id > lo).params(fts_lo=lo)
        if need is None:
            # Counted through ix_jobs_id_feed (keyed by id): "id > lo" is then a range of it. Left alone SQLite walked
            # every open job in ix_jobs_by_sponsor checking the id (For you's count 0.87 -> 0.19 s, 2026-12-19).
            if not any("INDEXED BY" in str(p[0]) for p in getattr(windowed, "_prefixes", ())):
                windowed = indexed_by(windowed, "ix_jobs_id_feed")
            n = session.scalar(select(func.count()).select_from(windowed.limit(COUNT_CAP + 1).subquery()))
            if n > COUNT_CAP:
                return n
            continue
        got = list(session.scalars(windowed.limit(need)))
        if len(got) < need:
            continue
        older = indexed_by(select(func.max(Job.first_seen_at), func.max(Job.listed_at))
                           .where(Job.id > lo - 5000, Job.id <= lo), "ix_jobs_id_feed")
        newest_found, newest_listed = session.execute(older).one()
        bound = max([t for t in (newest_found, newest_listed) if t is not None], default=None)
        last = session.scalar(indexed_by(select(sort_col).where(Job.id == got[-1]), "ix_jobs_id_feed"))
        if bound is not None and last is not None and last > bound + RECENT_MARGIN:
            return got
    if need is None:
        return session.scalar(select(func.count()).select_from(stmt.limit(COUNT_CAP + 1).subquery()))
    return list(session.scalars(stmt.limit(need)))


FTS_FIRST_MAX = 20_000
_fts_counts: dict[tuple, tuple[float, int]] = {}
FTS_COUNT_SECONDS = 300


def _fts_count(session: Session, match: str, cap: int, lo: int = 0) -> int:
    """Full-text matches (newer than id lo), counted up to cap, remembered FTS_COUNT_SECONDS: a search asks the same
    size questions on every visit and page, ~0.4 s each for a broad one ("engineer": 4 a page, 2026-12-19)."""
    key = (match, cap, lo)
    hit = _fts_counts.get(key)
    if hit and time.monotonic() - hit[0] < FTS_COUNT_SECONDS:
        return hit[1]
    n = session.scalar(text("SELECT count(*) FROM (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH :m AND rowid > :lo"
                            " LIMIT :cap)"), {"m": match, "lo": lo, "cap": cap})
    if len(_fts_counts) > 5000:
        _fts_counts.clear()
    _fts_counts[key] = (time.monotonic(), n)
    return n
# A state or city with more jobs than this is walked in the sort index instead of looked up job by job: lookups read
# each job's row past its description (it_role is stored after it), so California took 54 s (2026-11-19).
PLACE_WALK_MIN = 3_000
ID_FEED_SORTS = ("newest", "posted", "sponsor", "match")  # ix_jobs_id_feed has their columns (match: + scores)
WALK_INDEX = {"newest": "ix_jobs_by_found_v2", "posted": "ix_jobs_by_listed_v2"}  # a broad search's page: walk these
NARROW_SORTS = ("newest", "posted", "sponsor", "match", "company")  # sorts a narrowed search's page is taken in


def split_repeats_wanted(show_reposts: bool, repeat_kinds: list[str]) -> bool:
    """Whether "Show repeated jobs" has only some kinds ticked (the page then comes from two index walks)."""
    shown = [k for k in repeat_kinds if k in REPEAT_KINDS]
    return show_reposts and bool(shown) and len(set(shown)) < len(REPEAT_KINDS)


def _narrow_matches(session: Session, match: str, countries: list[str], states: list[str], cities: list[str]) -> None:
    """Fill the connection's temp table search_ids with the jobs a full-text match and a place have in common
    (one read of each list). Temp tables belong to the connection, so concurrent requests never share one, and
    writing one takes no lock on the database."""
    session.execute(text("CREATE TEMP TABLE IF NOT EXISTS search_ids (id INTEGER PRIMARY KEY)"))
    session.execute(text("DELETE FROM temp.search_ids"))
    place = select(JobLocation.job_id).where(*[cond for cond in (
        JobLocation.country.in_(countries) if countries else None,
        JobLocation.state.in_(states) if states else None,
        JobLocation.city.in_(cities) if cities else None) if cond is not None])
    matched = (select(literal_column("rowid")).select_from(text("jobs_fts"))
               .where(text("jobs_fts MATCH :m").bindparams(m=match)))
    target = sa_table("search_ids", column("id"), schema="temp")
    session.execute(sa_insert(target).from_select(["id"], matched.intersect(place)))


def _title_search(q: str, related: list[str]):
    """(exact phrase, what was typed, related roles, combined FTS match or None) for a search. "What was
    typed" is a title with every word of the query, or the company's name. The combined match is one FTS5
    query for "typed or related". Uses the full-text index on SQLite, LIKE scans elsewhere."""
    if is_sqlite and fts_all_words(q):
        typed_match = f"({fts_all_words(q)}) OR ({fts_company(q)})"
        any_related = fts_any_term(related)
        phrase = _fts("fts_phrase", fts_any_term([q]))
        typed = _fts("fts_typed", typed_match)
        combined = f"({typed_match}) OR ({any_related})" if any_related else typed_match
        return phrase, typed, _fts("fts_related", any_related) if any_related else None, combined
    typed = or_(_has_all_words(q), Job.company_name.ilike(f"%{q.strip()}%"))
    return _title_matches(q.strip().lower()), typed, or_(*(_title_matches(t) for t in related)) if related else None, None


_level_cache: dict[tuple, tuple[float, str | None]] = {}


def _usual_level(session: Session, job: Job) -> str | None:
    """The usual H-1B wage level (I-IV) of the employer's filings for this job's occupation, cached an hour."""
    if not job.h1b_filings:
        return None
    key = (job.company_key, job.title)
    hit = _level_cache.get(key)
    if hit and time.monotonic() - hit[0] < 3600:
        return hit[1]
    hist = role_history(session, job.company_name or job.company.name, job.title)
    match = (hist or {}).get("match") or {}
    level = (match.get("wage_level") or {}).get("usual")
    if len(_level_cache) > 50_000:
        _level_cache.clear()
    _level_cache[key] = (time.monotonic(), level)
    return level


_pay_level_cache: dict[tuple, tuple[float, dict | None]] = {}


def _pay_level(session: Session, job: Job, education: bool = False, detail: bool = False) -> dict | None:
    """The OFLC wage level the job's stated pay reaches in its US places (oflc.job_levels), cached an hour."""
    if job.pay_min is None:
        return None
    places = tuple((p.city, p.state) for p in job.places if p.country == "United States" and p.state)[:5]
    # A remote job with no US state: judged at the employer's own H-1B worksites (oflc.worksites). A job placed only
    # abroad is left out.
    remote = not places and bool(job.remote) and all(p.country == "United States" for p in job.places)
    if not places and not remote:
        return None
    key = (job.company_key, job.title, job.pay_min, job.pay_max, job.pay_period, job.pay_currency, places,
           education, detail, remote)
    hit = _pay_level_cache.get(key)
    if hit and time.monotonic() - hit[0] < 3600:
        return hit[1]
    from app import oflc

    out = oflc.job_levels(session, company=job.company_name or job.company.name, title=job.title,
                          pay_min=job.pay_min, pay_max=job.pay_max, period=job.pay_period,
                          currency=job.pay_currency, places=list(places), education=education, detail=detail,
                          remote=remote)
    if len(_pay_level_cache) > 50_000:
        _pay_level_cache.clear()
    _pay_level_cache[key] = (time.monotonic(), out)
    return out


def _page_signals(session: Session, jobs: list[Job]) -> dict[int, dict]:
    """Card badges for a page of jobs: likely cap-exempt, hiring momentum, stale, usual wage level. Never fails
    the page: a signal that errors is left out."""
    out: dict[int, dict] = {j.id: {} for j in jobs}
    try:
        surge = employer_signals.momentum(session, [j.company_key for j in jobs])
        for j in jobs:
            m = surge.get(j.company_key or "")
            out[j.id]["momentum"] = m if m and m["week"] else None
            out[j.id]["cap_exempt"] = employer_signals.cap_exempt(session, j.company_key or "")
    except Exception:
        log.warning("Employer signals failed for a page", exc_info=True)
    for j in jobs:
        try:
            out[j.id]["employer_no_sponsor"] = employer_sponsorship.signal(session, j)
            out[j.id]["wage_level"] = _usual_level(session, j)
            out[j.id]["pay_level"] = _pay_level(session, j, education=bool(out[j.id].get("cap_exempt")))
            # Stale needs the employer's history; only jobs open a while are worth the two index-only lookups.
            start = j.listed_at or j.first_seen_at
            if start and (datetime.now(timezone.utc) - start).days >= 30:
                out[j.id]["stale"] = employer_signals.freshness(session, j)["verdict"] == "stale"
        except Exception:
            log.warning("Job signals failed for job %s", j.id, exc_info=True)
    return out


def _learned(session: Session, user_id: int) -> dict:
    """What the user accepted from "Remove from my feed": states to leave out and whether to hide senior roles."""
    from app.models import UserPrefs

    row = session.execute(select(UserPrefs.exclude_states, UserPrefs.hide_senior).where(UserPrefs.user_id == user_id)).first()
    return {"states": list(row[0] or []) if row else [], "hide_senior": bool(row[1]) if row else False}


def _hidden_keys(session: Session, user_id: int) -> list[str]:
    """The employers a user removed from their feed (company_key)."""
    return list(session.scalars(select(HiddenEmployer.company_key).where(HiddenEmployer.user_id == user_id)))


# ---------- jobs ----------

@app.get("/api/jobs", response_model=JobPage)
def list_jobs(
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
    q: str = "",
    related: bool = True,
    also: list[str] = Query([]),
    skip: list[str] = Query([]),
    sort: Literal["newest", "posted", "company", "sponsor", "match", "pay"] = "newest",
    status: Literal["open", "closed", "all"] = "open",
    countries: list[str] = Query([]),
    states: list[str] = Query([]),
    cities: list[str] = Query([]),
    include_unplaced_remote: bool = True,
    exp_levels: list[str] = Query([]),
    max_years: int | None = Query(None, ge=0, le=100),
    remote_only: bool = False,
    sponsors_only: bool = False,
    sponsor_likely: str | None = None,  # "likely": likely only; "possible": likely or possible (sponsor_likelihood)
    everify_only: bool = False,  # employers in USCIS's E-Verify list, or whose posting says they use it
    hide_consultancies: bool = False,  # opt-in: leave out consultancies and staffing firms (Job.employer_kind)
    cap_exempt_only: bool = False,  # opt-in: only likely cap-exempt employers (no lottery; employer_signals)
    hide_flagged: bool = False,  # opt-in: leave out possible scams, MLM recruiting and mass-posted ads (Job.listing_flag)
    it_only: bool = True,  # FreshJobs is an IT job feed: leave out clearly non-IT jobs (Job.it_role "other")
    hide_no_sponsor: bool = True,
    show_reposts: bool = False,
    repeat_kinds: list[str] = Query([]),  # with show_reposts: which repeats to show (empty = all of REPEAT_KINDS)
    alert_roles_only: bool = False,
    tracked: Literal["any", "tracked", "untracked"] = "any",
    # The Feed sends true (2026-12-11, the user's request): a job you've applied to (tracker status past "saved")
    # leaves the feed, as on other job sites; More → "Show jobs I've applied to" brings them back.
    hide_applied: bool = False,
    # Jobs and employers the user removed from their feed stay out unless asked (My profile → Removed jobs).
    hide_removed: bool = True,
    pay_stated: bool = False,  # only jobs whose posting states pay
    min_pay: int | None = Query(None, ge=0, le=2_000_000),  # ... reaching at least this a year (top of the range)
    # Bounded: NaN, infinity or a 30-digit number used to fail converting to a time span or binding (500).
    since_hours: float | None = Query(None, ge=0, le=24 * 366 * 30),
    posted_within_hours: float | None = Query(None, ge=0, le=24 * 366 * 30),
    company_id: int | None = Query(None, ge=0, le=INT64_MAX),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0, le=1_000_000),
    fresh_counts: bool = False,  # instead of a page: how many matches were posted in the last 1, 6, 24 hours
):
    if q.strip() and not re.search(r"\w", q):
        # Only symbols ("*&^%"): nothing a title can match. The LIKE fallback scanned every job (17 s).
        return {"total": 0, "total_capped": False, "related_terms": [], "items": [], "fresh": {"1": 0, "6": 0, "24": 0} if fresh_counts else None}
    # Title search first: how many jobs it matches decides the query plan (below).
    related_terms: list[str] = []
    search_clause = None
    tiers: list = []  # a search's ranking groups, best first (see the paging below)
    tier_matches: list = []  # each tier's FTS match string (SQLite), to size it
    fts_first = False
    combined = None
    if q.strip():
        # related=true (the Feed's default) searches every related role except the ones the user
        # switched off (`skip`); related=false is "Exact title", plus any roles picked in `also`.
        # Ranking keeps exact-title matches first either way.
        related_terms = distinct_roles(expand_query(q)[1:], [q])
        skipped = {t.strip().lower() for t in skip}
        chosen = [t for t in related_terms if t not in skipped] if related else [t.strip().lower() for t in also if t.strip()]
        phrase, typed, related_match, combined = _title_search(q, chosen)
        search_clause = or_(typed, related_match) if related_match is not None else typed
        if combined is not None:
            # One FTS lookup for "typed or related", and for a search matching few jobs, start from its
            # matches (via ix_jobs_id_feed) instead of walking every open job: "react" 1.5 s -> 0.03 s.
            # A broad one ("software engineer", tens of thousands of titles) is faster the other way.
            search_clause = _fts("fts_all", combined)
            matches = _fts_count(session, combined, FTS_FIRST_MAX + 1)
            fts_first = matches <= FTS_FIRST_MAX
        # The exact phrase first ("Data Analyst II"), then every word in any order ("Analyst, Data"),
        # then related roles; each group in the chosen sort.
        # Each tier stands alone (it implies the search), so a narrow tier can be its own starting point.
        tiers = [phrase, and_(typed, ~phrase)] + ([and_(related_match, ~typed, ~phrase)] if related_match is not None else [])
        if combined is not None:
            # Each tier's full-text match (a superset of it), to pick the tier's plan: a rare exact phrase
            # ("backend engineer python") walked every open job looking for 50 of them (4-5 s).
            tier_matches = [fts_any_term([q]), f"({fts_all_words(q)}) OR ({fts_company(q)})", fts_any_term(chosen)]

    if fresh_counts:
        posted_within_hours = 24  # the strip's widest window; the 1 h and 6 h counts are taken inside it

    # A state or city with many jobs is walked in the sort index rather than looked up job by job (see in_place).
    # Counted, capped, from the covering index of job_locations: cheap.
    place_walk = False
    if (states or cities) and not fts_first:
        where = [JobLocation.country.in_(countries)] if countries else []
        where += [JobLocation.state.in_(states)] if states else []
        where += [JobLocation.city.in_(cities)] if cities else []
        sized = select(JobLocation.job_id).where(*where).limit(PLACE_WALK_MIN + 1).subquery()
        place_walk = session.scalar(select(func.count()).select_from(sized)) > PLACE_WALK_MIN

    # A broad search in a state or city: read its full-text matches once, already narrowed to the place, into a
    # temp table, and take the count and every tier's page from it. Otherwise the count and the related-roles tier
    # each read the whole match list ("tableau developer": data analyst/analytics/BI, 475k jobs across all time,
    # ~1 s each) and the place's job list: 4-6 s, against ~1.4 s from 59k CA matches (2026-12-15).
    narrowed = (combined is not None and not fts_first and bool(states or cities) and sort in NARROW_SORTS
                and not split_repeats_wanted(show_reposts, repeat_kinds) and session.bind.dialect.name == "sqlite")
    if narrowed:
        _narrow_matches(session, combined, countries, states, cities)
        fts_first = True  # the plan now starts from those few matches (status filters as "+jobs.col")
        if len(tiers) == 3:
            # Every narrowed match is the typed search or a related role, so the related tier is the rest: no
            # second read of its (broad) match list.
            tiers[2] = and_(~tiers[0], ~tiers[1])
    # A broad search sorted newest or posted looks among recent jobs first (see _recent_first): every "jobs.id IN
    # (MATCH)" builds its whole id list first, 856k ids for "engineer" (5 s), 461k for a pasted title's related roles.
    recent_first = (combined is not None and not fts_first and not narrowed and sort in WALK_INDEX and not show_reposts
                    and offset == 0 and session.bind.dialect.name == "sqlite")

    def build(fts_first: bool, with_search: bool = True, repeats_part: str = "", count: bool = False):
        """The filtered query. With fts_first, status filters are written so SQLite starts from the search's
        full-text matches instead of walking the open-jobs index (see FTS_FIRST_MAX)."""

        def flag(column: str, clause):
            """A status filter; written as "+jobs.col" when the plan starts from the search matches, so SQLite
            doesn't pick the open-jobs index for it instead."""
            return text(f"+jobs.{column}") if fts_first else clause

        stmt = select(Job)
        if status == "open":
            stmt = stmt.where(text("+jobs.closed_at IS NULL") if fts_first else Job.closed_at.is_(None))
        elif status == "closed":
            stmt = stmt.where(Job.closed_at.is_not(None))
        if repeats_part == "normal" or not show_reposts:
            stmt = stmt.where(flag("is_repost IS 0", Job.is_repost.is_(False)))
        elif repeats_part == "chosen":
            # "+jobs.id": walk the sort index and check each job against the events, never look the event's jobs up
            # by id (that reads each row past its description, where it_role is: 47 s for 170k reposts, 2026-11-19).
            stmt = stmt.where(Job.is_repost.is_(True), literal_column("+jobs.id").in_(
                select(JobEvent.job_id).where(JobEvent.kind.in_(shown_kinds))))
        elif split_repeats:
            stmt = stmt.where(or_(
                Job.is_repost.is_(False),
                literal_column("+jobs.id").in_(select(JobEvent.job_id).where(JobEvent.kind.in_(shown_kinds))),
            ))
        if hide_no_sponsor:
            stmt = stmt.where(flag("no_sponsor IS 0", Job.no_sponsor.is_(False)))
        if it_only:
            # IS NOT, so jobs not labelled yet (NULL) are shown. it_role is in every sort index: index-only.
            stmt = stmt.where(flag("it_role IS NOT 'other'", Job.it_role.is_distinct_from("other")))
        if alert_roles_only:
            stmt = stmt.where(Job.role_match.is_(True))  # someone's For you (all users' roles together)
            if mine is not None:
                stmt = stmt.where(mine)  # and this user's own roles
        if remote_only:
            stmt = stmt.where(Job.remote.is_(True))
        if hide_consultancies:
            # A lookup by id in the partial ix_jobs_staffing (open consultancy/staffing jobs), never the job row:
            # employer_kind sits past the description, so reading it per walked job took minutes.
            stmt = stmt.where(text(
                "NOT EXISTS (SELECT 1 FROM jobs staff INDEXED BY ix_jobs_staffing WHERE staff.employer_kind IN "
                "('consultancy', 'staffing') AND staff.closed_at IS NULL AND staff.id = jobs.id)")
                if is_sqlite else or_(Job.employer_kind.is_(None), Job.employer_kind == ""))
        if hide_flagged:
            stmt = stmt.where(Job.listing_flag.is_(None))
        if sort == "pay":
            # Highest pay: only jobs that state pay, walked in ix_jobs_by_pay (partial: "pay_year IS NOT NULL"
            # must be in the query for SQLite to use it), so a pay floor is a plain range of the same walk.
            stmt = stmt.where(Job.pay_year >= min_pay if min_pay else Job.pay_year.is_not(None))
        elif pay_stated or min_pay:
            # "+jobs.id": walk the sort index and check each job against the ids a range read of the partial
            # ix_jobs_pay_year gives (index-only); pay sits past the description, so reading it per row is slow.
            paid = select(Job.id).where(Job.pay_year >= min_pay if min_pay else Job.pay_year.is_not(None))
            stmt = stmt.where(literal_column("+jobs.id").in_(paid))
        if cap_exempt_only:
            # "+jobs.id": walk the sort index and check each job against the employers' ids (index-only on
            # ix_jobs_company_key), never look those jobs up by id (it reads each row past its description).
            keys = sorted(employer_signals.cap_exempt_keys(session))
            stmt = stmt.where(literal_column("+jobs.id").in_(select(Job.id).where(Job.company_key.in_(keys or [""]))))
        if sponsors_only:
            # "+jobs.h1b_filings" except when sorting by filings: as a plain range SQLite started from
            # ix_jobs_by_sponsor, read every sponsored open job and sorted them all by date (5 s warm,
            # 32 s while polls loaded the disk, 2026-11-11) instead of walking the sort index for one page.
            # For the capped count the order doesn't matter, so the plain range serves it (0.41 s -> 0.002 s).
            plain = sort == "sponsor" or (count and not fts_first)
            stmt = stmt.where(Job.h1b_filings > 0 if plain else text("+jobs.h1b_filings > 0"))
        if sponsor_likely in ("likely", "possible"):  # the same rules as sponsor_likelihood(), in SQL
            signs = [Job.sponsors_text.is_(True), Job.h1b_filings >= LIKELY_FILINGS]
            if sponsor_likely == "possible":
                signs += [Job.h1b_filings > 0, Job.everify == "yes"]
            stmt = stmt.where(Job.no_sponsor.is_not(True), or_(*signs))
        if everify_only:
            stmt = stmt.where(or_(Job.everify == "yes", Job.everify_text.is_(True)))
        if since_hours:
            stmt = stmt.where(Job.first_seen_at >= datetime.now(timezone.utc) - timedelta(hours=since_hours))
        if posted_within_hours:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=posted_within_hours)
            stmt = stmt.where(Job.listed_at >= cutoff)  # undated jobs can't qualify
        if company_id:
            stmt = stmt.where(Job.company_id == company_id)

        if narrowed and with_search:
            # The search and the place together, read once (see _narrow_matches).
            stmt = stmt.where(Job.id.in_(text("SELECT id FROM temp.search_ids")))
        elif search_clause is not None and with_search:
            stmt = stmt.where(search_clause)

        if (countries or states or cities) and not (narrowed and with_search):
            place = []
            if countries:
                place.append(JobLocation.country.in_(countries))
            if states:
                place.append(JobLocation.state.in_(states))
            if cities:
                place.append(JobLocation.city.in_(cities))
            # A state or city matches few jobs: look those up first (Boston: 15 s -> 0.5 s). A country matches
            # most, so check each job as the feed's index walks them, and stop after a page.
            # But a big state or city (California: ~150k jobs) is better walked: looking each job up by id reads
            # its row, and it_role sits past the description, so every lookup read the whole description
            # (state CA: 54 s, 2026-11-19). "+jobs.id" makes SQLite walk the sort index, index-only (0.2 s).
            job_id = literal_column("+jobs.id") if place_walk and not count else Job.id
            in_place = (job_id.in_(select(JobLocation.job_id).where(*place)) if states or cities
                        else exists().where(JobLocation.job_id == Job.id, *place))
            if include_unplaced_remote and not (states or cities):
                # "Remote" with no stated country: keep it, the country may still fit.
                unplaced_remote = and_(Job.remote.is_(True), ~exists().where(JobLocation.job_id == Job.id))
                stmt = stmt.where(or_(in_place, unplaced_remote))
            else:
                stmt = stmt.where(in_place)

        if exp_levels:
            stmt = stmt.where(Job.exp_level.in_(exp_levels))
        if max_years is not None:
            stmt = stmt.where(or_(Job.min_years <= max_years, Job.min_years.is_(None)))

        if hide_applied and user is not None:
            # "+jobs.id": the sort-index walk checks each job against the user's few applied ids (index-only).
            applied = select(Application.job_id).where(
                Application.user_id == user.id, Application.job_id.is_not(None), Application.status != "saved")
            stmt = stmt.where(literal_column("+jobs.id").not_in(applied))
        if hide_removed and user is not None:
            removed = select(HiddenJob.job_id).where(HiddenJob.user_id == user.id)
            stmt = stmt.where(literal_column("+jobs.id").not_in(removed))
            keys = _hidden_keys(session, user.id)
            if keys:  # every job of the employers they removed, from any source: ix_jobs_company_key, index-only
                stmt = stmt.where(literal_column("+jobs.id").not_in(select(Job.id).where(Job.company_key.in_(keys))))
            learned = _learned(session, user.id)
            if learned["states"]:  # states they chose to leave out: their jobs, except remote ones
                in_states = select(JobLocation.job_id).where(JobLocation.country == "United States",
                                                            JobLocation.state.in_(learned["states"]))
                stmt = stmt.where(or_(literal_column("+jobs.remote") == true(),
                                      literal_column("+jobs.id").not_in(in_states)))
            if learned["hide_senior"] and "senior" not in exp_levels:
                stmt = stmt.where(literal_column("+jobs.exp_level").is_distinct_from("senior"))
        if tracked != "any":
            mine_tracked = select(Application.job_id).where(Application.user_id == user.id, Application.job_id.is_not(None))
            if tracked == "tracked":  # the tracker's few jobs: an IN, not an EXISTS on every open job (5.6 s)
                stmt = stmt.where(Job.id.in_(mine_tracked))
            else:
                stmt = stmt.where(Job.id.not_in(mine_tracked))
        return stmt

    # "Show repeated jobs" with some kinds ticked is "not a repeat, or a repeat of a ticked kind". As one OR it
    # can't walk a sort index (no equality on is_repost), so it sorted every open job: 8 s. The page is taken
    # from the two parts instead, each walking the index, and merged (see repeats_page below).
    shown_kinds = [k for k in repeat_kinds if k in REPEAT_KINDS]
    split_repeats = show_reposts and bool(shown_kinds) and len(set(shown_kinds)) < len(REPEAT_KINDS)
    mine = _own_roles(session, user) if alert_roles_only else None
    own_match = _own_roles_match(session, user) if alert_roles_only and mine is not None else None
    stmt = build(fts_first)

    # Count and sort on IDs only, so SQLite answers from ix_jobs_feed without reading the wide rows
    # (descriptions), then load just the page's jobs. Selecting full rows made a search take ~6 s.
    ids = stmt.with_only_columns(Job.id)
    profile_version = None
    if sort == "match":
        profile = get_profile(session, user.id)
        profile_version = profile.version if profile and profile.resume_text else -1

    def with_match(q):
        """Best match first (unscored jobs last), for sort=match."""
        if profile_version is None:
            return q
        return q.outerjoin(JobMatch, and_(JobMatch.user_id == user.id, JobMatch.job_id == Job.id,
                                          JobMatch.profile_version == profile_version))

    ids = with_match(ids)
    if fresh_counts:
        # One scan, newest first, so the 1 h and 6 h counts are exact even when the day's count is capped.
        now = datetime.now(timezone.utc)
        newest = stmt.with_only_columns(Job.listed_at).order_by(Job.listed_at.desc()).limit(COUNT_CAP + 1).subquery()
        day, six, hour = session.execute(select(
            func.count(),
            func.coalesce(func.sum(case((newest.c.listed_at >= now - timedelta(hours=6), 1), else_=0)), 0),
            func.coalesce(func.sum(case((newest.c.listed_at >= now - timedelta(hours=1), 1), else_=0)), 0),
        )).one()
        return {"total": min(day, COUNT_CAP), "total_capped": day > COUNT_CAP, "related_terms": related_terms,
                "items": [], "fresh": {"1": min(hour, COUNT_CAP), "6": min(six, COUNT_CAP), "24": min(day, COUNT_CAP)}}
    # Counting every match of a broad query (800k open jobs) takes seconds, so stop at COUNT_CAP ("2,000+").
    # The count has its own plan when no search is typed: order doesn't matter to it, so a state or city is
    # counted from its job_locations ids checked in ix_jobs_id_feed (status filters as "+jobs.col"), and
    # "sponsors only" as a plain range of ix_jobs_by_sponsor. Walking the sort index for them read most of the
    # 2.4M open jobs' entries: Boston 0.39 -> 0.02 s, CA 0.33 -> 0.04 s, sponsors 0.41 -> 0.002 s (2026-12-13).
    # Without the Best-match score join: user_job_matches has one row per user and job, so the outer join can't change
    # the count, and dropping it lets the count stay on the jobs indexes (For you counted in 0.4-0.9 s, 2026-12-19).
    count_ids = stmt.with_only_columns(Job.id)
    if not q and sort != "match" and (place_walk or sponsors_only):
        count_ids = build(fts_first or place_walk, count=True).with_only_columns(Job.id)
    if tier_matches:
        # A search: count its full-text matches through ix_jobs_id_feed, never their rows (see db.indexed_by).
        count_ids = indexed_by(count_ids, "ix_jobs_id_feed")
    # The count doesn't depend on the sort: any broad full-text list (a search, or this user's own For-you roles) is
    # counted among recent jobs first, and more than COUNT_CAP there is the answer ("2,000+").
    count_match = combined if combined is not None else (own_match if isinstance(own_match, str) else None)
    if (count_match is not None and not fts_first and not narrowed and not tracked == "tracked"
            and session.bind.dialect.name == "sqlite"):
        total = _recent_first(session, count_ids, None, None, count_match)
    else:
        total = session.scalar(select(func.count()).select_from(count_ids.limit(COUNT_CAP + 1).subquery()))
    order = {
        "newest": (Job.first_seen_at.desc(), Job.id.desc()),
        # listed_at is set whenever the source gives a date; undated jobs (NULL) sort last in DESC order.
        "posted": (Job.listed_at.desc(), Job.id.desc()),
        "company": (Job.company_name, Job.first_seen_at.desc()),
        # Plain DESC so ix_jobs_by_sponsor can serve it; SQLite sorts NULL (no filings) last in DESC order.
        "sponsor": (Job.h1b_filings.desc(), Job.first_seen_at.desc()),
        "match": (case((_unseen(), 2), (_match_recent(), 0), else_=1), JobMatch.score.desc().nulls_last(),
                  Job.listed_at.desc(), Job.id.desc()),
        "pay": (Job.pay_year.desc(), Job.first_seen_at.desc()),
    }[sort]
    def by_id(stmt, from_matches: bool, walk: bool = False):
        """A page that starts from full-text matches reads its sort column from ix_jobs_id_feed, never the job rows
        (which sit past the description): "tableau developer" in CA spent 29 of 33 s on its related-roles tier's
        rows (2026-12-14). Only sorts that index covers; others keep SQLite's own plan.

        walk: a broad search (too many matches to start from) walks the newest/posted sort index and stops after a
        page. Left alone, SQLite looked every match up by rowid and read its row: "software engineer" 5-11 s, and
        with a hidden state 138 s (2026-12-15); walking, 0.7 s."""
        if from_matches and sort in ID_FEED_SORTS:
            return indexed_by(stmt, "ix_jobs_id_feed")
        if walk and sort in WALK_INDEX and not show_reposts:
            return indexed_by(stmt, WALK_INDEX[sort])
        return stmt

    if not tiers and profile_version is not None:
        # Best match: walk ix_job_matches_version_score from the top and check each job's filters, stopping
        # after a page. Sorting every matching job by a joined score took 12 s for "For you". Jobs listed in the
        # last MATCH_RECENT_DAYS come first, then older ones, each by score (2026-12-15: 37 of the user's top 50
        # were over 30 days old, 9 over a year; job sites rank recent postings first too). Jobs not scored yet
        # (only while the background scoring runs) follow, newest first.
        scored = (stmt.with_only_columns(Job.id)
                  .join(JobMatch, and_(JobMatch.user_id == user.id, JobMatch.job_id == Job.id,
                                       JobMatch.profile_version == profile_version))
                  .order_by(JobMatch.score.desc(), JobMatch.job_id.desc()))
        recent, unseen = _match_recent(), _unseen()
        parts = [scored.where(recent, ~unseen), scored.where(~recent, ~unseen), scored.where(unseen),
                 ids.where(JobMatch.job_id.is_(None)).order_by(Job.listed_at.desc(), Job.id.desc())]
        page_ids, skip = [], offset
        for part in parts:
            need = limit - len(page_ids)
            if need <= 0:
                break
            got = list(session.scalars(part.limit(need).offset(skip)))
            if got:
                page_ids += got
                skip = 0
            elif skip:
                # This part has at most `skip` jobs, all before the page: skip past them.
                skip -= session.scalar(select(func.count()).select_from(part.order_by(None).limit(skip).subquery()))
    elif not tiers and split_repeats and not fts_first:
        page_ids = repeats_page(session, [build(False, repeats_part=p).with_only_columns(Job.id) for p in ("normal", "chosen")],
                                order, sort, limit, offset)
    elif not tiers:
        page_ids = list(session.scalars(by_id(ids, fts_first, walk=bool(q and q.strip()) and not (states or cities))
                                        .order_by(*order).limit(limit).offset(offset)))
    else:
        # Ranked search: exact phrase, then every word, then related roles, each in the chosen sort. Ranking
        # every match before taking a page sorted tens of thousands of rows ("software engineer" 7-14 s), so
        # the page is filled tier by tier instead, each tier walking the sort index and stopping when full.
        page_ids, to_skip, wanted = [], offset, limit
        for i, tier in enumerate(tiers):
            tier_ids, from_matches = ids.where(tier), fts_first
            if tier_matches and not fts_first and tier_matches[i]:
                few = _fts_count(session, tier_matches[i], FTS_FIRST_MAX + 1) <= FTS_FIRST_MAX
                if few:  # start this tier from its own matches, like a narrow search
                    # Without the whole search's (broad) match set, so SQLite starts from this tier's few.
                    tier_ids = with_match(build(True, with_search=False).with_only_columns(Job.id)).where(tier)
                    from_matches = True
            if to_skip:
                counted = indexed_by(tier_ids, "ix_jobs_id_feed") if tier_matches else tier_ids
                in_tier = session.scalar(select(func.count()).select_from(counted.limit(to_skip).subquery()))
                if in_tier < to_skip:
                    to_skip -= in_tier
                    continue
            # With a state or city SQLite starts from the matches anyway (looking each up by rowid), never walking the
            # sort index: "tableau developer" in CA's related roles read their rows for 5 of 10 s.
            walked = by_id(tier_ids, from_matches or bool(states or cities), walk=True).order_by(*order)
            if recent_first and not from_matches and not to_skip:
                got = _recent_first(session, walked, Job.first_seen_at if sort == "newest" else Job.listed_at, wanted,
                                    combined)
            else:
                got = list(session.scalars(walked.limit(wanted).offset(to_skip)))
            page_ids += got
            wanted -= len(got)
            to_skip = 0
            if not wanted:
                break
    loaded = {
        j.id: j
        for j in session.scalars(
            select(Job).where(Job.id.in_(page_ids))
            # A list shows no descriptions; loading them read 50 multi-KB rows from disk per page.
            .options(selectinload(Job.company), selectinload(Job.places))
        )
    }
    tracked_apps = _applications_for(session, user, page_ids)
    kinds = _repeat_kinds(session, list(loaded.values()))
    # Saved scores only: jobs outside "For you" (searches, All jobs) may have none yet, and scoring them here meant
    # embedding up to 50 descriptions before the list could show (3-7 s). The Feed asks /api/matches for those.
    matches = stored_scores(session, [i for i in page_ids if i in loaded], user.id)
    signals = _page_signals(session, list(loaded.values()))
    items = [{**_job_out(loaded[i], kinds.get(i), tracked_apps.get(i)), "match": _match_brief(matches.get(i)),
              **signals.get(i, {})}
             for i in page_ids if i in loaded]
    return {"total": min(total, COUNT_CAP), "total_capped": total > COUNT_CAP, "related_terms": related_terms, "items": items}


@app.get("/api/jobs/{job_id}", response_model=JobDetailOut)
def get_job(job_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    data = _job_out(job, _repeat_kinds(session, [job]).get(job.id), _applications_for(session, user, [job.id]).get(job.id))
    data["description"] = job.description
    data["events"] = [{"kind": e.kind, "at": e.at, "detail": e.detail} for e in job.events]
    original = session.get(Job, job.repost_of_id) if job.repost_of_id else None
    data["repost_of"] = {
        "id": original.id, "title": original.title, "company": original.company_name or original.company.name,
        "url": original.url, "first_seen_at": original.first_seen_at, "closed_at": original.closed_at,
    } if original else None
    data["sponsor"] = _sponsor_info(session, job.company_name or job.company.name)
    data["h1b_roles"] = role_history(session, job.company_name or job.company.name, job.title)
    data.update(_page_signals(session, [job]).get(job.id, {}))
    data["freshness"] = employer_signals.freshness(session, job)
    try:
        data["pay_levels"] = _pay_level(session, job, education=bool(data.get("cap_exempt")), detail=True)
    except Exception:
        log.warning("Pay level failed for job %s", job.id, exc_info=True)
    data["everify_info"] = everify_lookup(session, job.company_name or job.company.name)
    data["uscis"] = uscis_lookup(session, job.company_name or job.company.name)
    data["hiring_posts_url"] = hiring_posts_url(job.company_name or job.company.name, job.title, job.first_seen_at)
    from app.models import VisaRead

    read = session.get(VisaRead, job.id)
    data["visa_ai"] = {**read.verdict, "model": read.model} if read and read.verdict else None
    full = ensure_scores(session, [job.id], user.id).get(job.id)
    data["match"] = full.detail if full else None
    hidden = session.get(HiddenJob, (user.id, job.id))
    by_employer = bool(job.company_key) and session.get(HiddenEmployer, (user.id, job.company_key)) is not None
    data["removed"] = {"reason": hidden.reason if hidden else "employer", "employer": by_employer} \
        if hidden or by_employer else None
    return data


def _sponsor_info(session: Session, company: str) -> dict | None:
    matches = sorted(sponsor_index(session).matches(company), key=lambda m: -m[1])
    if not matches:
        return None
    rows = {s.name_key: s for s in session.scalars(select(H1BSponsor).where(H1BSponsor.name_key.in_([k for k, _ in matches])))}
    biggest = rows.get(matches[0][0])
    return {
        "filings": sum(n for _, n in matches),
        "employers": [rows[k].name for k, _ in matches[:5] if k in rows],
        "top_titles": biggest.top_titles if biggest else [],
        "source": biggest.source if biggest else "",
    }


def _job_or_404(session: Session, job_id: int) -> Job:
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return job


def _job_url(job_id: int) -> str:
    with SessionLocal() as session:
        return _job_or_404(session, job_id).url


def _record_check(job_id: int, is_open: bool | None, why: str) -> dict:
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        job = _job_or_404(session, job_id)
        job.checked_at = now
        newly_closed = is_open is False and job.closed_at is None
        if newly_closed:
            liveness.close(session, job, why, now)
        try:
            session.commit()
        except OperationalError as e:
            # A long write elsewhere held the lock past the busy timeout (a 500 on opening a job, 2026-12-16):
            # the page check's answer still stands for the panel; the background liveness check saves it later.
            session.rollback()
            log.warning("verify %s: not saved (%s)", job_id, e)
            return {"open": is_open, "detail": why, "checked_at": now, "closed_at": None, "saved": False}
        if newly_closed:
            _jobs_cache.clear()  # cached pages still list it: the next feed request must not
        return {"open": is_open, "detail": why, "checked_at": now, "closed_at": job.closed_at}


# The job panel shows the apply-page check as it comes; a site slower than this answers "couldn't check" (12 s seen
# live, 2026-12-23) and the background liveness check tries again later.
VERIFY_TIMEOUT = 8
# httpx's timeout is per step (connect, each read) and per redirect hop, so a slow site answering in pieces held a
# Paycor apply-page check for 27.9 s (2026-12-27); the whole check now ends after this, "couldn't check" meanwhile.
VERIFY_DEADLINE = 10

@app.post("/api/jobs/{job_id}/verify")
async def verify_job(job_id: int):
    """Open the job's apply page now and close the job if it's gone (pipeline/liveness.py).

    The database work runs in worker threads: on the event loop, its commit waited for the write lock
    (up to the 120 s busy timeout while a poll saved) and froze every other request, the whole site with it.
    """
    url = await asyncio.to_thread(_job_url, job_id)
    async with public_client(timeout=VERIFY_TIMEOUT, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        try:
            is_open, why = await asyncio.wait_for(liveness.check(client, url), VERIFY_DEADLINE)
        except asyncio.TimeoutError:
            is_open, why = None, "the apply page took too long to answer"
    return await asyncio.to_thread(_record_check, job_id, is_open, why)


def _company_and_title(job_id: int) -> tuple[str, str]:
    with SessionLocal() as session:
        job = _job_or_404(session, job_id)
        return job.company_name or job.company.name, job.title


def _description_state(job_id: int) -> tuple[str, bool]:
    with SessionLocal() as session:
        job = _job_or_404(session, job_id)
        return job.url or "", len((job.description or "").strip()) >= MIN_DESCRIPTION_CHARS


def _save_description(job_id: int, text: str, pay: dict | None = None) -> dict:
    with SessionLocal() as session:
        job = _job_or_404(session, job_id)
        if pay and pay.get("pay_min") is not None and job.pay_source != "ats":
            job.pay_min, job.pay_max = pay["pay_min"], pay.get("pay_max")
            job.pay_period, job.pay_currency, job.pay_source = pay.get("pay_period"), pay.get("pay_currency"), "ats"
            job.pay_year = per_year(job.pay_min, job.pay_max, job.pay_period, job.pay_currency)
        if len(text.strip()) > len((job.description or "").strip()):
            job.description = text
            with session.no_autoflush:
                apply_flags(session, job, get_prefs(session))  # sponsorship, OPT, E-Verify, experience, pay
        session.commit()
        return {"description": job.description, "fetched": True}


@app.post("/api/jobs/{job_id}/describe")
async def describe_job(job_id: int):
    """Fetch a job's description from its source now, when it was saved without one (pipeline/describe.py).
    The Feed calls it on opening such a job; database work runs in threads (see verify_job)."""
    url, has_one = await asyncio.to_thread(_description_state, job_id)
    if has_one:
        return {"description": None, "fetched": False}
    async with public_client(timeout=20, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        pay: dict = {}
        text = await fetch_description(client, url, pay)
    if not text:
        return {"description": None, "fetched": False}
    return await asyncio.to_thread(_save_description, job_id, text, pay)


IT_FLAGS_PER_DAY = 20  # per ordinary user: "kept" shows a job to everyone, so one account can't relabel thousands


def _flags_today(session: Session, user_id: int) -> int:
    from app.models import Activity

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    return session.scalar(select(func.count()).select_from(Activity).where(
        Activity.user_id == user_id, Activity.kind == "it_role_flagged", Activity.at >= since)) or 0


@app.post("/api/jobs/{job_id}/it-role")
def mark_it_job(job_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """'This is an IT job': a person says a job hidden as non-IT is IT. It's shown again, never relabelled
    ("kept"), and logged (activity "it_role_flagged", with the title) so the rules in pipeline/tech_roles can learn
    from it."""
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "No such job")
    if not user.is_admin and _flags_today(session, user.id) >= IT_FLAGS_PER_DAY:
        raise HTTPException(429, f"You've marked {IT_FLAGS_PER_DAY} jobs as IT today. Thanks! Try again tomorrow.")
    before = job.it_role
    job.it_role = "kept"
    session.commit()
    record("it_role_flagged", user.id, f"job {job_id} ({before}): {job.title[:150]} | {(job.company_name or '')[:60]}")
    return {"id": job_id, "it_role": "kept"}


HUNTER_LOOKUPS_PER_DAY = 10  # per user (the admin: no limit); each spends the admin's Hunter.io credits


def _hunter_lookups_today(user_id: int) -> int:
    from app.models import Activity

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    with SessionLocal() as session:
        return session.scalar(select(func.count()).select_from(Activity).where(
            Activity.user_id == user_id, Activity.kind == "recruiter_lookup", Activity.at >= since)) or 0


@app.get("/api/jobs/{job_id}/recruiters")
async def job_recruiters(job_id: int, user: User = Depends(current_user)):
    """Search links for the job's recruiters."""
    return await _recruiters(job_id, False, False, user)


@app.post("/api/jobs/{job_id}/recruiters")
async def job_recruiters_lookup(job_id: int, refresh: bool = False, user: User = Depends(current_user)):
    """The same plus Hunter.io emails (spends credits, cached). A POST: as a GET, a link on another site could
    spend a logged-in person's lookups (the login cookie goes along with top-level links)."""
    return await _recruiters(job_id, True, refresh, user)


async def _recruiters(job_id: int, lookup: bool, refresh: bool, user: User) -> dict:
    company, title = await asyncio.to_thread(_company_and_title, job_id)  # off the event loop (see verify_job)
    hunter = None
    if lookup:  # a click on "Look up", rare: its cache reads and writes stay inline
        if not user.is_admin and await asyncio.to_thread(_hunter_lookups_today, user.id) >= HUNTER_LOOKUPS_PER_DAY:
            raise HTTPException(429, f"You've used today's {HUNTER_LOOKUPS_PER_DAY} recruiter email lookups. "
                                     "The search links above still work.")
        with SessionLocal() as session:
            hunter = await hunter_lookup(session, company, refresh)
        if hunter and not hunter.get("cached") and not hunter.get("error"):  # only real, paid lookups
            await asyncio.to_thread(record, "recruiter_lookup", user.id, company[:200])
    return {
        "company": company,
        "links": search_links(company, title),
        "hunter_configured": hunter_configured(),
        "hunter": hunter,
    }


FACETS_MAX_AGE = timedelta(minutes=30)
PLACE_COUNTS_EVERY = timedelta(minutes=20)
_facets: dict = {"at": None, "rows": []}
_facets_lock = threading.Lock()


def _refresh_place_counts_if_old() -> None:
    """After a fast poll: recount places in the background if the snapshot is PLACE_COUNTS_EVERY old. Recounting
    after every fast poll (every ~5 minutes) cost 5.4 s of the API process each time (2026-12-13), for counts a
    picker shows rounded to the job."""
    at = _facets["at"]
    if at is None or datetime.now(timezone.utc) - at >= PLACE_COUNTS_EVERY:
        _recount_places()


def _recount_places() -> None:
    """Recount in its own process on the server (see app.place_counts: counting here froze the site 4-6 s), in a
    thread where there is no database file (tests)."""
    if not place_counts.refresh_in_background():
        threading.Thread(target=_place_counts, kwargs={"force": True}, daemon=True).start()


def _load_place_file() -> None:
    """Take the counts the background process saved, when they are newer than the snapshot."""
    where = place_counts.path()
    if where is None:
        return
    try:
        mtime = where.stat().st_mtime
    except OSError:
        return
    if _facets.get("file_mtime") == mtime:
        return
    got = place_counts.load(where)
    if got is not None:
        _facets.update(rows=got[1], at=datetime.fromtimestamp(got[0], timezone.utc), file_mtime=got[0])


def _place_counts(force: bool = False) -> list[tuple]:
    """(country, state, city, open jobs) for every place, from a snapshot at most FACETS_MAX_AGE old.

    One grouped pass over the covering indexes (~3.5 s for 800k jobs) instead of a COUNT(DISTINCT) per
    request, which took 65 s and left the State and City pickers empty. Refreshed at startup and, in the
    background, after fast polls at most every PLACE_COUNTS_EVERY; a request finding it stale starts a background
    refresh and gets the previous snapshot at once. Only the very first request waits.
    """
    if not force:
        _load_place_file()
    at = _facets["at"]
    if at and not force:
        if datetime.now(timezone.utc) - at >= FACETS_MAX_AGE and not _facets_lock.locked():
            _recount_places()
        return _facets["rows"]
    if not _facets_lock.acquire(blocking=at is None):  # only wait when there's nothing to serve yet
        return _facets["rows"]
    try:
        if _facets["at"] is at:  # nobody refreshed it while we waited for the lock
            with SessionLocal() as session:
                _facets["rows"] = place_counts.compute(session)
            _facets["at"] = datetime.now(timezone.utc)
    finally:
        _facets_lock.release()
    return _facets["rows"]


@app.get("/api/matches")
def job_matches(ids: list[int] = Query([]), session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Match scores for jobs a list showed without one, scored now (at most 100): {job id: brief}. The Feed asks
    right after a page loads, so the jobs show at once and their scores fill in a moment later."""
    return {str(i): _match_brief(m) for i, m in ensure_scores(session, list(dict.fromkeys(ids))[:100], user.id).items()}


@app.get("/api/facets/locations")
def location_facets(country: str | None = None, state: str | None = None):
    """Countries, and the states/cities within a chosen country/state, with open-job counts.

    A job listing two cities counts once in each, and twice in their country.
    """
    countries: dict[str, int] = {}
    states: dict[str, int] = {}
    cities: dict[str, int] = {}
    for c, s, city, n in _place_counts():
        if c:
            countries[c] = countries.get(c, 0) + n
        if country and c == country:
            if s:
                states[s] = states.get(s, 0) + n
            if city and (not state or s == state):
                cities[city] = cities.get(city, 0) + n

    def ranked(counts: dict[str, int], limit: int | None = None) -> list[dict]:
        return [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]

    return {"countries": ranked(countries), "states": ranked(states), "cities": ranked(cities, 500)}


# ---------- application tracker ----------

def _application_out(a: Application) -> dict:
    data = {k: getattr(a, k) for k in ApplicationOut.model_fields if k not in ("job_closed", "job_closed_at")}
    data["job_closed"] = (a.job.closed_at is not None) if a.job else None
    data["job_closed_at"] = a.job.closed_at if a.job else None
    return data


def follow_up_after(status: str | None, current: date | None, now: datetime) -> date | None:
    """The follow-up date after a status change: a week out when an application becomes active (if none is set
    yet), none once it has ended (offer, rejected, withdrawn, ghosted) or is only saved."""
    if status in ACTIVE_STATUSES:
        return current or (now.astimezone(EASTERN).date() + timedelta(days=FOLLOW_UP_DAYS))
    return None


def _check_status(status: str | None) -> None:
    if status is not None and status not in APPLICATION_STATUSES:
        raise HTTPException(400, f"status must be one of {APPLICATION_STATUSES}")


@app.get("/api/applications", response_model=list[ApplicationOut])
def list_applications(session: Session = Depends(get_session), user: User = Depends(current_user)):
    apps = session.scalars(
        select(Application).where(Application.user_id == user.id).options(selectinload(Application.job))
        .order_by(func.coalesce(Application.applied_at, Application.created_at).desc())
    )
    return [_application_out(a) for a in apps]


@app.post("/api/applications", response_model=ApplicationOut, status_code=201)
def create_application(body: ApplicationIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    _check_status(body.status)
    now = datetime.now(timezone.utc)
    if body.job_id is not None:
        job = session.get(Job, body.job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        if session.scalar(select(Application).where(Application.user_id == user.id, Application.job_id == job.id)):
            raise HTTPException(409, "already tracking this job")
        app_ = Application(job=job, company=job.company_name or job.company.name, title=job.title, url=job.url,
                           location=job.location)
    else:
        if not (body.company and body.title):
            raise HTTPException(400, "company and title are required for a job added by hand")
        app_ = Application(company=body.company, title=body.title, url=body.url, location=body.location)
    app_.user_id = user.id
    app_.status, app_.notes, app_.contact = body.status, body.notes, body.contact
    app_.applied_at = now if body.status != "saved" else None
    app_.follow_up_on = follow_up_after(body.status, None, now)
    session.add(app_)
    session.commit()
    return _application_out(app_)


@app.patch("/api/applications/{app_id}", response_model=ApplicationOut)
def update_application(app_id: int, body: ApplicationPatch, session: Session = Depends(get_session),
                       user: User = Depends(current_user)):
    app_ = session.get(Application, app_id)
    if app_ is None or app_.user_id != user.id:
        raise HTTPException(404, "application not found")
    _check_status(body.status)
    # Status, notes and contact can't be null in the table: a null there means "leave as is".
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items()
               if v is not None or k in ("applied_at", "follow_up_on")}
    if changes.get("status") not in (None, "saved") and app_.applied_at is None and "applied_at" not in changes:
        changes["applied_at"] = datetime.now(timezone.utc)
    if "status" in changes and "follow_up_on" not in changes:
        changes["follow_up_on"] = follow_up_after(changes["status"], app_.follow_up_on, datetime.now(timezone.utc))
        if changes["status"] == "saved" and app_.reached_out_on:
            changes["follow_up_on"] = app_.follow_up_on  # still waiting on the person they messaged
    for k, v in changes.items():
        setattr(app_, k, v)
    session.commit()
    return _application_out(app_)


@app.delete("/api/applications/{app_id}", status_code=204)
def delete_application(app_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    app_ = session.get(Application, app_id)
    if app_ is None or app_.user_id != user.id:
        raise HTTPException(404, "application not found")
    session.delete(app_)
    session.commit()


# ---------- sources, prefs, status ----------

_open_counts: dict = {}  # "at" (monotonic seconds) and "counts" (company id -> open jobs)


def _open_jobs_per_company(session: Session) -> dict[int, int]:
    """Open jobs per source: counted at startup, then recounted in the background when 5 minutes old.

    Forced onto ix_jobs_company_described (company_id, described, closed_at), which covers it: left to
    itself SQLite took the open-jobs index, read company_id from every job's row and took 97 s, so the
    Sources page never loaded. With the covering index it's ~5 s cold and 0.2 s warm.
    """
    if _open_counts:
        if time.monotonic() - _open_counts["at"] >= 300 and _open_counts_lock.acquire(blocking=False):
            # Stale: answer with the old counts and recount in the background (5 s cold).
            threading.Thread(target=_recount_open_jobs, daemon=True).start()
        return _open_counts["counts"]
    return _count_open_jobs(session)


_open_counts_lock = threading.Lock()


def _recount_open_jobs() -> None:
    try:
        with SessionLocal() as session:
            _count_open_jobs(session)
    except Exception:
        log.warning("Counting open jobs per source failed", exc_info=True)
    finally:
        if _open_counts_lock.locked():
            _open_counts_lock.release()


def _count_open_jobs(session: Session) -> dict[int, int]:
    sql = ("SELECT company_id, count(*) FROM jobs INDEXED BY ix_jobs_company_described WHERE closed_at IS NULL GROUP BY company_id"
           if is_sqlite else "SELECT company_id, count(*) FROM jobs WHERE closed_at IS NULL GROUP BY company_id")
    _open_counts.update(at=time.monotonic(), counts=dict(session.execute(text(sql)).all()))
    return _open_counts["counts"]


@app.get("/api/companies", response_model=list[CompanyOut])
def list_companies(q: str = "", limit: int = Query(200, ge=1, le=50_000), session: Session = Depends(get_session)):
    """Sources with the most open jobs first; `q` filters by name, slug or ATS. All 25k sources at once was a
    4.7 MB answer and a table too long for the browser to draw quickly, so the Sources page asks for 200."""
    counts = _open_jobs_per_company(session)
    stmt = select(Company)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Company.name.ilike(like), Company.slug.ilike(like), Company.ats == q.strip().lower()))
    else:
        # Load only the sources that can make the page: every source with at least the limit-th biggest count
        # (ties included, so the name order among them stays right). Loading all ~50k sources to show 50 took
        # 1.7-2.8 s (2026-12-10). With fewer busy sources than the limit, everything is loaded as before.
        ranked = sorted(counts.values(), reverse=True)
        if len(ranked) >= limit and ranked[limit - 1] > 0:
            floor = ranked[limit - 1]
            stmt = stmt.where(Company.id.in_([cid for cid, n in counts.items() if n >= floor]))
    rows = sorted(session.scalars(stmt), key=lambda c: (-counts.get(c.id, 0), c.name.lower()))
    return [_company_out(c, counts.get(c.id, 0)) for c in rows[:limit]]


@app.post("/api/companies", response_model=CompanyOut, status_code=201)
def add_company(body: CompanyIn, session: Session = Depends(get_session), _: User = Depends(admin_user)):
    if body.ats not in ADAPTERS:
        raise HTTPException(400, f"ats must be one of {sorted(ADAPTERS)}")
    slug = body.slug.strip()
    if session.scalar(select(Company).where(Company.ats == body.ats, Company.slug == slug)):
        raise HTTPException(409, "company already added")
    company = Company(name=body.name.strip(), ats=body.ats, slug=slug)
    session.add(company)
    session.commit()
    return _company_out(company, 0)


@app.post("/api/companies/from-url")
async def add_company_from_url(body: CareersUrlIn, session: Session = Depends(get_session), _: User = Depends(admin_user)):
    """Detect the job board behind any careers URL (or a company's own careers page) and start tracking it."""
    url = body.url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        host = httpx.URL(url).host
    except (httpx.InvalidURL, ValueError):
        host = ""
    if not host or "." not in host:
        raise HTTPException(400, "That doesn't look like a web address.")
    async with public_client(timeout=20, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        try:
            found = await detect_from_page(client, url)
            if found is None:
                # No ATS behind it: read the page itself, if it lists jobs we can parse (sources/website.py).
                try:
                    if await ADAPTERS["website"].fetch(client, url):
                        found = ("website", url)
                except (httpx.HTTPError, ValueError):
                    pass
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:  # ValueError: a redirect to a junk address
            raise HTTPException(400, f"Couldn't open that page ({type(e).__name__}).")
    if found is None:
        raise HTTPException(
            404, "No job board or job listings found on that page. Try the page that lists the jobs, or a single job's link."
        )
    ats, slug = found
    existing = session.scalar(select(Company).where(Company.ats == ats, Company.slug == slug))
    if existing:
        return {"added": False, "company": _company_out(existing, _open_jobs_per_company(session).get(existing.id, 0))}
    name = body.name.strip() or _guess_name(url, slug)
    company = Company(name=name, ats=ats, slug=slug)
    session.add(company)
    session.commit()
    return {"added": True, "company": _company_out(company, 0)}


def _guess_name(url: str, slug: str) -> str:
    host = httpx.URL(url).host.removeprefix("www.").removeprefix("careers.").removeprefix("jobs.")
    base = host.split(".")[0] if host and not any(a in host for a in ("greenhouse", "lever", "ashby", "workday", "workable",
                                                                       "smartrecruiters", "icims", "oraclecloud", "eightfold"))        else slug.split("|")[0]
    return base.replace("-", " ").title()


@app.patch("/api/companies/{company_id}", response_model=CompanyOut)
def update_company(company_id: int, body: CompanyPatch, session: Session = Depends(get_session), _: User = Depends(admin_user)):
    company = session.get(Company, company_id)
    if company is None:
        raise HTTPException(404, "company not found")
    company.enabled = body.enabled
    session.commit()
    open_jobs = session.scalar(select(func.count()).where(Job.company_id == company_id, Job.closed_at.is_(None)))
    return _company_out(company, open_jobs)


@app.get("/api/prefs", response_model=PrefsModel)
def read_prefs(session: Session = Depends(get_session), user: User = Depends(current_user)):
    return get_prefs(session, user.id)


@app.put("/api/prefs", response_model=PrefsModel)
def write_prefs(body: PrefsModel, session: Session = Depends(get_session), user: User = Depends(current_user)):
    prefs = get_prefs(session, user.id)
    # Job.role_match follows everyone's roles together (prefs.get_prefs with no user): compare that view.
    before = get_prefs(session)
    old_include, old_exclude = list(before.include_keywords), list(before.exclude_keywords)
    changes = body.model_dump()
    changes.pop("email_alerts", None)  # alerts are switched on in alert settings, which checks the email first
    for k, v in changes.items():
        setattr(prefs, k, v)
    session.commit()
    after = get_prefs(session)
    include, exclude = list(after.include_keywords), list(after.exclude_keywords)
    if (include, exclude) != (old_include, old_exclude):
        # Adding or removing a role (the "Your roles" bar) only changes jobs whose title mentions it: recheck
        # just those, right now, so "For you" is up to date when this returns. A changed exclude list can
        # change any job: recheck all ~1.7M titles in the background (about a minute).
        added_or_removed = sorted(set(include) ^ set(old_include))
        changed = refresh_role_match_for(added_or_removed, include, exclude) if exclude == old_exclude else None
        if changed is None:
            threading.Thread(target=refresh_role_match, args=(include, exclude), daemon=True).start()
        _jobs_cache.clear()  # pages cached while the roles were being rechecked
        _status_counts.clear()
    return prefs


_suggestion_cache: dict[tuple, tuple[datetime, list[dict]]] = {}
SUGGESTION_CAP = 2_000


@app.get("/api/roles/suggestions")
def role_suggestions(roles: list[str] = Query([]), session: Session = Depends(get_session)):
    """Related roles to offer next to the user's own (search's role families), with open US jobs for each.

    The user adds the ones they want; nothing is added for them. Cached 10 minutes per role list.
    """
    picked = {r.strip().lower() for r in roles if r.strip()}
    key = tuple(sorted(picked))
    _load_suggestion_file()
    hit = _suggestion_cache.get(key)
    if hit:
        if (datetime.now(timezone.utc) - hit[0] >= timedelta(minutes=10) and key not in _suggestions_refreshing
                and not role_suggestions_file.refresh_in_background()):
            # Stale: answer now with the old counts and recount in the background (a recount takes ~20 s).
            _suggestions_refreshing.add(key)
            threading.Thread(target=_refresh_suggestions, args=(list(picked),), daemon=True).start()
        return hit[1]
    return _compute_suggestions(session, picked)


_suggestions_refreshing: set[tuple] = set()
_suggestion_file_time = 0.0


def _load_suggestion_file() -> None:
    """Take the counts the background process saved (app.role_suggestions) when the file is newer than ours."""
    global _suggestion_file_time
    where = role_suggestions_file.path()
    if where is None:
        return
    try:
        mtime = where.stat().st_mtime
    except OSError:
        return
    if mtime <= _suggestion_file_time:
        return
    got = role_suggestions_file.load(where)
    if got is None:
        return
    _suggestion_file_time = got[0]
    at = datetime.fromtimestamp(got[0], timezone.utc)
    for k, rows in got[1].items():
        _suggestion_cache[tuple(sorted(k.split("|")))] = (at, rows)


def _refresh_suggestions(roles: list[str]) -> None:
    key = tuple(sorted(roles))
    try:
        with SessionLocal() as session:
            _compute_suggestions(session, set(roles))
    except Exception:
        log.warning("Recounting role suggestions failed", exc_info=True)
    finally:
        _suggestions_refreshing.discard(key)


def _warm_suggestions() -> None:
    """Count the suggestions ahead of time (startup, after each fast poll) for every user's own role list: the
    Roles bar asks with the person's own roles, so warming only everyone's roles combined left each person's
    first load after a restart counting from scratch (10-11 s, 2026-12-15). On the server the counting runs in its
    own process (app.role_suggestions: in an API thread it shared the GIL with every request)."""
    if role_suggestions_file.refresh_in_background():
        return
    from app.models import UserPrefs

    with SessionLocal() as s:
        lists = {tuple(sorted({r.strip().lower() for r in (p or []) if r.strip()}))
                 for p in s.scalars(select(UserPrefs.include_keywords))}
    for roles in sorted(lists, key=len):
        if roles and roles not in _suggestions_refreshing:
            _suggestions_refreshing.add(roles)
            _refresh_suggestions(list(roles))


def _compute_suggestions(session: Session, picked: set[str]) -> list[dict]:
    key = tuple(sorted(picked))
    candidates = distinct_roles([t for r in picked for t in expand_query(r)[1:]], list(picked))
    suggestions = []
    for term in list(dict.fromkeys(candidates))[:40]:
        match = fts_any_term([term]) if is_sqlite else None
        if not match:
            continue
        # Starts from the term's full-text matches (ix_jobs_id_feed) and stops at SUGGESTION_CAP ("2k+"):
        # 40 exact counts over the open-jobs index took 25 s.
        ids = (select(Job.id).where(text("+jobs.closed_at IS NULL"), text("+jobs.is_repost IS 0"),
                                    text("+jobs.it_role IS NOT 'other'"), _fts("fts_s", match),
                                    exists().where(JobLocation.job_id == Job.id, JobLocation.country == "United States"))
               .limit(SUGGESTION_CAP + 1))
        n = session.scalar(select(func.count()).select_from(ids.subquery())) or 0
        if n:
            suggestions.append({"role": term, "open_jobs": n})
    suggestions.sort(key=lambda s: -s["open_jobs"])
    _suggestion_cache[key] = (datetime.now(timezone.utc), suggestions)
    return suggestions


class ResumeIn(BaseModel):
    filename: str = Field(max_length=300)
    data_base64: str = Field(max_length=7_000_000)  # the file's bytes (PDF, .docx or .txt), base64; 5 MB at most


class ProfileIn(BaseModel):
    # Bounded like the form (years 0-60, short labels): an infinite or NaN years value was saved and then broke
    # every later answer ("Out of range float values are not JSON compliant").
    skills: list[str] | None = Field(None, max_length=500)
    years: float | None = Field(None, ge=0, le=60)
    degree: str | None = Field(None, max_length=20)
    target_roles: list[str] | None = Field(None, max_length=100)
    needs_sponsorship: bool | None = None
    visa_status: str | None = Field(None, max_length=30)
    opt_end: date | None = None
    locations: list[str] | None = Field(None, max_length=100)


_PROFILE_NULLABLE = ("years", "opt_end")  # null clears these; for the rest null means "leave as is"


_SITUATION = ("needs_sponsorship", "visa_status", "opt_end", "locations")  # profile fields that need no resume


def _my_scoring(user: User) -> dict:
    """The scoring process's progress, only while it works on this user (it went to every account: an account with
    no resume saw another user's "scored 9088 of 29188"; walkthrough 2026-12-13)."""
    st = scoring.status() or {}
    return st if st.get("user_id") in (None, user.id) else {"running": False}


def _profile_out(session: Session, profile: UserProfile | None, user: User) -> dict:
    prefs = get_prefs(session, user.id)
    if not profile or not profile.resume_text:
        situation = {k: getattr(profile, k, None) for k in _SITUATION} if profile else {}
        return {"has_resume": False, "scoring": _my_scoring(user), "your_roles": prefs.include_keywords,
                "vocabulary": list(matching.SKILLS), **situation}
    roles = {r.lower() for r in prefs.include_keywords}
    return {
        "has_resume": True, "filename": profile.filename, "uploaded_at": profile.uploaded_at,
        "skills": profile.skills, "years": profile.years, "degree": profile.degree,
        "target_roles": profile.target_roles, "needs_sponsorship": profile.needs_sponsorship,
        "visa_status": profile.visa_status, "opt_end": profile.opt_end, "locations": profile.locations,
        "suggested_roles": [r for r in profile.target_roles if r.lower() not in roles],
        "your_roles": prefs.include_keywords, "resume_preview": profile.resume_text[:1500],
        "scoring": _my_scoring(user), "version": profile.version, "vocabulary": list(matching.SKILLS),
        "text_warning": matching.spacing_warning(profile.resume_text),  # words run together in the file
        "scored": session.scalar(select(func.count()).select_from(JobMatch).where(
            JobMatch.user_id == user.id, JobMatch.profile_version == profile.version)),
    }


@app.get("/api/profile")
def read_profile(request: Request, session: Session = Depends(get_session), user: User = Depends(current_user)):
    from app.auth import viewing_as

    out = _profile_out(session, get_profile(session, user.id), user)
    if viewing_as(request) and "resume_preview" in out:
        out["resume_preview"] = ""  # the admin viewing as the user never sees the resume text
        out["viewing_as"] = True
    return out


@app.post("/api/profile/resume")
def upload_resume(body: ResumeIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Read a resume, extract its skills, years, degree and roles, embed it, and rescore the feed."""
    try:
        data = base64.b64decode(body.data_base64, validate=True)
    except ValueError:
        raise HTTPException(400, "The file couldn't be read.")
    if len(data) > 5_000_000:
        raise HTTPException(400, "The file is over 5 MB.")
    try:
        text_ = matching.respace(matching.resume_text(body.filename, data))  # some PDFs run words together
    except Exception:
        raise HTTPException(400, "The file couldn't be read. Try a PDF, a .docx or plain text.")
    if len(text_.strip()) < 200:
        raise HTTPException(400, "Very little text came out of that file (a scanned image?). Try another PDF or paste the text as a .txt file.")
    profile = get_profile(session, user.id) or UserProfile(user_id=user.id, version=0)
    session.add(profile)
    profile.filename = body.filename[:300]
    profile.uploaded_at = datetime.now(timezone.utc)
    profile.resume_text = text_
    profile.resume_file = data
    profile.skills = matching.extract_skills(text_)
    profile.years = matching.resume_years(text_)
    profile.degree = matching.resume_degree(text_)
    profile.target_roles = matching.resume_roles(text_)
    profile.vector = matching.embed([matching.resume_for_embedding(text_)])[0].tobytes()
    profile.version = (profile.version or 0) + 1
    session.commit()
    record("resume_uploaded", user.id, f"{body.filename[-80:]} ({len(data) // 1024} KB, {len(profile.skills)} skills)")
    scoring.refresh_in_background()
    return _profile_out(session, profile, user)


@app.put("/api/profile")
def update_profile(body: ProfileIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Correct what was read from the resume, or set visa status and places; the feed is rescored."""
    profile = get_profile(session, user.id)
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None or k in _PROFILE_NULLABLE}
    if not profile or not profile.resume_text:
        # Visa status, sponsorship need, OPT end and places don't need a resume (a student may have none yet);
        # what's read from a resume does.
        if set(changes) - set(_SITUATION):
            raise HTTPException(400, "Upload a resume first.")
        if not profile:
            profile = UserProfile(user_id=user.id, version=0)
            session.add(profile)
    for field, value in changes.items():
        setattr(profile, field, value)
    profile.version += 1
    session.commit()
    scoring.refresh_in_background()
    return _profile_out(session, profile, user)


@app.delete("/api/profile/resume")
def delete_resume(session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Remove the resume and everything read from it (the scores go with it)."""
    profile = get_profile(session, user.id)
    if profile:
        profile.resume_text, profile.filename, profile.vector, profile.resume_file = "", "", None, None
        profile.skills, profile.target_roles, profile.years, profile.degree = [], [], None, ""
        profile.resume_structured, profile.structured_hash = None, ""
        profile.version += 1
        session.execute(text("DELETE FROM user_job_matches WHERE user_id = :u"), {"u": user.id})
        session.execute(text("DELETE FROM resume_tailorings WHERE user_id = :u"), {"u": user.id})
        session.execute(text("DELETE FROM outreach_drafts WHERE user_id = :u"), {"u": user.id})
        # Prepared cover letters and answers came from the resume; the queue itself stays
        session.execute(text("UPDATE apply_picks SET prepared = NULL, status = 'new' WHERE user_id = :u AND status IN ('ready', 'failed')"), {"u": user.id})
        session.commit()
        record("resume_deleted", user.id)
    return _profile_out(session, profile, user)


# ---------- alerts ----------

def _alert_settings_out(user: User, prefs) -> dict:
    return {
        "email": user.email, "email_verified": user.email_verified_at is not None, "email_mode": email_mode(),
        "email_alerts": prefs.email_alerts, "alert_frequency": prefs.alert_frequency or "instant",
        "alert_min_score": prefs.alert_min_score, "alert_min_pay": prefs.alert_min_pay,
        "alert_daily_cap": prefs.alert_daily_cap or 10,
        "hide_no_sponsor": prefs.hide_no_sponsor, "exclude_senior": prefs.exclude_senior,
        "tracker_reminders": prefs.tracker_reminders is not False,
        "weekly_digest": prefs.weekly_digest is not False,
        "roles": prefs.include_keywords, "last_alert_at": prefs.last_alert_at,
    }


@app.get("/api/alerts/settings")
def read_alert_settings(session: Session = Depends(get_session), user: User = Depends(current_user)):
    return _alert_settings_out(user, get_prefs(session, user.id))


@app.put("/api/alerts/settings")
def write_alert_settings(body: AlertSettingsIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    """Alert settings. Switching alerts on needs a confirmed email; it starts from now (no backlog) and sends a
    confirmation email saying what the user will get."""
    from app.notify.email import send_alerts_on

    prefs = get_prefs(session, user.id)
    changes = body.model_dump(exclude_unset=True)
    switching_on = changes.get("email_alerts") is True and not prefs.email_alerts
    if switching_on and user.email_verified_at is None:
        raise HTTPException(400, "Confirm your email address first: we sent you a link when you signed up.")
    for k in ("alert_min_score", "alert_min_pay"):
        if k in changes and changes[k] == 0:
            changes[k] = None
    for k, v in changes.items():
        if v is not None or k in ("alert_min_score", "alert_min_pay"):
            setattr(prefs, k, v)
    if switching_on:
        prefs.alert_watermark = datetime.now(timezone.utc)
        prefs.last_alert_at = None
    switching_off = changes.get("email_alerts") is False
    session.commit()
    if switching_on:
        record("alerts_on", user.id, f"{prefs.alert_frequency}, cap {prefs.alert_daily_cap}"
               + (f", min match {prefs.alert_min_score}" if prefs.alert_min_score else ""))
    elif switching_off:
        record("alerts_off", user.id, "in My profile")
    out = _alert_settings_out(user, prefs)
    if switching_on:
        out["confirmation_sent"] = send_alerts_on(user, prefs)
    return out


@app.get("/api/alerts/preview", response_class=Response)
def preview_alert(session: Session = Depends(get_session), user: User = Depends(current_user)):
    """The alert email this user would get now, built from their matching jobs of the last 24 hours (HTML)."""
    from app.notify.email import build_alert
    from app.pipeline.alerts import jobs_for

    prefs = get_prefs(session, user.id)
    now = datetime.now(timezone.utc)
    real = prefs.alert_watermark
    prefs.alert_watermark = now - timedelta(hours=24)  # just for this preview; not saved
    jobs = jobs_for(session, user, prefs, now)[:12]
    prefs.alert_watermark = real
    session.expire(prefs)
    if not jobs:
        return Response("<p style='font-family:sans-serif'>No new matching jobs in the last 24 hours to preview.</p>",
                        media_type="text/html")
    matches = {i: _match_brief(m) for i, m in ensure_scores(session, [j.id for j in jobs], user.id).items()}
    return Response(build_alert(user, jobs, matches, now)[2], media_type="text/html")


@app.post("/api/alerts/test")
def test_alert_email(user: User = Depends(current_user)):
    """Send a test email to the user's own address, so they can confirm email reaches their inbox."""
    sent, detail = send_test(user.email)
    return {"sent": sent, "detail": detail, "mode": email_mode()}


@app.post("/api/poll")
def trigger_poll(_: User = Depends(admin_user)):
    # "Check now" refreshes the fast lane; the slow lane keeps its own schedule.
    if settings.poll_workers and settings.scheduler_enabled:
        from app import lanes

        lanes.request_poll("fast")  # the fast worker starts it within a few seconds
    else:
        threading.Thread(target=run_poll, args=["fast"], daemon=True).start()
    return {"started": True}


_status_counts: dict = {}  # "at" (monotonic seconds) and the counts


_counts_lock = threading.Lock()


def _recount(session: Session) -> None:
    day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
    fresh = dict(
        at=time.monotonic(),
        companies=session.scalar(select(func.count()).select_from(Company)),
        open_jobs=session.scalar(select(func.count()).where(Job.closed_at.is_(None), Job.is_repost.is_(False))),
        new_last_24h=session.scalar(
            select(func.count()).where(Job.baseline.is_(False), Job.is_repost.is_(False), Job.first_seen_at >= day_ago)
        ),
        h1b_sponsors=session.scalar(select(func.count()).select_from(H1BSponsor)),
    )
    _status_counts.update(fresh)


def _recount_in_background() -> None:
    try:
        with SessionLocal() as s:
            _recount(s)
    except Exception:
        log.warning("status recount failed", exc_info=True)
    finally:
        _counts_lock.release()


def _counts(session: Session) -> dict:
    """The header's totals, recounted at most once a minute. Counting 1.8M jobs took over 10 s while polls
    loaded the disk (2026-11-10), and the header asks every 10 s: so the last counts are served at once and
    recounted in the background. Only the very first request (nothing counted yet) waits."""
    if not _status_counts:
        with _counts_lock:
            if not _status_counts:
                _recount(session)
        return _status_counts
    if time.monotonic() - _status_counts["at"] >= 60 and _counts_lock.acquire(blocking=False):
        threading.Thread(target=_recount_in_background, daemon=True).start()
    return _status_counts


@app.get("/api/status")
def status(request: Request, session: Session = Depends(get_session)):
    from app.auth import user_from_request

    counts = _counts(session)
    user = user_from_request(request, session)
    return {
        "polling": _lane_busy("fast"),
        "slow_polling": _lane_busy("slow"),
        "poll_minutes": settings.poll_minutes,
        "last_poll": _last_poll.get("fast"),
        "last_slow_poll": _last_poll.get("slow"),
        "email_configured": email_configured(),
        "email_mode": email_mode(),  # "off", "test" (local test server, nothing delivered) or "on"
        "hunter_configured": hunter_configured(),
        "adzuna_configured": "adzuna" in ADAPTERS and ADAPTERS["adzuna"].is_configured(),
        "companies": counts["companies"],
        "open_jobs": counts["open_jobs"],
        "new_last_24h": counts["new_last_24h"],
        "tracked": session.scalar(select(func.count()).select_from(Application).where(Application.user_id == user.id)) if user else 0,
        "h1b_sponsors": counts["h1b_sponsors"],
        "jsearch_configured": ADAPTERS["jsearch"].is_configured() if "jsearch" in ADAPTERS else False,
        "discovery": {"running": _lane_busy("discovery"), **_discovery_status()},
    }


def _discovery_status() -> dict:
    from app.pipeline import autodiscover

    s = autodiscover.status()
    return {k: s.get(k) for k in ("last_run", "total_added", "total_looked_for")}
