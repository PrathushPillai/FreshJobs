"""Is a job still open? Opens its apply page the way a person would, and closes the job if it's gone.

Jobs from a company board that polls fine close on their own (missing from the listing twice). These
don't: jobs from aggregators (Google Jobs, Adzuna, HN, The Muse...) only age out after `stale_days`, and
jobs from a board whose fetches keep failing are never re-listed or closed. So every fast poll checks up
to `verify_per_poll` of them (the freshest first, the ones the feed shows on top), each at most once a
day, and the job page checks its job when it's opened (POST /api/jobs/{id}/verify).

A page counts as closed on HTTP 404/410, a redirect to an error page (Greenhouse sends closed jobs to
`?error=true`), or a "no longer accepting applications" kind of message. Anything else that isn't a
clear answer (403 from bot protection, timeouts) leaves the job as it is. Workday job pages are
rendered client-side, so their JSON API is asked instead. LinkedIn, Indeed and Glassdoor pages
(some Google Jobs apply links) are never fetched: collecting from them is against their terms.
"""

import asyncio
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from app.models import Company, Job, JobEvent
from app.sources import ADAPTERS

CHECK_EVERY = timedelta(hours=24)
CONCURRENCY = 8
_SKIP_HOSTS = ("linkedin.com", "indeed.com", "glassdoor.com")
_CLOSED = re.compile(
    r"no longer (accepting applications|available|open|active|being accepted|posted)|"
    r"(job|position|posting|vacancy|requisition|role|opening)\s+(has|have)\s+(been\s+)?(expired|closed|filled|removed)|"
    r"(this|the) (job|position|posting|opportunity|role) (is|has been) (closed|filled|no longer)|"
    r"job (posting )?(was )?not found|position (is )?(now )?closed|applications (are|have) (now )?closed|"
    r"job you('re| are) trying to (view|find|apply)",
    re.I,
)
# Words just before a match that make it part of an open posting's own text: "review continues until the position
# is filled", "applicants will be notified that the position has been filled" (JazzHR descriptions, 2026-12-13).
_OPEN_CONTEXT = re.compile(r"(until|once|when|that|after|if|before|unless)\s+$", re.I)
_LOCALE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")
_HIDDEN = re.compile(r"<(script|style|noscript|template)\b.*?</\1\s*>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")


def visible_text(html: str) -> str:
    """The page's text without scripts, styles and tags. Many job sites ship every message they might show
    as data in a script ("Sorry, this role does not exist or is no longer available"), so matching the raw
    HTML closed open jobs: every Apple job opened in the UI was marked closed."""
    return _TAG.sub(" ", _HIDDEN.sub(" ", html))


def _workday_api(url: str) -> str | None:
    """A Workday job page's JSON endpoint: {host}/wday/cxs/{tenant}/{site}/job/..."""
    p = urlparse(url)
    m = re.match(r"^([a-z0-9-]+)\.(?:wd\d+\.)?myworkdayjobs\.com$", p.hostname or "")
    parts = [x for x in p.path.split("/") if x and not _LOCALE.match(x)]
    if not m or "job" not in parts or parts.index("job") == 0:
        return None
    site, rest = parts[0], parts[parts.index("job") :]
    return f"{p.scheme}://{p.hostname}/wday/cxs/{m.group(1)}/{site}/" + "/".join(rest)


async def check(client: httpx.AsyncClient, url: str) -> tuple[bool | None, str]:
    """(True if still open / False if closed / None if unclear, why)."""
    host = (urlparse(url).hostname or "").lower()
    if not url.startswith("http") or any(host == h or host.endswith("." + h) for h in _SKIP_HOSTS):
        return None, "not checked"
    api = _workday_api(url)
    try:
        if api:
            r = await client.get(api, headers={"Accept": "application/json"})
            if r.status_code in (404, 410):
                return False, f"taken down (HTTP {r.status_code})"
            return (True, "open") if r.status_code == 200 else (None, f"HTTP {r.status_code}")
        r = await client.get(url)
    except httpx.HTTPError as e:
        return None, type(e).__name__
    if r.status_code in (404, 410):
        return False, f"apply page is gone (HTTP {r.status_code})"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    if "error=true" in str(r.url):
        return False, "apply page redirects to an error"
    html = r.text[:600_000]
    if account_gone(html):
        return False, "taken down (the employer's job board account is no longer active)"
    if _posting_data(html):
        # The page still carries the posting as data (JSON-LD JobPosting, Phenom's jobDetail): open. Phrases are
        # only a fallback: matched in descriptions, "job you are looking for" and "until the position is filled"
        # closed ~1,300 open jobs in 6 days (JazzHR, Jibe, Phenom's static "job expired" block), 2026-12-13.
        return True, "open"
    text_ = visible_text(html)
    for m in _CLOSED.finditer(text_):
        if not _OPEN_CONTEXT.search(text_[max(0, m.start() - 12):m.start()]):
            return False, f'apply page says "{m.group(0)}"'
    return True, "open"


# JazzHR answers 200 with this page for every job of an account that left it (2026-12-24: most open IT JazzHR jobs
# whose page gave no description), so it counts as gone, like a 404, for the sweep too.
_ACCOUNT_GONE = re.compile(r"<title>\s*JazzHR - Inactive Career Page\s*</title>", re.I)


def account_gone(html: str) -> bool:
    return bool(_ACCOUNT_GONE.search(html[:5000]))


def _posting_data(html: str) -> bool:
    from app.sources import phenom
    from app.sources.http_util import json_ld_job

    ld = json_ld_job(html)
    if ld.get("title"):
        return True
    if "phApp.ddo" in html:
        ddo = phenom.ddo(html)
        detail = (ddo.get("jobDetail") if isinstance(ddo, dict) else None) or {}
        detail = detail if isinstance(detail, dict) else {}
        data = detail.get("data") if isinstance(detail.get("data"), dict) else {}
        job = data.get("job") if isinstance(data.get("job"), dict) else {}
        return detail.get("status") == 200 and bool(job.get("title"))
    return False


# The only answers a sweep (and a source whose listing keeps gone jobs) acts on: the page itself is gone.
GONE = ("apply page is gone", "taken down")


def close(session: Session, job: Job, why: str, now: datetime) -> None:
    job.closed_at = now
    session.add(JobEvent(job=job, kind="closed", at=now, detail=why))


# Job id -> when this process last checked it, so picking the next jobs doesn't re-read the rows just checked.
_checked: dict[int, datetime] = {}
# A platform that is down for everyone (iCIMS answered 504 after 10 s to every page from 2026-12-17) made each fast
# poll spend ~8 minutes on 150 checks that could only fail. After OUTAGE_AFTER unclear answers in a row of the
# outage kind (5xx, 429, timeouts, connection errors) a platform is left out of the checks for OUTAGE_MINUTES.
OUTAGE_AFTER = 3
OUTAGE_MINUTES = 30
VERIFY_SECONDS = 120  # the whole step: checks not started by then wait for the next poll
_OUTAGE_WHY = re.compile(r"^(HTTP (5\d\d|429)|\w*(Timeout|ConnectError|RemoteProtocolError|ReadError)\w*)$")
_outage: dict[str, float] = {}  # ats -> time.monotonic() until which its jobs aren't checked


def _in_outage(ats: str | None) -> bool:
    until = _outage.get(ats or "")
    return until is not None and until > time.monotonic()
_CHUNK = 500


def _chunks(ids: list[int]):
    for i in range(0, len(ids), _CHUNK):
        yield ids[i : i + _CHUNK]


def due_jobs(session: Session, limit: int, now: datetime) -> list[Job]:
    """The `limit` newest open jobs that can't close on their own and weren't checked in the last day.

    The old query walked every open job by date (ix_jobs_by_listed_v2) and read each one's row to see its
    source and checked_at: 100-460 s per fast poll on the cloud server (2026-11-13), growing through the day as
    the newest candidates got checked. Now the candidates' ids come first, index-only from their sources
    (ix_jobs_company_sync; ~140k, JazzHR alone 108k), then the date index is walked newest first reading ids
    only, and rows are read just for candidates this process hasn't checked today, stopping at `limit`.
    (Looking up each candidate's date by id instead was random reads: over 10 minutes on the server.)"""
    aggregators = [ats for ats, a in ADAPTERS.items() if a.aggregator]
    stale_source = or_(Company.last_ok_at.is_(None), Company.last_ok_at < now - CHECK_EVERY)
    resting = [a for a in list(_outage) if _in_outage(a)]
    company_ids = list(session.scalars(select(Company.id).where(
        or_(Company.ats.in_(aggregators), stale_source), Company.ats.not_in(resting or [""]))))
    since = now - CHECK_EVERY
    for k in [k for k, at in _checked.items() if at < since]:
        del _checked[k]
    # Raw SQL: SQLAlchemy's with_hint() renders nothing on SQLite. Left alone, SQLite answered the first query
    # from ix_jobs_by_sponsor, reading every open job's row.
    hint = (lambda ix: f"INDEXED BY {ix} ") if session.get_bind().dialect.name == "sqlite" else (lambda ix: "")
    candidates: set[int] = set()
    for chunk in _chunks(company_ids):
        candidates.update(i for (i,) in session.execute(text(
            f"SELECT id FROM jobs {hint('ix_jobs_company_sync')}WHERE closed_at IS NULL AND company_id IN "
            f"({','.join(str(int(c)) for c in chunk)})")))
    candidates.difference_update(_checked)
    if not candidates:
        return []
    walk = text(f"SELECT id FROM jobs {hint('ix_jobs_by_listed_v2')}WHERE closed_at IS NULL AND is_repost = :no "
                "ORDER BY listed_at DESC").bindparams(no=False)
    jobs: list[Job] = []
    pending: list[int] = []

    def take(ids: list[int]) -> bool:
        rows = {j.id: j for j in session.scalars(select(Job).where(Job.id.in_(ids)))}
        for i in ids:
            j = rows.get(i)
            if j is None or not j.us_eligible:
                continue
            if j.checked_at and j.checked_at >= since:
                _checked[i] = j.checked_at  # checked by another process (the job panel's verify)
                continue
            jobs.append(j)
            if len(jobs) >= limit:
                return True
        return False

    for part in session.execute(walk.execution_options(yield_per=5000)).scalars().partitions():
        pending += [i for i in part if i in candidates]
        while len(pending) >= limit:
            if take(pending[:limit]):
                return jobs
            pending = pending[limit:]
    if pending:
        take(pending)
    return jobs


async def verify_due(session: Session, client: httpx.AsyncClient, limit: int, now: datetime) -> int:
    """Check up to `limit` jobs that can't close on their own; returns how many were closed."""
    if limit <= 0:
        return 0
    jobs = due_jobs(session, limit, now)
    if not jobs:
        return 0
    ats_of = dict(session.execute(select(Company.id, Company.ats).where(
        Company.id.in_({j.company_id for j in jobs}))).all())
    sem = asyncio.Semaphore(CONCURRENCY)
    deadline = time.monotonic() + VERIFY_SECONDS
    streak: dict[str, int] = {}

    async def one(job: Job):
        async with sem:
            ats = ats_of.get(job.company_id) or ""
            if _in_outage(ats) or time.monotonic() > deadline:
                return job, None  # not checked: stays due
            result = await check(client, job.url)
            if result[0] is None and _OUTAGE_WHY.match(result[1]):
                streak[ats] = streak.get(ats, 0) + 1
                if streak[ats] >= OUTAGE_AFTER:
                    _outage[ats] = time.monotonic() + OUTAGE_MINUTES * 60
            else:
                streak[ats] = 0
            return job, result

    closed = 0
    for job, result in await asyncio.gather(*(one(j) for j in jobs)):
        if result is None:
            continue
        is_open, why = result
        job.checked_at = now
        _checked[job.id] = now
        if is_open is False:
            close(session, job, why, now)
            closed += 1
    session.commit()
    return closed


# --- Sweeping a listing that keeps gone jobs (Adapter.lists_gone_jobs) ---------------------------------------
# JazzHR's sitemaps still list jobs whose page answers 410 Gone (17 of 60 sampled open jobs, 2026-12-13), so its
# jobs never age out, and verify_due's newest-first budget never reaches the ~105k of them. sweep_step reads
# SWEEP_PER_RUN of a source's open jobs an hour in id order from a cursor (probe_cache "sweep:<company id>"), wrapping
# around, so every job is looked at about every day and a half; gone ones close and stay closed (the poller
# doesn't reopen a closed job of such a source). Any refusal (429/403) ends the run, leaving the cursor there.
SWEEP_PER_RUN = 2000
SWEEP_CONCURRENCY = 2
SWEEP_SPACING = 0.5  # seconds each slot waits after a page: 4 at a time with no pause drew 429s after ~570 pages
SWEEP_PREFIX = "sweep:"  # + the source's company id: the last job id read
_REFUSED = ("HTTP 429", "HTTP 403")


def _sweep_ids(session: Session, company_id: int, after: int, limit: int) -> list[int]:
    hint = "INDEXED BY ix_jobs_company_sync " if session.get_bind().dialect.name == "sqlite" else ""
    return [i for (i,) in session.execute(text(
        f"SELECT id FROM jobs {hint}WHERE company_id = :c AND closed_at IS NULL AND id > :after ORDER BY id LIMIT :n"),
        {"c": company_id, "after": after, "n": limit})]


async def sweep_source(session: Session, client: httpx.AsyncClient, ats: str, now: datetime,
                       limit: int = SWEEP_PER_RUN, dry_run: bool = False) -> dict:
    """Check the next `limit` open jobs of each of `ats`'s sources from its cursor; close the gone ones. Commits."""
    from app.models import ProbeCache

    counts: dict = {"checked": 0, "open": 0, "closed": 0, "unclear": 0}
    for company_id in session.scalars(select(Company.id).where(Company.ats == ats, Company.enabled.is_(True))):
        key = f"{SWEEP_PREFIX}{company_id}"
        state = session.get(ProbeCache, key)
        after = int(state.found) if state and (state.found or "").isdigit() else 0
        ids = _sweep_ids(session, company_id, after, limit)
        if len(ids) < limit and after:  # reached the end: go on from the start
            taken = set(ids)
            ids += [i for i in _sweep_ids(session, company_id, 0, limit - len(ids)) if i not in taken]
            counts["wrapped"] = True
        sem = asyncio.Semaphore(SWEEP_CONCURRENCY)
        refused = asyncio.Event()

        async def one(job: Job):
            async with sem:
                if refused.is_set():
                    return job, None, "skipped"
                is_open, why = await check(client, job.url)
                if why in _REFUSED:
                    refused.set()
                await asyncio.sleep(SWEEP_SPACING)
                return job, is_open, why

        last = after
        for k in range(0, len(ids), _CHUNK):  # read and save 500 at a time, so a stopped run keeps what it did
            chunk = ids[k:k + _CHUNK]
            rows = {j.id: j for j in session.scalars(select(Job).where(Job.id.in_(chunk)))}
            jobs = [rows[i] for i in chunk if i in rows]
            for job, is_open, why in await asyncio.gather(*(one(j) for j in jobs)):
                if why == "skipped" or why in _REFUSED:
                    counts["refused"] = True  # stop the cursor at the first job not read; the rest wait an hour
                    break
                counts["checked"] += 1
                last = job.id
                gone = is_open is False and why.startswith(GONE)  # a 404/410 only: never a phrase on the page
                counts["closed" if gone else "unclear" if is_open is None else "open"] += 1
                if dry_run:
                    continue
                job.checked_at = now
                if gone:
                    close(session, job, why, now)
            if not dry_run:
                session.merge(ProbeCache(company_key=key, probed_at=now, found=str(last)))
                session.commit()
            if counts.get("refused"):
                break
    return counts


def sweep_step(session: Session, now: datetime | None = None, limit: int = SWEEP_PER_RUN) -> dict:
    """The hourly upkeep's sweep of every platform whose listing keeps gone jobs (JazzHR)."""
    from app.sources import http_util

    now = now or datetime.now(timezone.utc)
    out = {}

    async def go():
        async with http_util.client(timeout=20, follow_redirects=True,
                                    headers={"User-Agent": http_util.bot_user_agent()}) as client:
            for ats, adapter in ADAPTERS.items():
                if getattr(adapter, "lists_gone_jobs", False):
                    out[ats] = await sweep_source(session, client, ats, now, limit)

    asyncio.run(go())
    return out


if __name__ == "__main__":
    import argparse
    import json

    from app.db import SessionLocal
    from app.sources import http_util

    ap = argparse.ArgumentParser(description="Close gone jobs of listings that keep them (JazzHR).")
    ap.add_argument("--ats", default="jazzhr")
    ap.add_argument("--limit", type=int, default=SWEEP_PER_RUN)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    async def main():
        async with http_util.client(timeout=20, follow_redirects=True,
                                    headers={"User-Agent": http_util.bot_user_agent()}) as client:
            with SessionLocal() as s:
                return await sweep_source(s, client, args.ats, datetime.now(timezone.utc), args.limit, args.dry_run)

    print(json.dumps(asyncio.run(main())))
