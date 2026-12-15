"""iCIMS portals that list nothing because the employer moved its jobs to an iCIMS Jibe career site.

Such a portal (careers-garmin.icims.com) answers its job search with a two-line page whose script sends the browser
to the Jibe site (`location.href = 'https://careers.garmin.com/careers-home/jobs'`), so the iCIMS adapter saves
"ok (0 open)" for good while Garmin lists hundreds of jobs. Found 2026-12-05: 179 of 1,778 tracked iCIMS portals
listed nothing, and most of them pointed at a Jibe site (Garmin, Keysight, DocuSign, OSF HealthCare, Navistar...).

`step` checks a few such portals each run (each at most once per RECHECK_DAYS, probe_cache `jibe:<company id>`),
and for one that points at a Jibe site whose robots.txt allows /api/jobs and that lists US jobs, adds the Jibe site
under the portal's name and switches the portal off. A site with MIN_JOBS_FOR_IT_CHECK+ US jobs of which at most MAX_IT_SHARE_TO_SKIP of the
newest SAMPLE are IT (tech_roles) is added switched off. Jibe sites are never added any other way (`auto_add` is off),
since most front an iCIMS or Workday board that still works.

CLI: python -m app.pipeline.icims_jibe [--limit N] [--dry-run]
"""

import argparse
import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import Company, ProbeCache
from app.pipeline import tech_roles
from app.pipeline.harvest import name_from_slug
from app.sources import http_util, icims, jibe

log = logging.getLogger(__name__)

RECHECK_DAYS = 30
PER_RUN = 20
PAUSE = 1.0  # seconds between requests to different hosts
SAMPLE = 100  # newest US jobs read to judge a site's IT share
MIN_JOBS_FOR_IT_CHECK = 200
MAX_IT_SHARE_TO_SKIP = 0.03  # 2026-12-05: Costco 0/100, Ulta 0/100, Trilogy 1/100... kept off; Paychex 4/100 kept
_REDIRECT = re.compile(r"""location\.href\s*=\s*['"]([^'"]+)['"]""")


def site_name(slug: str) -> str:
    """A name for a portal that was only named after its iCIMS host ("Applyto Osfhealthcare.Icims.Com"): the Jibe
    site's brand label (www.osfcareers.org -> "Osfcareers", careers.garmin.com -> "Garmin")."""
    labels = [x for x in jibe.parse_slug(slug)[0].split(".")[:-1] if x not in ("www", "careers", "jobs", "apply")]
    return name_from_slug(labels[-1] if labels else slug)


def _empty_portals(session: Session) -> list[Company]:
    return list(session.scalars(
        select(Company).where(Company.ats == "icims", Company.enabled.is_(True),
                              Company.last_status.like("ok (0 open)%"), Company.poll_count > 0)
        .order_by(Company.id)))


def _due(session: Session, portals: list[Company], now: datetime) -> list[Company]:
    keys = [f"jibe:{c.id}" for c in portals]
    seen = {p.company_key: p.probed_at for p in session.scalars(select(ProbeCache).where(ProbeCache.company_key.in_(keys)))}
    cutoff = now - timedelta(days=RECHECK_DAYS)
    return [c for c in portals if not seen.get(f"jibe:{c.id}") or seen[f"jibe:{c.id}"] < cutoff]


async def jibe_behind(client: httpx.AsyncClient, icims_slug: str) -> tuple[str | None, str]:
    """(Jibe slug or None, what was found) for one iCIMS portal."""
    resp = await client.get(f"https://{icims.host_for(icims_slug)}/jobs/search?pr=0&in_iframe=1")
    m = _REDIRECT.search(resp.text or "")
    if not m:
        return None, f"no redirect (HTTP {resp.status_code})"
    target = m.group(1).replace("\\/", "/")
    slug = jibe.detect(target)
    if not slug:
        await asyncio.sleep(PAUSE)
        page = await client.get(target)
        slug = jibe.slug_from_page(str(page.url), page.text) if page.status_code == 200 else None
    return (slug, target) if slug else (None, f"redirects to {target[:120]}, not Jibe")


async def us_jobs(client: httpx.AsyncClient, slug: str) -> tuple[int, int, int] | None:
    """(US jobs the Jibe site lists, IT titles among its newest SAMPLE, sample size), or None if robots.txt keeps
    us out or it doesn't answer like Jibe."""
    host, _ = jibe.parse_slug(slug)
    if not await http_util.robots_allows(client, f"https://{host}", "/api/jobs"):
        return None
    resp = await client.get(f"https://{host}/api/jobs", params={
        "page": 1, "limit": SAMPLE, "country": "United States", "sortBy": "posted_date", "descending": "true"},
        headers={"Accept": "application/json"})
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
        titles = [(j.get("data") or {}).get("title") or "" for j in data.get("jobs") or []]
        return int(data.get("totalCount") or 0), sum(tech_roles.classify(t) != "other" for t in titles), len(titles)
    except (ValueError, AttributeError, TypeError):
        return None


def mostly_non_it(total: int, it: int, sample: int) -> bool:
    """A big site whose newest jobs are almost all outside IT (Costco, Ulta, care homes): kept off, since the feed is
    IT-only and its jobs would only fill the database."""
    return total >= MIN_JOBS_FOR_IT_CHECK and sample > 0 and it / sample <= MAX_IT_SHARE_TO_SKIP


async def _check(portals: list[tuple[int, str]]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    async with http_util.client(headers={"User-Agent": http_util.bot_user_agent()}, follow_redirects=True,
                                timeout=30) as client:
        for cid, slug in portals:
            try:
                found, note = await jibe_behind(client, slug)
                counts = None
                if found:
                    await asyncio.sleep(PAUSE)
                    counts = await us_jobs(client, found)
                out[cid] = {"jibe": found, "note": note, "us_jobs": counts[0] if counts else None,
                            "it": counts[1] if counts else None, "sample": counts[2] if counts else None}
            except Exception as e:  # one portal's failure never ends the run
                out[cid] = {"jibe": None, "note": f"{type(e).__name__}: {e}"[:150], "us_jobs": None}
            await asyncio.sleep(PAUSE)
    return out


def step(session: Session, limit: int = PER_RUN, dry_run: bool = False) -> dict:
    now = datetime.now(timezone.utc)
    due = _due(session, _empty_portals(session), now)[:limit]
    if not due:
        return {"checked": 0}
    results = asyncio.run(_check([(c.id, c.slug) for c in due]))
    tracked = {c.slug.lower() for c in session.scalars(select(Company).where(Company.ats == "jibe"))}
    added, moved = [], []
    for c in due:
        r = results[c.id]
        if dry_run:
            log.info("%s (%s): %s", c.name, c.slug, r)
            continue
        session.merge(ProbeCache(company_key=f"jibe:{c.id}", probed_at=now,
                                 found=json.dumps(r)[:200]))
        if not r["jibe"] or not r["us_jobs"]:
            continue
        slug = r["jibe"]
        if slug.lower() not in tracked:
            name = c.name if "icims" not in c.name.lower() else site_name(slug)
            off = mostly_non_it(r["us_jobs"], r["it"] or 0, r["sample"] or 0)
            session.add(Company(name=name, ats="jibe", slug=slug, enabled=not off, last_status=(
                f"switched off: mostly non-IT jobs ({r['it']} of its {r['sample']} newest US jobs are IT)" if off
                else None)))
            tracked.add(slug.lower())
            added.append(f"{name} ({slug}, {r['us_jobs']} US, {r['it']}/{r['sample']} IT{', kept off' if off else ''})")
        c.enabled = False
        c.last_status = f"switched off: its jobs are on the Jibe site {slug}"[:300]
        moved.append(c.slug)
    if not dry_run:
        session.commit()
    return {"checked": len(due), "added": added, "switched_off": moved,
            **({"results": {c.slug: results[c.id] for c in due}} if dry_run else {})}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=PER_RUN)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    with SessionLocal() as session:
        print(json.dumps(step(session, limit=args.limit, dry_run=args.dry_run), indent=1))


if __name__ == "__main__":
    main()
