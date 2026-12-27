"""iCIMS career portals (careers-{slug}.icims.com).

slug: the portal name in careers-{slug}.icims.com, e.g. "peraton". A full host also works
("uscareers-acme.icims.com") for portals with another prefix.

iCIMS has no public JSON API. Verified live (Nov 2026):
- /jobs/search?pr={page, 0-based}&in_iframe=1 returns the bare listing HTML (no wrapper iframe):
  job links look like https://careers-x.icims.com/jobs/{id}/{title-slug}/job?in_iframe=1, with the
  title in the link's `title="{id} - {title}"`, plus a "Page 1 of N" paginator. Layouts are
  per-portal (job cards or a table), so we only rely on the links, the paginator and nearby labels.
- Sorting by posted date isn't available on every portal, so every poll is a full listing scan
  (cheap: ~20-50 jobs a page), and only new jobs get a detail request.
- /jobs/{id}/job?in_iframe=1 embeds a schema.org JobPosting as JSON-LD (description, datePosted,
  jobLocation), which is where descriptions, dates and locations come from.
- A wrong slug answers 404; a portal that moved away from iCIMS answers 200 with a JS redirect and
  no jobs.
- Some employers send their portal's search page to their own careers page (a JS redirect, no jobs) but keep
  posting on iCIMS: Atlassian's careers-americas portal lists 105 jobs in /sitemap.xml (robots.txt points to
  it) while its search page redirects to atlassian.com. Then the sitemap's /jobs/{id}/{slug}/job links are
  the listing (complete, so closing works), and each new job's page gives the details as usual.
- Some pages carry "UNAVAILABLE" in every JSON-LD address field (Atlassian's remote jobs); the page's
  <title> ("{title} in | Careers at Remote - Americas") still names the place.
"""

import asyncio
import html as htmllib
import re
from collections.abc import Set
from urllib.parse import unquote

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso

# 20 jobs a page, so a scan reads at most 2,000 jobs. A bigger portal (Allied Universal's) lists them in no fixed order,
# so each scan saw a different 2,000 and the rest closed and reopened every hour (5,424 reopens in a day, 2026-12-13).
# A capped scan is incomplete (closes nothing), and the portal's unseen jobs close after stale_days instead.
MAX_PAGES = 100
DETAIL_CONCURRENCY = 4
# A job link is /jobs/{id}/{title}/job, or on a hub portal (one listing for several portals) /jobs/{id}/job?hub=9 on
# the other portal's host. Requiring the title part missed two thirds of International Motors' hub, so its jobs
# closed and reopened all day (230 reopens in 24 h, 2026-12-16).
_LINK = re.compile(r'<a\b[^>]*href="(https?://[^"/]+)?/jobs/(\d+)(?:/([^"/?]*))?/job[^"]*"[^>]*>(.*?)</a>', re.S | re.I)
_TITLE_ATTR = re.compile(r'title="\d+\s*-\s*([^"]*)"')
_PAGES = re.compile(r"Page\s+\d+\s+of\s+(\d+)", re.I)
_LOCATION = re.compile(r'field-label">\s*(?:Job\s+)?Locations?\s*</span>\s*<span[^>]*>\s*([^<]+?)\s*<', re.I)
_REDIRECT = re.compile(r"window\.top\.location\.href\s*=\s*'https?:", re.I)
_SITEMAP_JOB = re.compile(r"<loc>\s*https?://[^<\s]*?/jobs/(\d+)/([^<\s/]*)/job\s*</loc>", re.I)
_TITLE_PLACE = re.compile(r"<title>[^<]*\|\s*Careers at\s+([^<]+?)\s*</title>", re.I)
# New job pages read a fetch from the search pages: uncapped, a portal back after iCIMS's 7-day outage
# (2026-12-17) with hundreds of new postings would read them all in one fetch and could miss the slow lane's
# 45-minute deadline every pass; the rest stay new and are read by the next checks (newest listed first).
DETAILS_PER_FETCH = 150
SITEMAP_DETAILS_PER_FETCH = 100  # new job pages read a fetch from a sitemap (Hackensack Meridian lists 1,430)
_CARD_SPLIT = re.compile(r'(?=<(?:li|div|tr)\b[^>]*class="[^"]*(?:iCIMS_JobCardItem|iCIMS_JobListingRow)[^"]*")', re.I)


def host_for(slug: str) -> str:
    slug = slug.strip().lower()
    return slug if "." in slug else f"careers-{slug}.icims.com"


def parse_listing(html: str) -> tuple[list[dict], int]:
    """([{id, title, location}], page count) from a /jobs/search?in_iframe=1 page."""
    cards = _CARD_SPLIT.split(html)
    if len(cards) <= 1:
        cards = [html]
    jobs: dict[str, dict] = {}
    for card in cards:
        location_match = _LOCATION.search(card)
        for m in _LINK.finditer(card):
            job_id, inner = m.group(2), m.group(4)
            if job_id in jobs:
                continue
            attr = _TITLE_ATTR.search(m.group(0))
            title = htmllib.unescape(attr.group(1)).strip() if attr else html_to_text(inner)
            title = re.sub(r"^External Job Posting Title\s*|^Job Title\s*", "", title).strip()
            if not title:
                continue
            jobs[job_id] = {
                "id": job_id,
                "title": title,
                "location": htmllib.unescape(location_match.group(1)).strip() if location_match else "",
            }
    pages = max((int(n) for n in _PAGES.findall(html)), default=1)
    return list(jobs.values()), pages


class ICIMSAdapter(Adapter):
    ats = "icims"
    min_interval_minutes = 30
    lane = "slow"

    def __init__(self) -> None:
        self._capped: dict[str, bool] = {}

    def last_fetch_complete(self, slug: str) -> bool:
        return not self._capped.get(slug, False)

    def ages_out(self, slug: str) -> bool:
        return self._capped.get(slug, False)

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, full: bool = True, known_ids: Set[str] = frozenset(), **_
    ) -> list[NormalizedJob]:
        host = host_for(slug)
        base = f"https://{host}"
        listed: dict[str, dict] = {}
        pages = 1
        page = 0
        details_left = DETAILS_PER_FETCH
        while page < min(pages, MAX_PAGES):
            resp = await http_util.get(client, f"{base}/jobs/search", params={"pr": page, "in_iframe": 1, "ss": 1})
            jobs, pages = parse_listing(resp.text)
            if page == 0 and not jobs and _REDIRECT.search(resp.text):
                listed = await self._from_sitemap(client, base)
                pages = page = 0
                details_left = SITEMAP_DETAILS_PER_FETCH
                break
            fresh = [j for j in jobs if j["id"] not in listed]
            if not fresh:
                break
            listed.update((j["id"], j) for j in fresh)
            page += 1
        # Incomplete whenever pages were left unread: the 100-page cap, or a page with nothing new before the end
        # (results in no fixed order; code review 2026-12-13). Such a scan closes nothing; its jobs age out.
        self._capped[slug] = page < pages

        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def build(j: dict) -> NormalizedJob | None:
            location = j["location"]
            job = NormalizedJob(
                external_id=j["id"],
                title=j["title"],
                url=f"{base}/jobs/{j['id']}/job",
                locations=[location] if location else [],
                remote="remote" in location.lower(),
            )
            if j["id"] in known_ids:
                return job
            nonlocal details_left
            if details_left <= 0:
                return None  # still new next poll
            details_left -= 1
            async with sem:
                try:
                    resp = await http_util.get(client, f"{base}/jobs/{j['id']}/job", params={"in_iframe": 1})
                except httpx.HTTPError:
                    return None  # still new next poll
            posting = http_util.json_ld_job(resp.text)
            if not posting:
                return None
            locations = http_util.ld_locations(posting)
            job.title = htmllib.unescape(posting.get("title") or job.title).strip()
            job.description = html_to_text(htmllib.unescape(posting.get("description") or ""))
            if not locations and (m := _TITLE_PLACE.search(resp.text)):
                locations = [htmllib.unescape(m.group(1)).strip()]
            job.locations = locations or job.locations
            job.posted_at = parse_iso(posting.get("datePosted"))
            job.valid_through = parse_deadline(posting.get("validThrough"))  # mostly datePosted + 1 year: dropped
            job.department = posting.get("occupationalCategory") or ""
            http_util.set_ld_pay(job, posting)
            job.remote = job.remote or posting.get("jobLocationType") == "TELECOMMUTE"
            if posting.get("url"):
                job.url = posting["url"]
            return job

        jobs = await asyncio.gather(*(build(j) for j in listed.values()))
        return [j for j in jobs if j is not None]

    async def _from_sitemap(self, client: httpx.AsyncClient, base: str) -> dict[str, dict]:
        """{id: {id, title, location}} from the portal's /sitemap.xml, for portals whose search page redirects
        away. Titles come from the link (only used until the job page is read); places from the job page."""
        try:
            resp = await http_util.get(client, f"{base}/sitemap.xml")
        except httpx.HTTPStatusError:
            return {}
        out: dict[str, dict] = {}
        for job_id, slug in _SITEMAP_JOB.findall(resp.text):
            title = unquote(slug).replace("-", " ").strip()
            out.setdefault(job_id, {"id": job_id, "title": title[:1].upper() + title[1:], "location": ""})
        return out  # empty: "ok (0 open)", which the Jibe step (icims_jibe) looks for
