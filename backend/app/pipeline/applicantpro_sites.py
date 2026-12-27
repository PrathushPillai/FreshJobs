"""New ApplicantPro career sites, from the platform's own sitemap index (hourly upkeep step), 2026-12-20.

Every ApplicantPro site's robots.txt names `feeds.applicantpro.com/site_map_index.xml`, which lists the career sites
changed recently (about a dozen, each `https://{sub}.applicantpro.com/job_site_map.xml`, lastmod today). One request
an hour; each site not tracked and not checked in the last `RECHECK_HOURS` (24: a site is listed again when it
changes, e.g. posts a job, so one with no IT job yet is looked at again then) is read (`board_lists.vet`: one
list request, no job pages) and its verdict saved like the board lists' (`bl:applicantpro:<sub>`). A site with a
US clearly-IT job is added under its own career-site name, unless that name reads as a test board or a services
firm (staffing, consulting, recruiting). What the first scan then shows is judged by the hourly new-board review
(`board_review`), and staffing firms by the nightly AI review.

isolved's own domain (2026-12-24): `feeds.isolvedhire.com/site_map_index.xml` lists every isolvedhire.com site
(~7,600, all stamped with today's date, so it is a directory, not a change list). Its sites (slug = the full host,
"learnbaker.isolvedhire.com") are read in turn: never-checked first, then the oldest verdict, each again after
`RECHECK_HOURS` (a week), `MAX_CHECKS` a run (~1,900 a day, so the whole list about every 4 days at most).

    python -m app.pipeline.applicantpro_sites [--dry-run]
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import Company, ProbeCache

log = logging.getLogger(__name__)

INDEXES = ("https://feeds.applicantpro.com/site_map_index.xml", "https://feeds.isolvedhire.com/site_map_index.xml")
MAX_CHECKS = 80   # sites read a run
MAX_ADD = 20
RECHECK_HOURS = 24 * 7
_SITE = re.compile(r"<loc>\s*https?://([A-Za-z0-9][A-Za-z0-9-]{0,62})\.(applicantpro|isolvedhire)\.com/job_site_map\.xml",
                   re.I)


def sites_in(xml: str) -> list[str]:
    """The sites the sitemap index lists, as slugs (a subdomain on applicantpro.com, else the full isolvedhire.com
    host), in order, once each."""
    from app.sources.applicantpro import _NOT_BOARDS

    seen: list[str] = []
    for m in _SITE.finditer(xml or ""):
        sub = m.group(1).lower()
        slug = sub if m.group(2).lower() == "applicantpro" else f"{sub}.isolvedhire.com"
        if sub not in _NOT_BOARDS and slug not in seen:
            seen.append(slug)
    return seen


def _due(session, subs: list[str], now: datetime) -> list[str]:
    """Untracked sites never checked first, then the oldest verdicts past `RECHECK_HOURS`."""
    tracked = {s.lower() for s in session.scalars(select(Company.slug).where(Company.ats == "applicantpro"))}
    keys = [f"bl:applicantpro:{sub}" for sub in subs]
    checked: dict[str, datetime] = {}
    for i in range(0, len(keys), 500):
        for row in session.scalars(select(ProbeCache).where(ProbeCache.company_key.in_(keys[i:i + 500]))):
            when = row.probed_at
            if when and when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            checked[row.company_key.removeprefix("bl:applicantpro:")] = when
    fresh, stale = [], []
    for sub in subs:
        if sub in tracked:
            continue
        when = checked.get(sub)
        if when is None:
            fresh.append(sub)
        elif now - when >= timedelta(hours=RECHECK_HOURS):
            stale.append((when, sub))
    return (fresh + [sub for _, sub in sorted(stale)])[:MAX_CHECKS]


async def _check(subs: list[str]) -> list[tuple[str, tuple | None, str]]:
    """(sub, vet result, the site's own name) for each site."""
    from app.pipeline import board_lists
    from app.sources import http_util
    from app.sources.applicantpro import host, site_name

    out = []
    async with http_util.client(timeout=30, follow_redirects=True,
                                headers={"User-Agent": http_util.bot_user_agent()}) as client:
        for sub in subs:
            result = await board_lists.vet(client, "applicantpro", sub)
            name = ""
            if result and len(result) > 2 and result[2]:
                try:
                    page = await http_util.get(client, f"https://{host(sub)}/jobs/")
                    name = site_name(page.text) if page.status_code == 200 else ""
                except Exception:  # noqa: BLE001 - a name is a nicety; the slug name stands in
                    name = ""
            out.append((sub, result, name))
    return out


async def _index_text() -> str:
    from app.sources import http_util

    async with http_util.client(timeout=30, follow_redirects=True,
                                headers={"User-Agent": http_util.bot_user_agent()}) as client:
        texts = []
        for index in INDEXES:
            resp = await http_util.get(client, index)
            resp.raise_for_status()
            texts.append(resp.text)
        return "\n".join(texts)


def step(session, now: datetime | None = None, dry_run: bool = False,
         index_text: str | None = None, checked: list | None = None) -> dict:
    """One hourly run: read the index, check the new sites, add those with US IT jobs.
    `index_text` and `checked` stand in for the network in tests."""
    from app.h1b import SERVICES_NAME
    from app.pipeline import board_lists
    from app.pipeline.harvest import name_from_slug

    now = now or datetime.now(timezone.utc)
    if index_text is None:
        try:
            index_text = asyncio.run(_index_text())
        except Exception as e:  # ApplicantPro down (all of it answered 503 on 2026-12-27): no traceback every hour
            log.warning("ApplicantPro site index unreadable: %s", str(e)[:120])
            return {"error": "index unreadable"}
    subs = sites_in(index_text)
    due = _due(session, subs, now)
    if not due:
        return {"listed": len(subs), "checked": 0, "added": 0}
    results = checked if checked is not None else asyncio.run(_check(due))
    added, skipped = [], []
    for sub, result, name in results:
        if not dry_run:
            session.merge(ProbeCache(company_key=f"bl:applicantpro:{sub}", probed_at=now,
                                     found=board_lists._found(result)))
        it = result[2] if result and len(result) > 2 else 0
        if not it:
            continue
        name = (name or "").strip() or name_from_slug(sub.split(".")[0])
        if board_lists.is_test_board("applicantpro", sub, name) or SERVICES_NAME.search(name):
            skipped.append(name)
            continue
        if len(added) >= MAX_ADD:
            break
        if not dry_run:
            session.add(Company(name=name, ats="applicantpro", slug=sub, enabled=True))
        added.append(name)
    if not dry_run:
        session.commit()
    if added:
        log.info("applicantpro: added %s", ", ".join(added))
    return {"listed": len(subs), "checked": len(results), "added": len(added), "names": added,
            "skipped": skipped}


if __name__ == "__main__":
    from app.db import SessionLocal

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with SessionLocal() as s:
        print(step(s, dry_run="--dry-run" in sys.argv))
