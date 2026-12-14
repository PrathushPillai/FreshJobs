"""Re-read Avature job pages saved with no place (2026-12-14) and fill place, description and flags.

Three Avature templates the parser didn't know (dl/dt/dd fields, data-map item pairs, a "Location" label inside an
unlabeled block) left ~2,000 open IT-or-unlabelled jobs at TotalEnergies, NVA, EA, MetLife, Mettler Toledo, Tesco
and others with no place, so they never reached the US feed. Pages are read one at a time, `--spacing` seconds
apart (Avature's servers are shared and answer bursts with 406); a 406/429 pauses a minute and slows down; three
refusals in a row stop the run. Usage: python scripts/repair_avature_places.py [--dry-run] [--limit N]
"""
import argparse
import asyncio
import time

import httpx
from sqlalchemy import text

from app.db import SessionLocal
from app.models import Job
from app.pipeline.poller import apply_flags, drop_description_if_not_it
from app.prefs import get_prefs
from app.sources import http_util
from app.sources.avature import parse_job_page


async def main(dry_run: bool, limit: int, spacing: float) -> None:
    s = SessionLocal()
    rows = s.execute(text(
        "SELECT j.id, j.external_id, j.url FROM jobs j INDEXED BY ix_jobs_company_sync "
        "JOIN companies c ON c.id = j.company_id WHERE c.ats = 'avature' AND c.enabled = 1 "
        "AND j.closed_at IS NULL AND coalesce(j.location, '') = '' "
        "AND (j.it_role IS NULL OR j.it_role != 'other') ORDER BY j.id DESC LIMIT :n"), {"n": limit}).all()
    print(f"{len(rows)} jobs to re-read", flush=True)
    prefs = get_prefs(s)
    fixed = us = refused_run = 0
    async with http_util.client(headers={"User-Agent": http_util.bot_user_agent()}, timeout=30) as client:
        for k, (job_id, ext, url) in enumerate(rows):
            try:
                r = await client.get(url, follow_redirects=True)
            except httpx.HTTPError as e:
                print("error", job_id, type(e).__name__, flush=True)
                await asyncio.sleep(spacing)
                continue
            if r.status_code in (406, 429, 403):
                refused_run += 1
                print(f"refused {r.status_code} ({refused_run} in a row)", flush=True)
                if refused_run >= 3:
                    break
                spacing *= 1.5
                await asyncio.sleep(60)
                continue
            refused_run = 0
            if r.status_code != 200:
                await asyncio.sleep(spacing)
                continue
            info = parse_job_page(r.text, ext)
            place = " | ".join(p for p in info["locations"] if p)
            if place and not dry_run:
                for attempt in range(10):
                    try:
                        job = s.get(Job, job_id)
                        job.location = place[:400]
                        job.remote = job.remote or info["remote"]
                        if info["description"] and len(job.description or "") < 100:
                            job.description = info["description"]
                        job.posted_at = job.posted_at or info["posted_at"]
                        with s.no_autoflush:
                            apply_flags(s, job, prefs)
                        drop_description_if_not_it(job)
                        s.commit()
                        us += bool(job.us_eligible)
                        break
                    except Exception as e:
                        s.rollback()
                        if "locked" not in str(e):
                            raise
                        time.sleep(10)
            fixed += bool(place)
            if k % 100 == 0:
                print(f"{k}/{len(rows)} read, {fixed} with a place, {us} now in the US feed", flush=True)
            await asyncio.sleep(spacing)
    print(f"done: {fixed} of {len(rows)} got a place, {us} now in the US feed", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=100_000)
    ap.add_argument("--spacing", type=float, default=1.5)
    a = ap.parse_args()
    asyncio.run(main(a.dry_run, a.limit, a.spacing))
