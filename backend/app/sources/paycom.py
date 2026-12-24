"""Paycom career portals (paycomonline.net), 2026-12-24: mid-size US employers' jobs.

A portal is `https://www.paycomonline.net/v4/ats/web.php/portal/{KEY}/career-page` (KEY: 32 hex characters). The page
carries a session token (`"sessionJWT":"..."`, valid ~2 h) that the portal's own script sends as the Authorization
header to `portal-applicant-tracking.us-cent.paycomonline.net`:
- `POST api/ats/job-posting-previews/search` {skip, take, filtersForQuery: {..., sortOption: "N"}} lists the jobs
  newest first with title, `locations` ("Cheyenne - North Las Vegas, NV 89030-7837"), remoteType and a short
  description, plus `jobPostingPreviewsCount`;
- `GET api/ats/job-postings/{id}` gives a job's full description, qualifications, city, salaryRange;
- `GET api/ats/company-name` the employer's name.
robots.txt disallows the search (it allows the job-postings and company-name paths); the user chose to read Paycom
anyway (2026-12-24), gently: every Paycom request waits its turn REQUEST_SPACING apart, a 403/429 pauses them all
PAUSE_AFTER_REFUSAL and ends that fetch's page reads. No bot check is answered or worked around.

IT only: titles tech_roles.classify calls "other" are never saved. New jobs get their detail (at most
DETAILS_PER_FETCH a fetch, FIRST_SCAN_MAX on a first scan); the rest are saved from the list and described later.
A list read to its count is complete.

slug: the portal KEY (upper case).
"""
from __future__ import annotations

import re
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob

PORTAL = "https://www.paycomonline.net/v4/ats/web.php/portal/{key}/career-page"
API = "https://portal-applicant-tracking.us-cent.paycomonline.net/api/ats/"
PAGE_SIZE = 100
MAX_PAGES = 30
DETAILS_PER_FETCH = 30
FIRST_SCAN_MAX = 150
REQUEST_SPACING = 1.0
PAUSE_AFTER_REFUSAL = 600.0

_PACE = http_util.Spacer(REQUEST_SPACING)
_capped: set[str] = set()

_DETECT = re.compile(r"paycomonline\.(?:net|com)/v4/ats/web\.php/(?:portal/([0-9A-Fa-f]{32})|jobs[^\"'\s]*?clientkey="
                     r"([0-9A-Fa-f]{32}))", re.I)
PAGE_MARKER = re.compile(r"paycomonline\.(?:net|com)/v4/ats/web\.php/(?:portal/[0-9A-Fa-f]{32}|jobs\?clientkey=)", re.I)
_TOKEN = re.compile(r'"sessionJWT":"([^"]+)"')
_SEARCH = {"distanceFrom": 0, "workEnvironments": [], "positionTypes": [], "educationLevels": [], "categories": [],
           "travelTypes": [], "shiftTypes": [], "otherFilters": [], "keywordSearchText": "", "location": "",
           "sortOption": "N"}


def detect(url: str) -> str | None:
    m = _DETECT.search(url or "")
    return (m.group(1) or m.group(2)).upper() if m else None


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def job_url(key: str, job_id) -> str:
    return f"https://www.paycomonline.net/v4/ats/web.php/portal/{key}/jobs/{job_id}"


def place(text: str) -> str:
    """ "Cheyenne - North Las Vegas, NV 89030-7837" -> "North Las Vegas, NV 89030-7837" (a site name first)."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if " - " in text and "," in text.rpartition(" - ")[2]:
        text = text.rpartition(" - ")[2]
    return text


def from_preview(key: str, row: dict) -> NormalizedJob | None:
    jid, title = row.get("jobId"), re.sub(r"\s+", " ", str(row.get("jobTitle") or "")).strip()
    if not jid or not title:
        return None
    loc = place(str(row.get("locations") or ""))
    remote = "remote" in str(row.get("remoteType") or "").lower()
    return NormalizedJob(external_id=str(jid), title=title, url=job_url(key, jid),
                         locations=[loc] if loc else (["United States (Remote)"] if remote else []), remote=remote)


def add_detail(job: NormalizedJob, posting: dict) -> None:
    parts = []
    for body, head in (("description", "descriptionTitle"), ("qualifications", "qualificationsTitle")):
        text = html_to_text(str(posting.get(body) or "")).strip()
        if text:
            parts.append(f"{posting.get(head) or ''}\n{text}".strip())
    if salary := str(posting.get("salaryRange") or "").strip():
        parts.append(f"Salary: {salary}")  # the text pay reader takes it from here
    if parts:
        job.description = "\n\n".join(parts)
    places = [place(str(posting.get("location") or ""))] + [place(str(p)) for p in posting.get("secondaryLocations")
                                                            or [] if isinstance(p, str)]
    places = [p for p in places if p]
    if places:
        job.locations = places


class PaycomAdapter(Adapter):
    ats = "paycom"
    lane = "hr"
    max_concurrency = 2
    min_interval_minutes = 30

    def last_fetch_complete(self, slug: str) -> bool:
        return slug not in _capped

    async def _send(self, client: httpx.AsyncClient, method: str, url: str, **kw) -> httpx.Response:
        await _PACE.wait()
        headers = {"User-Agent": http_util.bot_user_agent(), "Locale": "en-US", **kw.pop("headers", {})}
        resp = await client.request(method, url, headers=headers, timeout=45, follow_redirects=True, **kw)
        if resp.status_code in (403, 429):
            _PACE.pause(PAUSE_AFTER_REFUSAL)
        return resp

    async def session(self, client: httpx.AsyncClient, key: str) -> str:
        resp = await self._send(client, "GET", PORTAL.format(key=key))
        resp.raise_for_status()
        m = _TOKEN.search(resp.text)
        if not m:
            raise ValueError("Paycom portal page carries no session")  # never read as "no jobs"
        return m.group(1)

    async def company_name(self, client: httpx.AsyncClient, key: str) -> str:
        token = await self.session(client, key)
        resp = await self._send(client, "GET", API + "company-name", headers={"Authorization": token})
        return str(resp.json().get("companyName") or "") if resp.status_code == 200 else ""

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        key = slug.strip().upper()
        token = await self.session(client, key)
        auth = {"Authorization": token}
        found: dict[str, NormalizedJob] = {}
        listed, total, complete = 0, None, False
        for page in range(MAX_PAGES):
            resp = await self._send(client, "POST", API + "job-posting-previews/search", headers=auth,
                                    json={"skip": page * PAGE_SIZE, "take": PAGE_SIZE, "filtersForQuery": _SEARCH})
            if resp.status_code != 200:
                if page == 0:
                    resp.raise_for_status()
                    raise ValueError(f"Paycom search answered {resp.status_code}")
                break
            data = resp.json()
            rows = data.get("jobPostingPreviews")
            if rows is None:
                raise ValueError("Paycom search answer unreadable")
            total = int(data.get("jobPostingPreviewsCount") or 0)
            listed += len(rows)
            for row in rows:
                job = from_preview(key, row)
                if job and classify(job.title) != "other":
                    found.setdefault(job.external_id, job)
            if not rows or listed >= total:
                complete = True
                break
        if complete:
            _capped.discard(slug)
        else:
            _capped.add(slug)
        limit = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        for job in [j for i, j in found.items() if i not in known_ids][:limit]:
            resp = await self._send(client, "GET", API + f"job-postings/{job.external_id}", headers=auth)
            if resp.status_code in (403, 429):
                break
            if resp.status_code == 200:
                try:
                    add_detail(job, (resp.json() or {}).get("jobPosting") or {})
                except ValueError:
                    continue
        return list(found.values())
