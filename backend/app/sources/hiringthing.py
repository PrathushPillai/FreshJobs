"""HiringThing and its white-label brands (2026-12-20): one multi-employer source for ~2,700 small US employers.

HiringThing hosts career pages for its own customers ({company}.hiringthing.com) and for payroll and PEO partners'
customers under their brands (prismhr-hire.com, exponentats.com, evercruitingats.com, verahr-hiring.com,
oasisrecruit.com, viewpointhr-ats.com, checkwritersrecruit.com, gnahiring.com, rippling-ats.com...). One public S3
sitemap index lists a sitemap per customer, each listing its open postings (`https://{sub}.{brand}/job/{id}/{title}`),
~19,900 in all (2026-12-20; ~970 with a title that may be IT); job pages carry JSON-LD (title, hiringOrganization, address, datePosted). robots.txt (every brand
host points to the same sitemap) disallows only /admin; the terms of use have no robot, crawling or scraping clause.

IT only: the title in the link is classified first (tech_roles.classify) and only postings that aren't clearly
non-IT are kept, so the ~98% that are trades, care and retail jobs are never saved. New ones get their page read
(at most DETAILS_PER_FETCH a fetch, REQUEST_SPACING apart; a first scan reads them all), and known ones are listed
from the sitemaps without a request. A sitemap that can't be read fails the fetch, so nothing is wrongly closed.

slug: "hiringthing".
"""
from __future__ import annotations

import asyncio
import gzip
import re
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso

INDEX = "https://s3.amazonaws.com/applicant-tracking-production-sitemap-us-east-1/sitemaps/applicant-tracking_sitemap.xml"
DETAILS_PER_FETCH = 300
FIRST_SCAN_MAX = 3000
REQUEST_SPACING = 0.5  # job pages, across every customer host (one backend)
SITEMAP_CONCURRENCY = 6  # the per-customer sitemaps are S3 files
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_JOB = re.compile(r"^https://([a-z0-9-]+)\.([a-z0-9.-]+)/job/(\d+)/([a-z0-9-]*)/?$", re.I)


def title_from_slug(words: str) -> str:
    return re.sub(r"\s+", " ", (words or "").replace("-", " ")).strip()


def postings(xml: str) -> list[tuple[str, str, str]]:
    """[(url, id, title from the link)] in one customer's sitemap."""
    out = []
    for url in _LOC.findall(xml or ""):
        m = _JOB.match(url)
        if m:
            out.append((url, m.group(3), title_from_slug(m.group(4))))
    return out


def from_page(url: str, job_id: str, html: str) -> NormalizedJob | None:
    posting = http_util.json_ld_job(html)
    title = (posting.get("title") or "").strip()
    org = posting.get("hiringOrganization") or {}
    employer = ((org.get("name") if isinstance(org, dict) else "") or "").strip()
    if not title or not employer:
        return None
    job = NormalizedJob(
        external_id=job_id,
        title=title,
        url=url,
        locations=[p for p in http_util.ld_locations(posting) if p],
        remote=str(posting.get("jobLocationType") or "").upper() == "TELECOMMUTE",
        description=html_to_text(posting.get("description") or ""),
        posted_at=parse_iso(posting.get("datePosted")),
        company_name=employer,
        valid_through=parse_deadline(posting.get("validThrough")),
    )
    http_util.set_ld_pay(job, posting)
    return job


class HiringThingAdapter(Adapter):
    ats = "hiringthing"
    aggregator = True
    lane = "bulk"  # 2,700 sitemap files a scan, and a first scan's page reads (~15 min)
    max_concurrency = 1
    min_interval_minutes = 360

    async def _sitemap(self, client: httpx.AsyncClient, url: str, sem: asyncio.Semaphore) -> list:
        async with sem:
            resp = await http_util.get(client, url)
            resp.raise_for_status()  # a customer's sitemap missing: fail the fetch, close nothing
        body = resp.content
        if body[:2] == b"\x1f\x8b":
            body = gzip.decompress(body)
        return postings(body.decode("utf-8", "replace"))

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        headers = {"User-Agent": http_util.bot_user_agent()}
        index = await http_util.get(client, INDEX, headers=headers)
        index.raise_for_status()
        maps = _LOC.findall(index.text)
        if not maps:
            raise ValueError("HiringThing's sitemap index lists no customers")  # never read as "no jobs"
        sem = asyncio.Semaphore(SITEMAP_CONCURRENCY)
        listed: dict[str, tuple[str, str]] = {}
        for rows in await asyncio.gather(*(self._sitemap(client, m, sem) for m in maps)):
            for url, job_id, title in rows:
                if classify(title) != "other":  # IT only: the rest are never saved
                    listed.setdefault(job_id, (url, title))
        jobs = [NormalizedJob(external_id=i, title=t, url=u) for i, (u, t) in listed.items() if i in known_ids]
        if not await http_util.robots_allows(client, "https://jobs.hiringthing.com", "/job/"):
            return jobs
        pace = http_util.Spacer(REQUEST_SPACING)
        limit = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        for job_id, (url, _title) in [(i, v) for i, v in listed.items() if i not in known_ids][:limit]:
            await pace.wait()
            try:
                page = await http_util.get(client, url, headers=headers)
            except httpx.HTTPError:
                continue
            if page.status_code == 200 and (job := from_page(url, job_id, page.text)):
                jobs.append(job)
        return jobs
