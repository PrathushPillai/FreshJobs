"""New ApplicantPro career sites, from the platform's own sitemap index (hourly upkeep step), 2026-12-20.

Every ApplicantPro site's robots.txt names `feeds.applicantpro.com/site_map_index.xml`, which lists the career sites
changed recently (about a dozen, each `https://{sub}.applicantpro.com/job_site_map.xml`, lastmod today). One request
an hour; each site not tracked and not checked in the last `RECHECK_HOURS` (24: a site is listed again when it
changes, e.g. posts a job, so one with no IT job yet is looked at again then) is read (`board_lists.vet`: one
list request, no job pages) and its verdict saved like the board lists' (`bl:applicantpro:<sub>`). A site with a
US clearly-IT job is added under its own career-site name, unless that name reads as a test board or a services
firm (staffing, consulting, recruiting). What the first scan then shows is judged by the hourly new-board review
(`board_review`), and staffing firms by the nightly AI review.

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

INDEX = "https://feeds.applicantpro.com/site_map_index.xml"
MAX_CHECKS = 60   # sites read a run (the index lists about a dozen)
MAX_ADD = 20
RECHECK_HOURS = 24
_SITE = re.compile(r"<loc>\s*https?://([A-Za-z0-9][A-Za-z0-9-]{0,62})\.applicantpro\.com/job_site_map\.xml", re.I)


def sites_in(xml: str) -> list[str]:
    """The subdomains the sitemap index lists, lowercase, in order, once each."""
    from app.sources.applicantpro import _NOT_BOARDS

    seen: list[str] = []
    for sub in (m.group(1).lower() for m in _SITE.finditer(xml or "")):
        if sub not in _NOT_BOARDS and sub not in seen:
            seen.append(sub)
    return seen


def _due(session, subs: list[str], now: datetime) -> list[str]:
    tracked = set(session.scalars(select(Company.slug).where(Company.ats == "applicantpro")))
    due = []
    for sub in subs:
        if sub in tracked:
            continue
        cached = session.get(ProbeCache, f"bl:applicantpro:{sub}")
        when = cached.probed_at if cached else None
        if when and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when and now - when < timedelta(hours=RECHECK_HOURS):
            continue
        due.append(sub)
    return due[:MAX_CHECKS]


async def _check(subs: list[str]) -> list[tuple[str, tuple | None, str]]:
    """(sub, vet result, the site's own name) for each site."""
    from app.pipeline import board_lists
    from app.sources import http_util
    from app.sources.applicantpro import site_name

    out = []
    async with http_util.client(timeout=30, follow_redirects=True,
                                headers={"User-Agent": http_util.bot_user_agent()}) as client:
        for sub in subs:
            result = await board_lists.vet(client, "applicantpro", sub)
            name = ""
            if result and len(result) > 2 and result[2]:
                try:
                    page = await http_util.get(client, f"https://{sub}.applicantpro.com/jobs/")
                    name = site_name(page.text) if page.status_code == 200 else ""
                except Exception:  # noqa: BLE001 - a name is a nicety; the slug name stands in
                    name = ""
            out.append((sub, result, name))
    return out


async def _index_text() -> str:
    from app.sources import http_util

    async with http_util.client(timeout=30, follow_redirects=True,
                                headers={"User-Agent": http_util.bot_user_agent()}) as client:
        resp = await http_util.get(client, INDEX)
        resp.raise_for_status()
        return resp.text


def step(session, now: datetime | None = None, dry_run: bool = False,
         index_text: str | None = None, checked: list | None = None) -> dict:
    """One hourly run: read the index, check the new sites, add those with US IT jobs.
    `index_text` and `checked` stand in for the network in tests."""
    from app.h1b import SERVICES_NAME
    from app.pipeline import board_lists
    from app.pipeline.harvest import name_from_slug

    now = now or datetime.now(timezone.utc)
    subs = sites_in(index_text if index_text is not None else asyncio.run(_index_text()))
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
        name = (name or "").strip() or name_from_slug(sub)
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
