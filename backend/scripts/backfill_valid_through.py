"""Fill in Job.valid_through (the posting's apply-by date) for open jobs saved before it existed, once.

Platforms that carry the date in their job lists (Phenom postingEndDate, Jibe posting_expiry_date, Greenhouse
application_deadline, Pinpoint deadline_at, Recruitee close_at, Oracle HCM PostingEndDate) need no backfill: the
save step writes it with last_seen_at, so every job they still list has it within a day (LAST_SEEN_RESOLUTION).
This is for the platforms where it is only on the job's own page, which adapters read for new jobs only: JazzHR,
SuccessFactors and companies' own sites (`website`) by default. iCIMS is left out: its validThrough is the posting
date + 1 year, which poller.sane_deadline drops anyway.

Every page is read as the adapters read it: FreshJobsBot's User-Agent, robots.txt checked per host, one request
at a time per host and HOST_SPACING apart. Each batch is one short transaction retried on "database is locked", so
it's safe beside the running backend. Those boards are complete feeds that still list these jobs, so a passed date
found here closes nothing (poller.close_past_deadline); the job only shows "Apply-by date passed".

    PYTHONPATH=. nice -n 15 .venv/bin/python scripts/backfill_valid_through.py [--ats jazzhr,successfactors,website]
        [--limit N] [--dry-run]
"""

import argparse
import asyncio
import re
import time
import urllib.robotparser
from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.pipeline.poller import sane_deadline
from app.sources.base import parse_deadline
from app.sources.http_util import bot_user_agent, json_ld_job

DEFAULT_ATS = ("jazzhr", "successfactors", "website")
HOST_SPACING = 1.0  # seconds between requests to one host
CONCURRENT_HOSTS = 8
BATCH = 200
_MICRODATA = re.compile(r'itemprop="validThrough"[^>]*content="([^"]+)"', re.I)


def candidates(session, ats: tuple[str, ...], limit: int | None) -> list[tuple[int, str, object]]:
    """(id, url, posted_at) of open jobs of these platforms with no apply-by date, newest first."""
    rows = session.execute(text(
        "SELECT j.id, j.url, j.posted_at FROM jobs j JOIN companies c ON c.id = j.company_id "
        f"WHERE c.ats IN ({','.join(':a%d' % i for i in range(len(ats)))}) AND c.enabled = 1 "
        "AND j.closed_at IS NULL AND j.valid_through IS NULL ORDER BY j.id DESC" + (f" LIMIT {int(limit)}" if limit else "")),
        {f"a{i}": a for i, a in enumerate(ats)}).all()
    return [(r[0], r[1], r[2]) for r in rows if r[1]]


def page_deadline(html: str):
    raw = json_ld_job(html).get("validThrough")
    if not raw and (m := _MICRODATA.search(html)):
        raw = m.group(1)
    return parse_deadline(raw)


def _write(values: dict[int, datetime]) -> None:
    for attempt in range(10):
        try:
            with SessionLocal() as s:
                for job_id, vt in values.items():
                    s.execute(text("UPDATE jobs SET valid_through = :vt WHERE id = :id AND valid_through IS NULL"),
                              {"vt": vt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f"), "id": job_id})
                s.commit()
                return
        except OperationalError as e:
            if "locked" not in str(e) or attempt == 9:
                raise
            time.sleep(5 * (attempt + 1))


async def run(ats: tuple[str, ...], limit: int | None, dry_run: bool) -> Counter:
    with SessionLocal() as s:
        jobs = candidates(s, ats, limit)
    print(f"{len(jobs)} open jobs without a date on {', '.join(ats)}")
    by_host: dict[str, list] = defaultdict(list)
    for job in jobs:
        by_host[urlsplit(job[1]).netloc].append(job)
    counts: Counter = Counter()
    found: dict[int, datetime] = {}
    robots: dict[str, urllib.robotparser.RobotFileParser] = {}
    now = datetime.now(timezone.utc)
    slots = asyncio.Semaphore(CONCURRENT_HOSTS)

    async def host_jobs(client: httpx.AsyncClient, host: str, items: list) -> None:
        async with slots:
            for job_id, url, posted_at in items:
                base = f"{urlsplit(url).scheme}://{host}"
                if base not in robots:
                    rp = robots[base] = urllib.robotparser.RobotFileParser()
                    try:
                        r = await client.get(base + "/robots.txt")
                        rp.parse(r.text.splitlines() if r.status_code == 200 else [])
                    except httpx.HTTPError:
                        rp.parse([])
                if not robots[base].can_fetch("FreshJobsBot", url):
                    counts["robots"] += 1
                    continue
                try:
                    resp = await client.get(url)
                except httpx.HTTPError:
                    counts["error"] += 1
                    continue
                finally:
                    await asyncio.sleep(HOST_SPACING)
                if resp.status_code == 429 or resp.status_code == 403:
                    counts[f"refused {resp.status_code}"] += 1
                    return  # this host wants us to stop: leave its other jobs
                if resp.status_code != 200:
                    counts[f"http {resp.status_code}"] += 1
                    continue
                if isinstance(posted_at, str):
                    posted_at = datetime.fromisoformat(posted_at).replace(tzinfo=timezone.utc)
                vt = sane_deadline(page_deadline(resp.text), now, posted_at)
                counts["dated" if vt else "no date"] += 1
                if vt:
                    found[job_id] = vt
                    if len(found) >= BATCH and not dry_run:
                        _write(dict(found))
                        found.clear()

    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": bot_user_agent()}) as client:
        await asyncio.gather(*(host_jobs(client, host, items) for host, items in by_host.items()))
    if found and not dry_run:
        _write(found)
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ats", default=",".join(DEFAULT_ATS))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true", help="read the pages and count, write nothing")
    args = ap.parse_args()
    print(dict(asyncio.run(run(tuple(a.strip() for a in args.ats.split(",") if a.strip()), args.limit, args.dry_run))))


if __name__ == "__main__":
    main()
