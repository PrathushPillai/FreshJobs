"""Cornerstone OnDemand (csod.com) career sites, 2026-12-23: many US universities and colleges post on them.

A career site (`https://{corp}.csod.com/ux/ats/careersite/{site}/home?c={corp}`) carries `csod.context={...}` with
a guest token (about an hour) and the API host (`endpoints.cloud`, "https://us.api.csod.com/"). The site's own search
is `POST {cloud}rec-job-search/external/jobs` (Bearer token): 100 jobs a page, each with its title, places
(city/state/country), posting date ("12/22/2026") and the full external description, so no job page is read.

robots.txt on `{corp}.csod.com`: everything allowed, Crawl-delay 10: one page request per fetch, spaced 10 s per
host; the search requests go to the shared API host, spaced `API_SPACING` apart. No bot check seen.

IT only (titles `tech_roles.classify` doesn't call "other"). slug: "{corp}|{site}", e.g. "usm|1".
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline

PAGE_SIZE = 100
MAX_PAGES = 30
API_SPACING = 2.0
CRAWL_DELAY = 10.0
PAUSE_AFTER_REFUSAL = 300

_DETECT = (
    re.compile(r"(?<![A-Za-z0-9-])([A-Za-z0-9][A-Za-z0-9-]{0,62})\.csod\.com/ux/ats/careersite/(\d+)", re.I),
    re.compile(r"(?<![A-Za-z0-9-])([A-Za-z0-9][A-Za-z0-9-]{0,62})\.csod\.com/ats/careersite/\w+\.aspx\?[^\"'\s<>]*?"
               r"site=(\d+)", re.I),
)
PAGE_MARKER = re.compile(r"(?<![a-z0-9-])[a-z0-9][a-z0-9-]{0,62}\.csod\.com/(?:ux/)?ats/careersite", re.I)
_CONTEXT = re.compile(r"csod\.context\s*=\s*(\{.*?\});")
_API = http_util.Spacer(API_SPACING)
_host_last: dict[str, float] = {}


def detect(url: str) -> str | None:
    for pattern in _DETECT:
        m = pattern.search(url or "")
        if m and m.group(1).lower() not in ("www", "api", "us"):
            return f"{m.group(1).lower()}|{m.group(2)}"
    return None


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def site_url(corp: str, site: str) -> str:
    return f"https://{corp}.csod.com/ux/ats/careersite/{site}/home?c={corp}"


def _date(value: str | None) -> datetime | None:
    try:
        return datetime.strptime((value or "").strip(), "%m/%d/%Y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _place(loc: dict) -> str:
    """"City, ST, US" for a US place; elsewhere "City, Country" with the country spelled out, since a bare code reads
    as a US state ("Dortmund, DE" was Delaware, "MA" Massachusetts for a Moroccan bank; 2026-12-26)."""
    city, state, code = (str(loc.get(k) or "").strip() for k in ("city", "state", "country"))
    code = code.upper()
    if code in ("", "US", "USA"):
        return ", ".join(p for p in (city, state, code) if p)
    from app.pipeline.filters import US_STATES
    from app.pipeline.locations import COUNTRY_CODES
    from app.sources.comeet import MORE_COUNTRIES

    country = "GE" if code == "GE" else (COUNTRY_CODES.get(code) or MORE_COUNTRIES.get(code)
                                         or ("" if code in US_STATES else code))
    return ", ".join(p for p in (city, country) if p)


def to_job(corp: str, site: str, req: dict) -> NormalizedJob | None:
    rid, title = req.get("requisitionId"), (req.get("displayJobTitle") or "").strip()
    if not rid or not title:
        return None
    places = [p for p in (_place(loc) for loc in req.get("locations") or [] if isinstance(loc, dict)) if p]
    text = req.get("externalDescription") or ""
    return NormalizedJob(
        external_id=str(rid), title=title,
        url=f"https://{corp}.csod.com/ux/ats/careersite/{site}/home/requisition/{rid}?c={corp}",
        locations=places[:10],
        posted_at=_date(req.get("postingEffectiveDate")),
        valid_through=parse_deadline(req.get("postingExpirationDate") if req.get("postingExpirationDate") != "-" else None),
        description=html_to_text(text) if "<" in text else text.strip(),
        remote=any("remote" in p.lower() for p in places),
    )


class CornerstoneAdapter(Adapter):
    ats = "cornerstone"
    lane = "hr"
    max_concurrency = 2
    min_interval_minutes = 30

    async def _context(self, client: httpx.AsyncClient, corp: str, site: str) -> dict:
        import asyncio
        wait = _host_last.get(corp, 0) + CRAWL_DELAY - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _host_last[corp] = time.monotonic()
        resp = await client.get(site_url(corp, site), headers={"User-Agent": http_util.bot_user_agent()},
                                timeout=40, follow_redirects=True)
        if resp.status_code == 404:
            raise ValueError(f"no Cornerstone career site {corp}|{site}")
        resp.raise_for_status()
        m = _CONTEXT.search(resp.text)
        if not m:
            raise ValueError("Cornerstone page carries no csod.context")
        ctx = json.loads(m.group(1))
        if not ctx.get("token"):
            raise ValueError("Cornerstone page carries no guest token")
        return ctx

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        corp, _, site = slug.partition("|")
        if not corp or not site.isdigit():
            raise ValueError(f"bad Cornerstone slug {slug!r}")
        self._capped.discard(slug)
        ctx = await self._context(client, corp, site)
        api = ((ctx.get("endpoints") or {}).get("cloud") or "https://us.api.csod.com/").rstrip("/") + "/"
        if not re.match(r"https://[a-z0-9.-]+\.csod\.com/$", api):
            raise ValueError(f"unexpected Cornerstone API host {api!r}")
        headers = {"Authorization": f"Bearer {ctx['token']}", "csod-accept-language": ctx.get("cultureName") or "en-US",
                   "User-Agent": http_util.bot_user_agent()}
        jobs: list[NormalizedJob] = []
        total, page = None, 1
        while page <= MAX_PAGES:
            body = {"careerSiteId": int(site), "careerSitePageId": int(site), "pageNumber": page,
                    "pageSize": PAGE_SIZE, "cultureId": ctx.get("cultureID") or 1, "searchText": "",
                    "cultureName": ctx.get("cultureName") or "en-US", "states": [], "countryCodes": [], "cities": [],
                    "placeID": "", "radius": None, "postingsWithinDays": None, "customFieldCheckboxKeys": [],
                    "customFieldDropdowns": [], "customFieldRadios": []}
            await _API.wait()
            resp = await client.post(api + "rec-job-search/external/jobs", json=body, headers=headers, timeout=40)
            if resp.status_code in (403, 429):
                _API.pause(PAUSE_AFTER_REFUSAL)
            resp.raise_for_status()
            data = (resp.json() or {}).get("data") or {}
            reqs = data.get("requisitions") or []
            total = data.get("totalCount") if total is None else total
            for req in reqs:
                job = to_job(corp, site, req) if isinstance(req, dict) else None
                if job and classify(job.title) != "other":
                    jobs.append(job)
            if len(reqs) < PAGE_SIZE or (total is not None and page * PAGE_SIZE >= total):
                break
            page += 1
        else:
            self._capped.add(slug)
        return jobs

    _capped: set = set()

    def last_fetch_complete(self, slug: str) -> bool:
        return slug not in self._capped

    def ages_out(self, slug: str) -> bool:
        return slug in self._capped
