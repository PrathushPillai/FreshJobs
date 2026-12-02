"""Eightfold AI career sites ({tenant}.eightfold.ai, or a company's own host such as apply.careers.microsoft.com).

slug: "{tenant}|{domain}" or "{tenant}|{domain}|{location}", e.g. "paypal|paypal.com",
"qualcomm|qualcomm.com|United States". `tenant` may also be a full host name (anything with a dot).

Eightfold serves two incompatible public APIs, and each tenant has exactly one of them (verified live,
Nov 2026): the other answers 403 ("Not authorized for PCSX" / "PCSX is not enabled for this user").
- v2: GET /api/apply/v2/jobs?domain=&start=&num=&sort_by=timestamp -> {"count", "positions": [...]},
  detail GET /api/apply/v2/jobs/{id}?domain= -> {"job_description", ...}. Used by Netflix, Bayer.
- PCSX: GET /api/pcsx/search?domain=&query=&location=&start=&sort_by=timestamp ->
  {"data": {"count", "positions": [...]}}, detail GET /api/pcsx/position_details?position_id=&domain= ->
  {"data": {"jobDescription", "publicUrl", ...}}. Used by Microsoft, PayPal, Qualcomm, Micron, Starbucks.
Both return 10 positions per page whatever `num` asks for, newest-first with sort_by=timestamp (a
"hot" job can be pinned on top). Descriptions need one request per job, made only for new IDs.
Only partial scans (the newest pages) sort: Northrop Grumman's tenant answers HTTP 405 to sorted pages past
about the 50th (311 of 362 pages, 2026-12-02), and its sorted pages overlap (jobs with equal timestamps change
order), so a full scan stopped at 69 or 603 of 3,611 jobs. Unsorted, every page answered: 3,582 distinct jobs.
"""

import asyncio
from collections.abc import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, from_epoch_ms

PAGE_SIZE = 10  # fixed by the API
MAX_PAGES = 400  # 4000 jobs
MIN_PARTIAL_PAGES = 2  # a pinned "hot" job can sit above the newest ones
MAX_PARTIAL_PAGES = 15
DETAIL_CONCURRENCY = 4
# Requests to one Eightfold host are paced, and a refusal pauses that host (2026-12-02): Northrop Grumman's tenant
# answered ~300 quick requests (about 15 a second), then 429 and 405 to everything from the address, so its first
# scan kept 64 of 3,611 jobs (a refused detail dropped the job). Now one request per REQUEST_SPACING seconds per
# host, a 429 or 405 pauses the host for PAUSE_AFTER_REFUSAL without retrying, at most DETAILS_PER_FETCH new jobs
# get their description in one fetch (enrichment asks for the rest over later polls), and a job whose description
# was refused or not asked for is still saved, without one.
REQUEST_SPACING = 1.0
PAUSE_AFTER_REFUSAL = 600.0
REFUSALS = (405, 429)
DETAILS_PER_FETCH = 300
_spacers: dict[str, http_util.Spacer] = {}


def _spacer(host: str) -> http_util.Spacer:
    sp = _spacers.get(host)
    if sp is None:
        sp = _spacers[host] = http_util.Spacer(REQUEST_SPACING)
    return sp


async def _get(client: httpx.AsyncClient, host: str, url: str, **kwargs) -> httpx.Response:
    sp = _spacer(host)
    await sp.wait()
    try:
        return await http_util.get(client, url, retry_statuses=(503,), **kwargs)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in REFUSALS:
            sp.pause(PAUSE_AFTER_REFUSAL)
        raise


def parse_slug(slug: str) -> tuple[str, str, str]:
    parts = [p.strip() for p in slug.split("|")]
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ValueError(f"Eightfold slug must look like 'tenant|domain.com[|location]', got {slug!r}")
    host = parts[0] if "." in parts[0] else f"{parts[0]}.eightfold.ai"
    return host, parts[1], parts[2] if len(parts) == 3 else ""


def clean_location(loc: str) -> str:
    """'United States, Multiple Locations, Multiple Locations' -> 'United States'."""
    parts = [p.strip() for p in loc.split(",")]
    kept = [p for p in parts if p and p.lower() != "multiple locations"]
    return ", ".join(kept)


def _epoch(value) -> object:
    return from_epoch_ms(int(value) * 1000) if value else None


class EightfoldAdapter(Adapter):
    ats = "eightfold"
    # A full scan is one request per 10 jobs (a 2,000-job tenant is 200 requests), plus one per new job.
    min_interval_minutes = 15
    full_scan_every = 8
    lane = "slow"

    def __init__(self) -> None:
        self._flavor: dict[str, str] = {}  # host -> "v2" | "pcsx", learned on first use

    def _resolve(self, slug: str) -> tuple[str, str, str]:
        return parse_slug(slug)

    # --- listing -------------------------------------------------------------------------------

    async def _page(self, client, host: str, domain: str, location: str, start: int,
                    newest_first: bool = True) -> tuple[list[dict], int]:
        flavor = self._flavor.get(host)
        sort = {"sort_by": "timestamp"} if newest_first else {}
        if flavor in (None, "pcsx"):
            try:
                resp = await _get(client, host, f"https://{host}/api/pcsx/search", params={
                    "domain": domain, "query": "", "location": location, "start": start, **sort,
                })
                data = resp.json().get("data") or {}
                self._flavor[host] = "pcsx"
                return data.get("positions") or [], data.get("count") or 0
            except httpx.HTTPStatusError as e:
                if flavor == "pcsx" or e.response.status_code not in (403, 404):
                    raise
        params = {"domain": domain, "start": start, "num": PAGE_SIZE, **sort}
        if location:
            params["location"] = location
        data = (await _get(client, host, f"https://{host}/api/apply/v2/jobs", params=params)).json()
        self._flavor[host] = "v2"
        return data.get("positions") or [], data.get("count") or 0

    async def _list(self, client, host, domain, location, full: bool, known_ids: Set[str]) -> list[dict]:
        positions: list[dict] = []
        seen: set[str] = set()
        start, total = 0, None
        for page_no in range(MAX_PAGES if full else MAX_PARTIAL_PAGES):
            page, count = await self._page(client, host, domain, location, start, newest_first=not full)
            total = count if total is None else total
            fresh = [p for p in page if p.get("id") is not None and str(p["id"]) not in seen]
            if not fresh:
                break
            seen.update(str(p["id"]) for p in fresh)
            positions += fresh
            start += PAGE_SIZE
            if start >= (total or 0):
                break
            if not full and page_no + 1 >= MIN_PARTIAL_PAGES and all(str(p["id"]) in known_ids for p in fresh):
                break
        return positions

    # --- jobs ----------------------------------------------------------------------------------

    def _summary(self, host: str, p: dict) -> NormalizedJob:
        raw = p.get("locations") or ([p["location"]] if p.get("location") else [])
        locations = list(dict.fromkeys(c for c in (clean_location(loc) for loc in raw) if c))
        path = p.get("positionUrl") or f"/careers/job/{p['id']}"
        url = p.get("canonicalPositionUrl") or p.get("publicUrl") or f"https://{host}{path}"
        work = (p.get("workLocationOption") or p.get("work_location_option") or "").lower()
        return NormalizedJob(
            external_id=str(p["id"]),
            title=(p.get("name") or p.get("posting_name") or "").strip(),
            url=url,
            locations=locations,
            remote=work == "remote" or any("remote" in loc.lower() for loc in locations),
            department=p.get("department") or "",
            posted_at=_epoch(p.get("postedTs") or p.get("t_create")),
        )

    async def _detail(self, client, host: str, domain: str, pid: str) -> dict:
        if self._flavor.get(host) == "pcsx":
            resp = await _get(client, host, f"https://{host}/api/pcsx/position_details",
                                       params={"position_id": pid, "domain": domain, "hl": "en"})
            return resp.json().get("data") or {}
        return (await _get(client, host, f"https://{host}/api/apply/v2/jobs/{pid}", params={"domain": domain})).json()

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, full: bool = True, known_ids: Set[str] = frozenset(), **_
    ) -> list[NormalizedJob]:
        host, domain, location = self._resolve(slug)
        positions = await self._list(client, host, domain, location, full, known_ids)
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
        budget = {"left": DETAILS_PER_FETCH, "refused": False}

        async def build(p: dict) -> NormalizedJob | None:
            job = self._summary(host, p)
            if job.external_id in known_ids:
                return job
            async with sem:
                # Saved without a description when over the budget or after a refusal: enrichment asks again later.
                if budget["refused"] or budget["left"] <= 0:
                    return job
                budget["left"] -= 1
                try:
                    detail = await self._detail(client, host, domain, job.external_id)
                except httpx.HTTPStatusError as e:
                    budget["refused"] = budget["refused"] or e.response.status_code in REFUSALS
                    return job
                except (httpx.HTTPError, ValueError):
                    return job
            if not detail:
                return job
            merged = self._summary(host, {**p, **detail})
            merged.description = html_to_text(detail.get("jobDescription") or detail.get("job_description") or "")
            merged.url = detail.get("publicUrl") or detail.get("canonicalPositionUrl") or job.url
            return merged

        jobs = await asyncio.gather(*(build(p) for p in positions))
        return [j for j in jobs if j is not None]
