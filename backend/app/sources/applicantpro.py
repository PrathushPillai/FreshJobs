"""ApplicantPro career sites (now isolved Talent Acquisition), {sub}.applicantpro.com, 2026-12-20.

Each employer's site loads its job list from one JSON request, `/core/jobs/{domainId}?getParams={...}` (the site's
own Vue component asks it; the domain id sits in the /jobs/ page): every open job with its title, place
("Idaho Falls, ID, USA"), workplace type, start and end dates and the stated pay. A job's full description comes
from the site's own `/core/jobs/{domainId}/{jobId}/job-details` request (JSON; the job page itself carries JSON-LD
only on some sites, and a cut-short description). robots.txt disallows only /admin/, /stats/
and the internal job lists. The terms reserve ApplicantPro's right to block job aggregators (the user chose to
read it anyway, 2026-12-20); we read public career pages only, at a gentle pace, with FreshJobsBot's User-Agent.

slug: the subdomain, lowercase, e.g. "systemssolutions" ({sub}.applicantpro.com), or the full host of a site on
isolved's own domain, e.g. "learnbaker.isolvedhire.com" (2026-12-24: the same platform, same /jobs/ page and JSON
requests; its subdomains don't answer under applicantpro.com, and feeds.isolvedhire.com lists ~7,600 sites).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso

DETAILS_PER_FETCH = 60   # new jobs' details read a fetch; the rest are saved bare and filled by enrichment
FIRST_SCAN_MAX = 300
REQUEST_SPACING = 0.5    # one shared host behind every subdomain
GET_PARAMS = {"isInternal": 0, "showLocation": 1, "showEmploymentType": 1, "showDate": 1, "showWorkplaceType": 1}

_NOT_BOARDS = {"www", "feeds", "static", "api", "admin", "app", "help", "support", "blog", "mail", "cdn"}
_DETECT = re.compile(r"(?<![A-Za-z0-9-])([A-Za-z0-9][A-Za-z0-9-]{0,62})\.(applicantpro|isolvedhire)\.com", re.I)
PAGE_MARKER = re.compile(r"(?<![a-z0-9-])[a-z0-9][a-z0-9-]{0,62}\.(?:applicantpro|isolvedhire)\.com", re.I)
_DOMAIN_ID = re.compile(r"domainId\s*:\s*(\d+)")
_SITE_NAME = re.compile(r'"career_site_name"\s*:\s*"([^"]*)"')

_PACE = http_util.Spacer(REQUEST_SPACING)
_domain_ids: dict[str, str] = {}


def detect(url: str) -> str | None:
    for m in _DETECT.finditer(url or ""):
        sub = m.group(1).lower()
        if sub not in _NOT_BOARDS:
            return sub if m.group(2).lower() == "applicantpro" else f"{sub}.isolvedhire.com"
    return None


def host(slug: str) -> str:
    """The site's host: a plain subdomain is on applicantpro.com, a full host (isolved's domain) is itself."""
    slug = slug.lower()
    return slug if "." in slug else f"{slug}.applicantpro.com"


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def _date(text) -> datetime | None:
    if not text:
        return None
    for fmt in ("%b %d, %Y", "%d-%b-%Y"):  # "Aug 31, 2021" in lists, "10-Dec-2026" in job details
        try:
            return datetime.strptime(str(text).strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return parse_iso(str(text))


def _place(j: dict) -> str:
    place = (j.get("jobLocation") or "").strip()
    if place:
        return re.sub(r",\s*USA$", ", United States", place)
    parts = [j.get("city"), j.get("abbreviation") or j.get("stateName"), j.get("iso3")]
    return ", ".join(str(p) for p in parts if p).replace("USA", "United States")


_PERIODS = {"per hour": "hour", "per year": "year", "per month": "month", "per week": "week", "per day": "day"}


def _money(text) -> float | None:
    try:
        value = float(str(text or "").replace(",", "").replace("$", "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def set_pay(job: NormalizedJob, j: dict) -> None:
    """The list's stated pay ("Salary", "per year", "95000", "105000"), when it gives a figure and a period."""
    period = _PERIODS.get(str(j.get("payTypeFrame") or "").strip().lower())
    low, high = _money(j.get("minSalary")), _money(j.get("maxSalary"))
    if not period or not (low or high):
        return
    job.pay_min, job.pay_max = low or high, high or low
    job.pay_period, job.pay_currency = period, "USD"


def site_name(html: str) -> str:
    m = _SITE_NAME.search(html or "")
    return json.loads(f'"{m.group(1)}"').strip() if m else ""


def from_list(slug: str, j: dict) -> NormalizedJob | None:
    if not isinstance(j, dict) or not j.get("id") or not (j.get("title") or "").strip():
        return None
    place = _place(j)
    workplace = (j.get("workplaceType") or "").lower()
    job = NormalizedJob(
        external_id=str(j["id"]),
        title=j["title"].strip(),
        url=j.get("jobUrl") or f"https://{host(slug)}/jobs/{j['id']}",
        locations=[place] if place else [],
        remote="remote" in workplace and "hybrid" not in workplace,
        department=(j.get("orgTitle") or "").strip(),
        posted_at=_date(j.get("startDateRef")),
        valid_through=None if str(j.get("untilFilled") or "0") != "0" else parse_deadline(_date(j.get("endDateRef"))),
    )
    set_pay(job, j)
    return job


def add_details(job: NormalizedJob, data: dict) -> None:
    """Fill a listed job from its job-details answer: the description (with benefits) in full."""
    if not isinstance(data, dict):
        return
    text = html_to_text(data.get("description") or data.get("advertisingDescriptionHtml") or "")
    benefits = (data.get("benefits") or "").strip()
    if benefits and benefits not in text:
        text = f"{text}\n\nBenefits: {benefits}".strip()
    job.description = text


class ApplicantProAdapter(Adapter):
    ats = "applicantpro"
    lane = "hr"
    max_concurrency = 3
    min_interval_minutes = 30

    async def _get(self, client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
        await _PACE.wait()
        return await http_util.get(client, url, headers={"User-Agent": http_util.bot_user_agent()}, **kwargs)

    async def _domain_id(self, client: httpx.AsyncClient, slug: str) -> str:
        if slug in _domain_ids:
            return _domain_ids[slug]
        resp = await self._get(client, f"https://{host(slug)}/jobs/")
        if resp.status_code == 404:
            raise ValueError(f"no ApplicantPro site {slug!r}")
        resp.raise_for_status()
        m = _DOMAIN_ID.search(resp.text)
        if not m:
            raise ValueError(f"no ApplicantPro job list on {slug!r}")
        _domain_ids[slug] = m.group(1)
        return m.group(1)

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        slug = slug.lower()
        domain = await self._domain_id(client, slug)
        resp = await self._get(client, f"https://{host(slug)}/core/jobs/{domain}",
                               params={"getParams": json.dumps(GET_PARAMS)})
        resp.raise_for_status()
        try:
            body = resp.json()
        except ValueError:
            _domain_ids.pop(slug, None)  # the site may have moved to another domain id
            raise ValueError("ApplicantPro job list is not JSON")
        if not isinstance(body, dict) or not body.get("success") or not isinstance(body.get("data"), dict):
            raise ValueError("unexpected ApplicantPro job list")
        jobs = [j for j in (from_list(slug, x) for x in body["data"].get("jobs") or []) if j]
        budget = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        for job in jobs:
            if job.external_id in known_ids or budget <= 0:
                continue
            budget -= 1
            try:
                resp = await self._get(
                    client, f"https://{host(slug)}/core/jobs/{domain}/{job.external_id}/job-details")
            except httpx.HTTPError:
                continue
            if resp.status_code == 429:
                _PACE.pause(60)
                budget = 0
                continue
            if resp.status_code == 200:
                try:
                    add_details(job, (resp.json() or {}).get("data"))
                except ValueError:
                    pass
        return jobs
