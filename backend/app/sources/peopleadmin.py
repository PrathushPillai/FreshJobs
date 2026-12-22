"""PeopleAdmin (PowerSchool) job sites of US universities and colleges, 2026-12-21.

Each institution's site (`{name}.peopleadmin.com`, sometimes its own host) publishes every open posting in one Atom
feed, `/postings/search.atom`: the title, link, published time, department, and (where the site shows them)
`pa:location` and `pa:pay_rate_range`. A posting's page (`/postings/{id}`) lays its fields out as table rows
(City or Location, Details, Duties, Qualifications...). Universities matter here: many are cap-exempt H-1B employers.

robots.txt allows only Googlebot, LinkedIn, Facebook and Twitter (`User-Agent: * Disallow: /`); read anyway at the
user's choice (2026-12-21), gently and with FreshJobsBot's User-Agent. No bot check stood in the way.

IT only: postings whose title `tech_roles.classify` calls "other" (faculty, nursing, facilities...) are left out
before any page is read. slug: the site's host, e.g. "utah.peopleadmin.com".
"""
from __future__ import annotations

import html as htmllib
import re
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_iso

DETAILS_PER_FETCH = 60
FIRST_SCAN_MAX = 200
REQUEST_SPACING = 0.5
PAUSE_AFTER_REFUSAL = 300

_DETECT = re.compile(r"(?<![A-Za-z0-9-])([A-Za-z0-9][A-Za-z0-9-]{0,62}\.peopleadmin\.com)/postings", re.I)
PAGE_MARKER = re.compile(r"(?<![a-z0-9-])[a-z0-9][a-z0-9-]{0,62}\.peopleadmin\.com", re.I)
_ENTRY = re.compile(r"<entry>(.*?)</entry>", re.S)
_ROW = re.compile(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", re.S)
_PLACE_KEYS = re.compile(r"^(?:city|location|job location|work location|campus|campus location|primary location)\b",
                         re.I)
_SKIP_KEYS = re.compile(r"eeo|non-?discrimination|notice|special instructions|requisition|posting number|"
                        r"open date|close date|open until|quick link|type$", re.I)
_PACE = http_util.Spacer(REQUEST_SPACING)


def detect(url: str) -> str | None:
    m = _DETECT.search(url or "")
    return m.group(1).lower() if m else None


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def _tag(entry: str, name: str) -> str:
    m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", entry, re.S)
    return htmllib.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).strip() if m else ""


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def entries(xml: str) -> list[NormalizedJob]:
    jobs = []
    for e in _ENTRY.findall(xml or ""):
        link = re.search(r'<link rel="alternate"[^>]*href="([^"]+)"', e)
        title = _tag(e, "title")
        if not link or not title:
            continue
        url = htmllib.unescape(link.group(1))
        m = re.search(r"/postings/(\d+)", url)
        if not m:
            continue
        place = _tag(e, "pa:location")
        jobs.append(NormalizedJob(
            external_id=m.group(1), title=title, url=url,
            locations=[place] if place else [],
            department=_tag(e, "name"),
            posted_at=parse_iso(_tag(e, "published")),
        ))
    return jobs


def add_page(job: NormalizedJob, page: str) -> None:
    """Fill a listed posting from its page: the place (City/Location row) and the text rows as its description."""
    parts = []
    for key, value in _ROW.findall(page or ""):
        k, v = _clean(key), _clean(value)
        if not v:
            continue
        if _PLACE_KEYS.match(k) and "," in v and not any("," in p for p in job.locations):
            job.locations = [v[:200]]  # a "City, ST" row beats a bare "Campus" from the feed
        if not _SKIP_KEYS.search(k):
            parts.append(f"{k}: {v}" if len(v) < 200 else f"{k}\n{html_to_text(value)}")
    job.description = "\n\n".join(parts)


def site_city(jobs: list[NormalizedJob]) -> str:
    """The commonest "City, ST" place among the feed's postings: where a bare "Campus" is."""
    from collections import Counter
    counts = Counter(p for j in jobs for p in j.locations if "," in p)
    return counts.most_common(1)[0][0] if counts else ""


class PeopleAdminAdapter(Adapter):
    ats = "peopleadmin"
    lane = "hr"
    max_concurrency = 4
    min_interval_minutes = 30

    async def _get(self, client: httpx.AsyncClient, url: str) -> httpx.Response:
        await _PACE.wait()
        resp = await client.get(url, headers={"User-Agent": http_util.bot_user_agent()}, timeout=40,
                                follow_redirects=True)
        if resp.status_code in (403, 429):
            _PACE.pause(PAUSE_AFTER_REFUSAL)
        return resp

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        resp = await self._get(client, f"https://{slug}/postings/search.atom")
        if resp.status_code == 404:
            raise ValueError(f"no PeopleAdmin site {slug!r}")
        resp.raise_for_status()
        if "<feed" not in resp.text[:2000]:
            raise ValueError("PeopleAdmin feed is not Atom")
        every = entries(resp.text)
        jobs = [j for j in every if classify(j.title) != "other"]
        budget = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        for job in jobs:
            if job.external_id in known_ids or budget <= 0:
                continue
            budget -= 1
            try:
                page = await self._get(client, job.url)
            except httpx.HTTPError:
                continue
            if page.status_code in (403, 429):
                budget = 0
                continue
            if page.status_code == 200:
                add_page(job, page.text)
        home = site_city(every + jobs)  # pages just read count too: most feeds say only "Campus"
        for job in jobs:  # "Campus", "Main Campus", "Hybrid": the site's own city
            if not any("," in p for p in job.locations) and not job.remote:
                # PeopleAdmin hosts US colleges: with no city anywhere on the site, the job is in the US
                job.locations = [home or "United States"]
        return jobs
