"""UKG Pro Recruiting (UltiPro) job boards, 2026-12-21.

Each employer's board is `https://{host}/{tenant}/JobBoard/{board guid}/` on recruiting.ultipro.com,
recruiting2.ultipro.com or `{name}.rec.pro.ukg.net`. The board page loads its list from one JSON POST,
`.../JobBoardView/LoadSearchResults` (Top/Skip paging, newest first): every open job with its title, places (street
address, city, state, country), posted date, category and JobLocationType (0 on site, 1 hybrid, 2 remote). A job's
page (`.../OpportunityDetail?opportunityId=`) carries the whole posting as
`CandidateOpportunityDetail({...})`, description included.

robots.txt disallows the list request (`*/JobBoardView`); read anyway at the user's choice (2026-12-21: "i dont
mind if we get blocked"). No bot check guards it. We read gently, with FreshJobsBot's User-Agent, and stop on a
refusal.

slug: "{host}/{tenant}/{board guid}", e.g. "recruiting2.ultipro.com/MIL1017/f54234e9-dfde-b183-fd20-4fbdb19cba7a".
"""
from __future__ import annotations

import json
import re
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_iso

PAGE_SIZE = 50
MAX_PAGES = 40            # 2,000 jobs; a board past that is read incompletely (closes nothing)
DETAILS_PER_FETCH = 40    # new jobs' pages read a fetch; the rest are saved bare and filled by enrichment
FIRST_SCAN_MAX = 200
REQUEST_SPACING = 1.0     # every UKG board shares a few hosts
PAUSE_AFTER_REFUSAL = 300

_HOST = r"(?:recruiting\d*\.ultipro\.com|[a-z0-9][a-z0-9-]{0,62}\.rec\.pro\.ukg\.net)"
_DETECT = re.compile(rf"({_HOST})/([A-Za-z0-9]{{2,40}})/JobBoard/([0-9a-fA-F-]{{36}})", re.I)
PAGE_MARKER = re.compile(rf"(?<![a-z0-9-]){_HOST}/[A-Za-z0-9]{{2,40}}/JobBoard/[0-9a-f-]{{36}}", re.I)
_DETAIL = re.compile(r"CandidateOpportunityDetail\(")

_PACE = http_util.Spacer(REQUEST_SPACING)
REMOTE = 2


def detect(url: str) -> str | None:
    m = _DETECT.search(url or "")
    return f"{m.group(1).lower()}/{m.group(2)}/{m.group(3).lower()}" if m else None


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def board_url(slug: str) -> str:
    host, tenant, board = slug.split("/", 2)
    return f"https://{host}/{tenant}/JobBoard/{board}"


def _search_body(skip: int) -> dict:
    return {"opportunitySearch": {"Top": PAGE_SIZE, "Skip": skip, "QueryString": "",
                                  "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate",
                                               "Ascending": False}], "Filters": []},
            "matchCriteria": {"PreferredJobs": [], "Educations": [], "LicenseAndCertifications": [], "Skills": [],
                              "hasNoLicenses": False, "SkippedSkills": []}}


def _place(loc: dict) -> str:
    addr = loc.get("Address") or {}
    state = (addr.get("State") or {})
    country = (addr.get("Country") or {})
    code = (country.get("Code") or "").upper()
    country_name = "United States" if code in ("USA", "US") else (country.get("Name") or "")
    parts = [addr.get("City"), state.get("Code") or state.get("Name"), country_name]
    text = ", ".join(str(p).strip() for p in parts if p and str(p).strip())
    return text or (loc.get("LocalizedName") or "").strip()


def from_list(slug: str, o: dict) -> NormalizedJob | None:
    if not isinstance(o, dict) or not o.get("Id") or not (o.get("Title") or "").strip():
        return None
    places = []
    for loc in o.get("Locations") or []:
        if isinstance(loc, dict) and (p := _place(loc)) and p not in places:
            places.append(p)
    return NormalizedJob(
        external_id=str(o["Id"]).lower(),
        title=o["Title"].strip(),
        url=f"{board_url(slug)}/OpportunityDetail?opportunityId={o['Id']}",
        locations=places,
        remote=o.get("JobLocationType") == REMOTE,
        department=(o.get("JobCategoryName") or "").strip(),
        posted_at=parse_iso(o.get("PostedDate")),
    )


def detail_data(html: str) -> dict | None:
    """The posting a job page carries as CandidateOpportunityDetail({...})."""
    m = _DETAIL.search(html or "")
    if not m:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(html, m.end())
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class UKGAdapter(Adapter):
    ats = "ukg"
    lane = "slow"           # one request per new job
    max_concurrency = 2
    min_interval_minutes = 30

    async def _request(self, client: httpx.AsyncClient, method: str, url: str, **kwargs) -> httpx.Response:
        await _PACE.wait()
        headers = {"User-Agent": http_util.bot_user_agent(), **kwargs.pop("headers", {})}
        resp = await client.request(method, url, headers=headers, timeout=30, **kwargs)
        if resp.status_code in (403, 429):
            _PACE.pause(PAUSE_AFTER_REFUSAL)
        return resp

    def last_fetch_complete(self, slug: str) -> bool:
        return slug not in self._capped

    def ages_out(self, slug: str) -> bool:
        return slug in self._capped  # a cut-short read: unseen jobs close after stale_days

    def __init__(self) -> None:
        super().__init__()
        self._capped: set[str] = set()

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        base = board_url(slug)
        jobs: list[NormalizedJob] = []
        seen: set[str] = set()
        self._capped.discard(slug)
        total = None
        for page in range(MAX_PAGES):
            resp = await self._request(client, "POST", f"{base}/JobBoardView/LoadSearchResults",
                                       json=_search_body(page * PAGE_SIZE))
            if resp.status_code == 404:
                raise ValueError(f"no UKG board {slug!r}")
            resp.raise_for_status()
            try:
                body = resp.json()
            except ValueError:
                raise ValueError("UKG job list is not JSON")
            if not isinstance(body, dict) or not isinstance(body.get("opportunities"), list):
                raise ValueError("unexpected UKG job list")
            total = body.get("totalCount") if isinstance(body.get("totalCount"), int) else total
            batch = [j for j in (from_list(slug, o) for o in body["opportunities"]) if j]
            for job in batch:
                if job.external_id not in seen:
                    seen.add(job.external_id)
                    jobs.append(job)
            if len(body["opportunities"]) < PAGE_SIZE or (total is not None and len(seen) >= total):
                break
        else:
            self._capped.add(slug)
        if total is not None and len(seen) < total:
            self._capped.add(slug)
        budget = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        for job in jobs:
            if job.external_id in known_ids or budget <= 0:
                continue
            budget -= 1
            try:
                resp = await self._request(client, "GET", job.url)
            except httpx.HTTPError:
                continue
            if resp.status_code in (403, 429):
                budget = 0  # refused: the rest wait for enrichment
                continue
            if resp.status_code != 200:
                continue
            data = detail_data(resp.text)
            if data:
                job.description = html_to_text(data.get("Description") or "")
                job.posted_at = parse_iso(data.get("PostedDate")) or job.posted_at
        return jobs
