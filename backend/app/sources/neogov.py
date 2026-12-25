"""NEOGOV (governmentjobs.com, schooljobs.com), 2026-12-24: US state, county, city, school-district and college jobs.

Thousands of public employers post on NEOGOV; both sites search one shared index. `GET /jobs?...` with
`X-Requested-With: XMLHttpRequest` answers the search results as an HTML fragment, 10 jobs a page, newest first with
`sort=date&isDescendingSort=True`, each `<li class="job-item">` carrying data attributes (id "5591016-0", title,
category, employer, location, department) and a line with the type and the stated pay ("$90,000.00 - $115,200.00
Annually"). A job's page (`/jobs/{id}/{slug}`) carries a schema.org JobPosting (script type written
`application/ld&#x2B;json`): description, datePosted, validThrough, address.

What is read: the "IT and Computers" category (~900 jobs) plus a few IT keyword searches (`SEARCHES`), for jobs a
department filed under another category (software, cyber, network). Only titles tech_roles.classify doesn't call "other" are
kept. Partial scans read each search's newest pages until a page holds nothing seen before (PARTIAL_PAGES at most);
every full_scan_every-th fetch (and the first, and after a restart) reads every page, and only a full read that
reached each search's end counts as complete (closes jobs). New jobs get their page read, REQUEST_SPACING apart, at
most DETAILS_PER_FETCH a fetch (FIRST_SCAN_MAX on a first scan); the rest are saved from the list and described later.

NEOGOV's terms forbid robots; the user chose to read it anyway (2026-12-24). Read gently, with FreshJobsBot's
User-Agent; a 403 or 429 pauses every request for PAUSE_AFTER_REFUSAL and ends the fetch's page reads.

slug: "www.governmentjobs.com".
"""
from __future__ import annotations

import html
import re

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso

SEARCHES = (
    "category%5B0%5D=IT%20and%20Computers",
    # Keywords match descriptions too: "data" (1,485 jobs) and "GIS" (2,612) were mostly other work (3 of 10 IT).
    "keyword=software", "keyword=developer", "keyword=cyber", "keyword=network", "keyword=programmer",
    # 2026-12-25: 6 to 9 of the first 10 titles IT ("engineer", 1,270, was 5 of 10, mostly civil and traffic)
    "keyword=analyst", "keyword=systems", "keyword=technology", "keyword=information", "keyword=application",
    "keyword=database",
)
PAGE_SIZE = 10
PARTIAL_PAGES = 5
MAX_PAGES = 300
DETAILS_PER_FETCH = 60
FIRST_SCAN_MAX = 1200
REQUEST_SPACING = 1.0
PAUSE_AFTER_REFUSAL = 600.0

_PACE = http_util.Spacer(REQUEST_SPACING)
_seen: dict[str, set[str]] = {}
_capped: set[str] = set()

_ITEM = re.compile(r'<li class="job-item"(.*?)(?=<li class="job-item"|$)', re.S)
_ATTR = re.compile(r'data-job-([a-z-]+)="([^"]*)"')
_LINK = re.compile(r'href="(/jobs/[^"]+)"')
_TOTAL = re.compile(r"([\d,]+) jobs found")
_PAY = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*-\s*\$\s*([\d,]+(?:\.\d+)?)\s*(Annually|Hourly|Monthly|Bi-?weekly|Daily)",
                  re.I)
_PERIOD = {"annually": "year", "hourly": "hour", "monthly": "month", "daily": "day"}


def search_url(host: str, search: str, page: int) -> str:
    return f"https://{host}/jobs?{search}&sort=date&isDescendingSort=True&page={page}"


def list_jobs(host: str, text: str) -> tuple[list[NormalizedJob], int | None]:
    """The jobs of one results page and the search's total."""
    m = _TOTAL.search(text)
    total = int(m.group(1).replace(",", "")) if m else None
    jobs = []
    for block in _ITEM.findall(text):
        attrs = {k: html.unescape(v).strip() for k, v in _ATTR.findall(block)}
        jid, title = attrs.get("id"), re.sub(r"\s+", " ", attrs.get("title", "")).strip()
        link = _LINK.search(block)
        if not jid or not title or not link:
            continue
        place = re.sub(r"\s*-\s*(?:Flexible/Hybrid|Hybrid|Remote|Telework\w*)$", "", attrs.get("location", ""), flags=re.I)
        place = re.sub(r"^[^,]*\b(?:County|Parish)\s*[\u2013-]\s*", "", place)  # "Thurston County - Olympia, WA"
        job = NormalizedJob(external_id=jid, title=title, url=f"https://{host}{html.unescape(link.group(1))}",
                            locations=[place] if place else [], company_name=attrs.get("employer") or None)
        job.department = attrs.get("department") or ""
        text_only = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(block)))
        if pm := _PAY.search(text_only):
            low, high = (float(x.replace(",", "")) for x in pm.group(1, 2))
            unit = pm.group(3).lower().replace("-", "")
            period = _PERIOD.get(unit, "year")
            if unit == "biweekly":
                low, high, period = low / 2, high / 2, "week"
            if 0 < low <= high:
                job.pay_min, job.pay_max, job.pay_period, job.pay_currency = low, high, period, "USD"
        if re.search(r"\bremote\b", attrs.get("location", ""), re.I):
            job.remote = True
        jobs.append(job)
    return jobs, total


def add_page(job: NormalizedJob, page: str) -> None:
    """Fill a listed job from its page's JobPosting."""
    posting = http_util.json_ld_job(page)
    if not posting:
        return
    desc = html_to_text(html.unescape(str(posting.get("description") or ""))).strip()
    if desc:
        job.description = desc
    job.posted_at = parse_iso(posting.get("datePosted")) or job.posted_at
    job.valid_through = parse_deadline(posting.get("validThrough")) or job.valid_through
    places = http_util.ld_locations(posting)
    # The list's place often lacks the state ("Farmington Hills", "Grambling"); the page's address has it.
    if places and (not job.locations or not any("," in p for p in job.locations)):
        job.locations = places
    if job.pay_min is None:
        http_util.set_ld_pay(job, posting)


class NeogovAdapter(Adapter):
    ats = "neogov"
    aggregator = True  # every public employer posts here
    lane = "bulk"
    max_concurrency = 1
    min_interval_minutes = 60
    full_scan_every = 6

    def last_fetch_complete(self, slug: str) -> bool:
        return slug not in _capped

    async def _get(self, client: httpx.AsyncClient, url: str, ajax: bool = False) -> httpx.Response:
        await _PACE.wait()
        headers = {"User-Agent": http_util.bot_user_agent()}
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
        resp = await client.get(url, headers=headers, timeout=60, follow_redirects=True)
        if resp.status_code in (403, 429):
            _PACE.pause(PAUSE_AFTER_REFUSAL)
        return resp

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, full: bool = True,
                    known_ids=frozenset(), first_scan: bool = False, **_) -> list[NormalizedJob]:
        host = slug.strip("/") or "www.governmentjobs.com"
        seen_before = _seen.get(slug)
        read_all = full or first_scan or seen_before is None
        found: dict[str, NormalizedJob] = {}
        ids: set[str] = set()
        complete = read_all
        refused = False
        for search in SEARCHES:
            page = 1
            limit = MAX_PAGES if read_all else PARTIAL_PAGES
            while page <= limit:
                resp = await self._get(client, search_url(host, search, page), ajax=True)
                if resp.status_code != 200:
                    if not found and search == SEARCHES[0] and page == 1:
                        resp.raise_for_status()
                        raise ValueError(f"NEOGOV search answered {resp.status_code}")
                    complete = False
                    refused = resp.status_code in (403, 429)
                    break
                jobs, total = list_jobs(host, resp.text)
                if total is None and page == 1 and search == SEARCHES[0]:
                    raise ValueError("NEOGOV search answer unreadable")  # never read as "no jobs"
                new_here = False
                for job in jobs:
                    if job.external_id not in ids:
                        ids.add(job.external_id)
                        if seen_before is None or job.external_id not in seen_before:
                            new_here = True
                    if classify(job.title) != "other":
                        found.setdefault(job.external_id, job)
                if not jobs or total is None or page * PAGE_SIZE >= total:
                    break
                if not read_all and not new_here:
                    break
                page += 1
            else:
                complete = False  # hit the page limit
            if refused:
                break
        if read_all and complete:
            _capped.discard(slug)
            _seen[slug] = ids
        else:
            _capped.add(slug)
            _seen[slug] = (seen_before or set()) | ids
        # New jobs get their page (description, posted date, apply-by).
        limit = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        new = [j for i, j in found.items() if i not in known_ids]
        for job in new[:limit]:
            if refused:
                break
            try:
                resp = await self._get(client, job.url)
            except httpx.HTTPError:
                continue
            if resp.status_code in (403, 429):
                break
            if resp.status_code == 200:
                add_page(job, resp.text)
        return list(found.values())
