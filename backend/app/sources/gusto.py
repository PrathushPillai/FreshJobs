"""Gusto Hiring (jobs.gusto.com), 2026-12-19: one multi-employer source for small US companies that hire through Gusto.

The sitemap (https://jobs.gusto.com/sitemap.xml, ~1,100 postings) lists every open posting, /postings/{employer}-{title}-
{uuid}; each page carries JSON-LD (title, hiringOrganization, address, datePosted, validThrough, baseSalary).
robots.txt allows everything but /login/* and asks for Crawl-delay: 1; the terms forbid scraping only through
administrator logins. The employer and title can't be split from the URL, so a posting is saved once its page is read:
at most DETAILS_PER_FETCH new pages a fetch, CRAWL_DELAY apart. Known postings are listed from the sitemap without a
request (the save step keeps their saved title and employer).

slug: "jobs.gusto.com".
"""
from __future__ import annotations

import re
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso

HOST = "https://jobs.gusto.com"
SITEMAP = f"{HOST}/sitemap.xml"
DETAILS_PER_FETCH = 150
FIRST_SCAN_MAX = 1500
CRAWL_DELAY = 1.0
_POSTING = re.compile(r"<loc>\s*(https://jobs\.gusto\.com/postings/([a-z0-9-]+?)-"
                      r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}))\s*</loc>", re.I)


def parse_sitemap(xml: str) -> list[tuple[str, str, str]]:
    """[(url, words, uuid)] for every posting."""
    return list(dict.fromkeys(_POSTING.findall(xml or "")))


def from_page(url: str, uuid: str, html: str) -> NormalizedJob | None:
    posting = http_util.json_ld_job(html)
    title = (posting.get("title") or "").strip()
    org = posting.get("hiringOrganization") or {}
    employer = (org.get("name") if isinstance(org, dict) else "") or ""
    if not title or not employer.strip():
        return None
    job = NormalizedJob(
        external_id=uuid,
        title=title,
        url=url,
        locations=[p for p in http_util.ld_locations(posting) if p],
        remote=str(posting.get("jobLocationType") or "").upper() == "TELECOMMUTE",
        description=html_to_text(posting.get("description") or ""),
        posted_at=parse_iso(posting.get("datePosted")),
        company_name=employer.strip(),
        valid_through=parse_deadline(posting.get("validThrough")),
    )
    http_util.set_ld_pay(job, posting)
    return job


class GustoAdapter(Adapter):
    ats = "gusto"
    aggregator = True
    lane = "bulk"  # a first scan reads every page, ~19 min at the crawl delay (the bulk lane allows 30)
    max_concurrency = 1
    min_interval_minutes = 60

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_
                    ) -> list[NormalizedJob]:
        headers = {"User-Agent": http_util.bot_user_agent()}
        if not await http_util.robots_allows(client, HOST, "/postings/"):
            raise ValueError("jobs.gusto.com's robots.txt disallows /postings/")
        resp = await http_util.get(client, SITEMAP, headers=headers)
        resp.raise_for_status()
        listed = parse_sitemap(resp.text)
        if not listed:
            raise ValueError("no postings in jobs.gusto.com's sitemap")  # never read as "no jobs": closes nothing
        jobs = [NormalizedJob(external_id=uuid, title=words.replace("-", " "), url=url)
                for url, words, uuid in listed if uuid in known_ids]
        # A first scan reads them all (FIRST_SCAN_MAX): read in batches, the old postings would arrive over later polls
        # as "new" and flood the newest-found list.
        limit = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        pace = http_util.Spacer(CRAWL_DELAY)  # request starts CRAWL_DELAY apart: ~19 min for a first scan, not ~25
        for url, _words, uuid in [row for row in listed if row[2] not in known_ids][:limit]:
            await pace.wait()
            try:
                page = await http_util.get(client, url, headers=headers)
            except httpx.HTTPError:
                continue
            if page.status_code != 200:
                continue
            if job := from_page(url, uuid, page.text):
                jobs.append(job)
        return jobs
