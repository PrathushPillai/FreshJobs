"""Employers whose IT jobs reach us only through aggregators: find and add their own boards, once a week.

SimplifyJobs, Google Jobs (JSearch), Hacker News and the remote boards name the employer of every job. An employer
with US IT jobs there and no board of its own with us is a gap: its jobs come late, without descriptions, or not
at all. On 2026-12-07 a one-off pass looked for 739 such employers by hand and added the boards it found; this
step does the same every week so the gap doesn't open again (the user asked for it on 2026-12-14).

Each run (once a week, at night, `RUN_HOURS_UTC`; marker `coverage:<year>-W<week>` in probe_cache):
  1. reads the last `DAYS` days of aggregator jobs (JazzHR and Workable's job search are left out: they cover
     their own platforms whole, so their employers already have a board), keeps the clearly-IT US ones, and groups
     them by employer (company_key);
  2. leaves out employers with a board of their own (by name), services firms (by name or by their jobs'
     employer_kind), employers whose sites are off limits (`LEFT_OUT`), and those looked for in the last
     `REVISIT_DAYS` (probe_cache `agg:<key>`, the 2026-12-07 pass's marker);
  3. looks for the board of the `PER_RUN` employers with the most IT jobs: an ATS link in their own apply URLs,
     else their website (`autodiscover.Finder`, robots.txt honoured), else their name on Greenhouse, Lever and
     Ashby (`discovery.find_board`);
  4. adds a board only if it lists a US job with a clearly IT title (`board_lists.vet`), as every other discovery
     path does. Workday finds are recorded, never checked or added (Workday answers a Cloudflare challenge).
The summary is kept in probe_cache `coverage:last`; the health page shows it.
"""

import argparse
import asyncio
import json
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.db import SessionLocal
from app.h1b import SERVICES_NAME
from app.models import Company, ProbeCache
from app.pipeline.detect import detect_board
from app.pipeline.harvest import board_key
from app.pipeline.normalize import company_key
from app.sources import ADAPTERS, auto_addable, http_util

log = logging.getLogger(__name__)

DAYS = 60
PER_RUN = 200
REVISIT_DAYS = 90
RUN_HOURS_UTC = range(7, 11)  # 2-6 AM Eastern
CONCURRENCY = 6
# Aggregators whose employers are, by construction, on a board of ours already.
WHOLE_PLATFORM = ("jazzhr", "workable_search")
# Employers whose own sites are out of scope or refuse readers (CLAUDE.md): never looked for.
LEFT_OUT = ("Meta", "Meta Platforms", "Facebook", "TikTok", "TikTok USDS Joint Venture", "ByteDance", "Tesla", "LinkedIn", "Uber", "Bloomberg",
            "MathWorks", "Indeed", "Glassdoor")
LAST = "coverage:last"


def week_marker(now: datetime) -> str:
    year, week, _ = now.isocalendar()
    return f"coverage:{year}-W{week:02d}"


def aggregator_ids(session) -> list[int]:
    agg = [a for a, ad in ADAPTERS.items() if getattr(ad, "aggregator", False) and a not in WHOLE_PLATFORM]
    return list(session.scalars(select(Company.id).where(Company.ats.in_(agg))))


def missing_employers(session, now: datetime | None = None, limit: int = PER_RUN) -> list[dict]:
    """Employers with clearly-IT US jobs from aggregators in the last DAYS and no board of their own, most IT
    jobs first: [{"key", "name", "it_jobs", "urls"}]."""
    now = now or datetime.now(timezone.utc)
    ids = aggregator_ids(session)
    if not ids:
        return []
    since = (now - timedelta(days=DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = session.execute(text(
        f"SELECT company_key, company_name, url, employer_kind FROM jobs WHERE company_id IN ({','.join(map(str, ids))}) "
        "AND first_seen_at > :since AND us_eligible = 1 AND it_role IN ('tech', 'kept')"), {"since": since}).all()
    own = {company_key(n) for n in session.scalars(select(Company.name).where(Company.id.not_in(ids)))}
    cutoff = now - timedelta(days=REVISIT_DAYS)
    looked = {k[4:] for k, at in session.execute(select(ProbeCache.company_key, ProbeCache.probed_at)
                                                 .where(ProbeCache.company_key.like("agg:%")))
              if at is not None and at.replace(tzinfo=at.tzinfo or timezone.utc) > cutoff}
    groups: dict[str, dict] = {}
    services: set[str] = set()
    for key, name, url, kind in rows:
        if not key or not name:
            continue
        if kind:
            services.add(key)
        g = groups.setdefault(key, {"key": key, "names": Counter(), "it_jobs": 0, "urls": []})
        g["names"][name.strip()] += 1
        g["it_jobs"] += 1
        if url and len(g["urls"]) < 20:
            g["urls"].append(url)
    left_out = {company_key(n) for n in LEFT_OUT}
    out = []
    for key, g in groups.items():
        name = g["names"].most_common(1)[0][0]
        if (key in own or key in looked or key in services or key in left_out or SERVICES_NAME.search(name)):
            continue
        out.append({"key": key, "name": name, "it_jobs": g["it_jobs"], "urls": g["urls"]})
    out.sort(key=lambda e: -e["it_jobs"])
    return out[:limit]


async def look_for(client, finder, employer: dict, tracked: set) -> tuple[str, str] | None:
    """The employer's own board: an ATS link in its aggregator apply URLs, its website, or its name on an ATS."""
    from app.pipeline.discovery import find_board

    links = Counter(h for h in (detect_board(u) for u in employer["urls"]) if h)
    for hit, _n in links.most_common():
        if hit[0] != "workday" and auto_addable(hit[0]) and board_key(*hit) not in tracked:
            return hit
    try:
        hit = await asyncio.wait_for(finder.board_for(employer["name"]), timeout=120)
    except Exception:  # noqa: BLE001 - one bad site never stops the run
        hit = None
    if hit is None:
        try:
            hit = await asyncio.wait_for(find_board(client, employer["name"]), timeout=60)
        except Exception:  # noqa: BLE001
            hit = None
    return hit


async def run(limit: int = PER_RUN, dry_run: bool = False) -> dict:
    from app.pipeline.autodiscover import USER_AGENT, Finder
    from app.pipeline.board_lists import vet

    with SessionLocal() as session:
        todo = missing_employers(session, limit=limit)
        tracked = {board_key(c.ats, c.slug) for c in session.scalars(select(Company))}
    sem = asyncio.Semaphore(CONCURRENCY)
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
    summary = {"looked_for": len(todo), "found": 0, "added": 0, "workday_only": 0, "no_us_it_jobs": 0,
               "examples": [], "dry_run": dry_run}
    results: list[tuple[dict, tuple | None, bool]] = []
    async with http_util.client(timeout=15, follow_redirects=True, headers=headers) as client:
        finder = Finder(client)

        async def one(e: dict):
            async with sem:
                hit = await look_for(client, finder, e, tracked)
                keep = False
                if hit and hit[0] != "workday" and auto_addable(hit[0]) and board_key(*hit) not in tracked:
                    try:
                        result = await asyncio.wait_for(vet(client, *hit), timeout=120)
                    except Exception:  # noqa: BLE001
                        result = None
                    keep = bool(result and len(result) > 2 and result[2])
                results.append((e, hit, keep))

        await asyncio.gather(*(one(e) for e in todo))
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        for e, hit, keep in results:
            summary["found"] += hit is not None
            summary["workday_only"] += bool(hit and hit[0] == "workday")
            summary["no_us_it_jobs"] += bool(hit and hit[0] != "workday" and not keep)
            if dry_run:
                if keep:
                    summary["examples"].append(f"{e['name']} ({hit[0]}/{hit[1]}, {e['it_jobs']} IT jobs)")
                continue
            session.merge(ProbeCache(company_key=f"agg:{e['key']}"[:200], probed_at=now,
                                     found=f"{hit[0]}/{hit[1]}"[:200] if hit else None))
            if keep and board_key(*hit) not in tracked:
                try:
                    with session.begin_nested():
                        session.add(Company(name=e["name"], ats=hit[0], slug=hit[1]))
                except IntegrityError:
                    continue
                tracked.add(board_key(*hit))
                summary["added"] += 1
                summary["examples"].append(f"{e['name']} ({hit[0]}/{hit[1]}, {e['it_jobs']} IT jobs)")
        if not dry_run:
            summary["finished_at"] = now.isoformat()
            session.merge(ProbeCache(company_key=LAST, probed_at=now, found=json.dumps(summary)[:4000]))
        session.commit()
    summary["examples"] = summary["examples"][:40]
    log.info("coverage: looked for %d aggregator-only employers, found %d boards, added %d",
             summary["looked_for"], summary["found"], summary["added"])
    return summary


def step(session, now: datetime | None = None) -> dict | str:
    """The weekly run, called by the hourly upkeep: once a week, in the night window."""
    now = now or datetime.now(timezone.utc)
    if now.hour not in RUN_HOURS_UTC:
        return "not in the night window"
    marker = week_marker(now)
    if session.get(ProbeCache, marker):
        return "done this week"
    session.merge(ProbeCache(company_key=marker, probed_at=now, found="started"))
    session.commit()
    summary = asyncio.run(run())
    session.merge(ProbeCache(company_key=marker, probed_at=datetime.now(timezone.utc), found=f"added:{summary['added']}"))
    session.commit()
    return {k: summary[k] for k in ("looked_for", "found", "added")}


def main() -> None:
    from app.db import init_db

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--limit", type=int, default=PER_RUN)
    p.add_argument("--dry-run", action="store_true", help="look and check, but add and record nothing")
    p.add_argument("--list", action="store_true", help="only list the employers that would be looked for")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    if args.list:
        with SessionLocal() as session:
            for e in missing_employers(session, limit=args.limit):
                print(f"{e['it_jobs']:5}  {e['name']}")
        return
    print(json.dumps(asyncio.run(run(args.limit, dry_run=args.dry_run)), indent=1))


if __name__ == "__main__":
    main()
