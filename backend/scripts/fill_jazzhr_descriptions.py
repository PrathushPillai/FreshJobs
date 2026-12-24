"""One-off (2026-12-15): read the page of every open IT JazzHR job saved without a description.

JazzHR's first scan (2026-11-05) saved ~110k jobs from its sitemaps without their pages, and enrichment fills 200 a
poll, newest first. Pages without JobPosting JSON-LD never filled (jazzhr.page_details now reads them), and were
asked again every poll, so the queue stood still: 5,915 open IT jobs had no description (no skills for the match
score, no sponsorship or experience check). This reads those jobs' pages (IT-labelled only: non-IT descriptions are
dropped anyway), one at a time, SPACING apart (pausing on HTTP 429), and saves the description, place and date and re-derives the flags.
A page that is gone (404/410) closes its job, as the hourly sweep (liveness.sweep_step) would: in a 40-job trial
36 of the newest were gone, still named by JazzHR's sitemaps.

Run on the server: PYTHONPATH=. .venv/bin/python scripts/fill_jazzhr_descriptions.py [--dry-run] [--limit N]
"""

import asyncio
import sys
import time

import httpx
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.models import Company, Job, JobLocation
from app.pipeline.locations import parse_locations
from app.pipeline.poller import USER_AGENT, apply_flags
from app.pipeline.liveness import account_gone, close
from app.prefs import get_prefs
from app.sources.base import NormalizedJob
from app.sources.jazzhr import _with_details

SPACING = 1.5  # 0.5 s, 2 at a time, drew HTTP 429 after 200 pages (2026-12-15)
PAUSE_AFTER_429 = 120
BATCH = 100


def job_ids(limit: int | None) -> list[int]:
    with SessionLocal() as s:
        source = s.scalar(select(Company.id).where(Company.ats == "jazzhr"))
        it = {r[0] for r in s.execute(text(
            "SELECT id FROM jobs INDEXED BY ix_jobs_id_feed WHERE closed_at IS NULL AND is_repost = 0 "
            "AND it_role IN ('tech', 'edge', 'kept')"))}
        ids = [r[0] for r in s.execute(text(
            "SELECT rowid FROM jobs INDEXED BY ix_jobs_company_sync WHERE company_id = :c AND closed_at IS NULL "
            "AND described = 0"), {"c": source}) if r[0] in it]
    ids.sort(reverse=True)  # newest first
    return ids[:limit] if limit else ids


def save(results: list[tuple[int, NormalizedJob]], gone: list[tuple[int, int]]) -> int:
    from datetime import datetime, timezone
    for attempt in range(10):
        try:
            with SessionLocal() as s:
                prefs, n, now = get_prefs(s), 0, datetime.now(timezone.utc)
                for jid, status in gone:
                    job = s.get(Job, jid)
                    if job is not None and job.closed_at is None:
                        close(s, job, status if isinstance(status, str) else f"apply page is gone (HTTP {status})", now)
                for jid, page in results:
                    job = s.get(Job, jid)
                    if job is None or job.closed_at is not None or len((page.description or "").strip()) < 100:
                        continue
                    job.description = page.description
                    if page.locations and not (job.location or "").strip():
                        job.location = " | ".join(page.locations)
                        job.remote = job.remote or page.remote
                        job.places = [JobLocation(city=p.city, state=p.state, country=p.country)
                                      for p in parse_locations(job.location)]
                    if page.posted_at and not job.posted_at:
                        job.posted_at = page.posted_at
                    if page.valid_through and not job.valid_through:
                        job.valid_through = page.valid_through
                    with s.no_autoflush:
                        apply_flags(s, job, prefs)
                    n += 1
                s.commit()
                return n
        except OperationalError as e:
            if "locked" not in str(e) or attempt == 9:
                raise
            time.sleep(3 * (attempt + 1))
    return 0


async def main(dry_run: bool, limit: int | None) -> None:
    ids = job_ids(limit)
    print(f"{len(ids):,} open IT JazzHR jobs without a description", flush=True)
    with SessionLocal() as s:
        urls = dict(s.execute(select(Job.id, Job.url).where(Job.id.in_(ids))).all()) if ids else {}
    counts = {"filled": 0, "no text": 0, "gone": 0, "error": 0}
    gone: list[tuple[int, int]] = []
    sem = asyncio.Semaphore(1)
    async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        async def read(jid: int) -> tuple[int, NormalizedJob | None]:
            async with sem:
                for tries in range(4):
                    await asyncio.sleep(SPACING)
                    try:
                        r = await client.get(urls[jid])
                    except httpx.HTTPError:
                        counts["error"] += 1
                        return jid, None
                    if r.status_code != 429:
                        break
                    print(f"HTTP 429: pausing {PAUSE_AFTER_429} s", flush=True)
                    await asyncio.sleep(PAUSE_AFTER_429 * (tries + 1))
            if r.status_code in (404, 410):
                counts["gone"] += 1
                gone.append((jid, r.status_code))
                return jid, None
            if r.status_code == 429:
                raise RuntimeError("HTTP 429 four times in a row: stopping")
            if r.status_code != 200:
                counts["error"] += 1
                return jid, None
            if account_gone(r.text):
                counts["gone"] += 1
                gone.append((jid, "taken down (the employer's job board account is no longer active)"))
                return jid, None
            page = _with_details(NormalizedJob(external_id="", title="", url=urls[jid]), r.text)
            if len((page.description or "").strip()) < 100:
                counts["no text"] += 1
                return jid, None
            return jid, page

        for i in range(0, len(ids), BATCH):
            gone: list[tuple[int, int]] = []
            got = [x for x in await asyncio.gather(*(read(j) for j in ids[i:i + BATCH])) if x[1] is not None]
            counts["filled"] += len(got) if dry_run else save(got, gone)
            print(f"{i + BATCH:,} read: {counts}", flush=True)
    print(("dry run: nothing saved " if dry_run else "done ") + str(counts))


if __name__ == "__main__":
    lim = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    asyncio.run(main("--dry-run" in sys.argv, lim))
