"""Re-read Avature job pages saved with no place (2026-12-14) and fill place, description and flags.

Avature templates the parser didn't know (dl/dt/dd fields, data-map item pairs, a "Location" label inside an
unlabeled block, fieldSet labels, a state-first header, "Location(s):") left ~2,000 open IT-or-unlabelled jobs at
TotalEnergies, NVA, EA, MetLife, Mettler Toledo, Tesco, University of Phoenix, Frequentis and others with no place,
so they never reached the US feed.

Sites are taken in turn (round robin), each page `--spacing` seconds after the last request to that site. A
406/429/403 pauses that site a minute and slows it down; three refusals in a row from one site leave that site out
for the rest of the run, and the others carry on (the first run stopped at the first refusing site, 400 of 2,056
read). Usage: python scripts/repair_avature_places.py [--dry-run] [--limit N] [--spacing S]
"""
import argparse
import asyncio
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text

from app.db import SessionLocal
from app.models import Job
from app.pipeline.poller import apply_flags, drop_description_if_not_it
from app.prefs import get_prefs
from app.sources import http_util
from app.sources.avature import parse_job_page

REFUSED = (406, 429, 403)
GIVE_UP_AFTER = 3


def _save(s, job_id: int, info: dict, place: str, prefs) -> bool:
    for _ in range(10):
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
            return bool(job.us_eligible)
        except Exception as e:  # noqa: BLE001
            s.rollback()
            if "locked" not in str(e):
                raise
            time.sleep(10)
    return False


async def main(dry_run: bool, limit: int, spacing: float) -> None:
    s = SessionLocal()
    rows = s.execute(text(
        "SELECT j.id, j.external_id, j.url FROM jobs j INDEXED BY ix_jobs_company_sync "
        "JOIN companies c ON c.id = j.company_id WHERE c.ats = 'avature' AND c.enabled = 1 "
        "AND j.closed_at IS NULL AND coalesce(j.location, '') = '' "
        "AND (j.it_role IS NULL OR j.it_role != 'other') ORDER BY j.id DESC LIMIT :n"), {"n": limit}).all()
    queues: dict[str, deque] = defaultdict(deque)
    for row in rows:
        queues[urlsplit(row[2]).hostname or ""].append(row)
    print(f"{len(rows)} jobs to re-read on {len(queues)} sites", flush=True)
    prefs = get_prefs(s)
    gap = {h: spacing for h in queues}
    next_at = {h: 0.0 for h in queues}
    refused_run = defaultdict(int)
    read = fixed = us = 0
    async with http_util.client(headers={"User-Agent": http_util.bot_user_agent()}, timeout=30) as client:
        while queues:
            host = min(queues, key=lambda h: next_at[h])
            wait = next_at[host] - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            job_id, ext, url = queues[host].popleft()
            next_at[host] = time.monotonic() + gap[host]
            try:
                r = await client.get(url, follow_redirects=True)
            except httpx.HTTPError as e:
                print("error", host, job_id, type(e).__name__, flush=True)
                r = None
            if r is not None and r.status_code in REFUSED:
                refused_run[host] += 1
                print(f"{host} refused {r.status_code} ({refused_run[host]} in a row)", flush=True)
                if refused_run[host] >= GIVE_UP_AFTER:
                    print(f"{host}: left out for this run, {len(queues[host])} jobs not read", flush=True)
                    del queues[host]
                    continue
                queues[host].appendleft((job_id, ext, url))  # try that page again later
                gap[host] *= 1.5
                next_at[host] = time.monotonic() + 60
                continue
            if r is not None:
                refused_run[host] = 0
            if not queues[host]:
                del queues[host]
            if r is None or r.status_code != 200:
                continue
            read += 1
            info = parse_job_page(r.text, ext)
            place = " | ".join(p for p in info["locations"] if p)
            if place:
                fixed += 1
                if not dry_run:
                    us += _save(s, job_id, info, place, prefs)
            if read % 100 == 0:
                print(f"{read} read, {fixed} with a place, {us} now in the US feed", flush=True)
    print(f"done: {read} read of {len(rows)}, {fixed} got a place, {us} now in the US feed", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=100_000)
    ap.add_argument("--spacing", type=float, default=1.5)
    a = ap.parse_args()
    asyncio.run(main(a.dry_run, a.limit, a.spacing))
