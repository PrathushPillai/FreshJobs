"""Paylocity recruiting job boards (recruiting.paylocity.com/recruiting/jobs/All/{guid}/{Company-Name}).

slug: the board GUID, e.g. "07da01d3-e918-4687-9c6b-b7ae0125d86d" (Meyer Distributing).

Verified live (Nov 2026); recruiting.paylocity.com has no robots.txt (404):
- The board page embeds every open job server-side as `window.pageData = {..., "Jobs": [{JobId,
  JobTitle, LocationName ("IN - Jasper"), PublishedDate (ISO with offset), Description (a
  ~100-character teaser), IsInternal, HiringDepartment, IsRemote, JobLocation{City, State, Country}}]}`,
  so one request lists the board. Internal-only postings (IsInternal) are skipped.
- /Recruiting/Jobs/Details/{JobId} carries a schema.org JobPosting as JSON-LD with the full
  description, fetched once per new job.
- /recruiting/v2/api/feed/jobs/{guid} (the embeddable widget's feed) answers {"jobs": []} for boards
  that haven't switched the widget on, so the board page is the reliable source.
"""

import json
import logging
import re
from collections import Counter
from collections.abc import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_iso
from app.sources.hr_common import outside_us

BASE = "https://recruiting.paylocity.com/Recruiting"
# Paced (2026-12-03): recruiting.paylocity.com answers 429 to bursts. With 6 boards at a time, 3 job pages each
# and every 429 retried with backoff, no Paylocity fetch finished inside the fast lane's 8-minute deadline from
# 12:41 UTC that day: 365 boards added by the ADP/Paylocity discovery pass were never scanned and the 50 that
# worked went 13 hours unchecked. Now every request (list and job pages) goes through one Spacer, a 429 is not
# retried: it pauses all Paylocity requests for PAUSE_AFTER_429 and makes the spacing SLOWER_FACTOR slower (up to
# MAX_SPACING), RELAX_AFTER successes in a row bring it back towards REQUEST_SPACING, and a fetch asks for at most
# DETAILS_PER_FETCH job pages (a refused or skipped one is saved without a description; enrichment fills it later).
# Faster when it answers (2026-12-08): 0.5 s was a fixed floor, so a poll could send at most ~960 requests; with
# 1,267 boards (382 added from Common Crawl) the hr lane cut ~670-2,700 boards short each poll while Paylocity
# answered no 429 at all. RELAX_AFTER successes in a row now bring the spacing down to FLOOR_SPACING.
# 0.15 s since 2026-12-08 15:50 UTC: at 0.25 s with 1,856 boards (the overnight Common Crawl batches) the hr lane
# still cut ~500-900 Paylocity boards short each poll, with no 429 in 12 hours.
REQUEST_SPACING = 0.5
FLOOR_SPACING = 0.15
PAUSE_AFTER_429 = 60.0
SLOWER_FACTOR = 1.5
MAX_SPACING = 10.0
RELAX_AFTER = 100
RELAX_FACTOR = 0.9
DETAILS_PER_FETCH = 60
log = logging.getLogger(__name__)
_spacer = http_util.Spacer(REQUEST_SPACING)
_pace = {"seconds": REQUEST_SPACING, "ok": 0}


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    await _spacer.wait()
    try:
        resp = await http_util.get(client, url, retry_statuses=(503,))
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:
            _pace["seconds"] = min(MAX_SPACING, max(REQUEST_SPACING, _pace["seconds"]) * SLOWER_FACTOR)
            _pace["ok"] = 0
            _spacer.seconds = _pace["seconds"]
            _spacer.pause(PAUSE_AFTER_429)
            log.warning("Paylocity 429 on %s: pausing %.0f s, spacing now %.2f s", url[len(BASE):], PAUSE_AFTER_429,
                        _pace["seconds"])
        raise
    _pace["ok"] += 1
    if _pace["ok"] >= RELAX_AFTER and _pace["seconds"] > FLOOR_SPACING:
        _pace["seconds"] = max(FLOOR_SPACING, _pace["seconds"] * RELAX_FACTOR)
        _pace["ok"] = 0
        _spacer.seconds = _pace["seconds"]
    return resp
_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_URL = re.compile(
    r"https?://recruiting\.paylocity\.com/recruiting/(?:jobs/(?:All|List)|v2/api/feed/jobs|PublicLeads/New)/(" + _GUID + ")",
    re.I,
)
PAGE_MARKER = re.compile(r"recruiting\.paylocity\.com/recruiting/(?:jobs/(?:All|List)|v2/api/feed/jobs)/" + _GUID, re.I)
_PAGE_DATA = re.compile(r"window\.pageData\s*=\s*(\{.*?\});\s*\n", re.S)


def detect(url: str) -> str | None:
    m = _URL.match(url.strip())
    return m.group(1).lower() if m else None


def slug_from_page(url: str, html: str) -> str | None:
    found = Counter(m.group(1).lower() for m in _URL.finditer(html))
    return found.most_common(1)[0][0] if found else None


def parse_board(html: str) -> list[dict]:
    m = _PAGE_DATA.search(html)
    if not m:
        raise ValueError("no Paylocity job board data in page")
    return [j for j in json.loads(m.group(1)).get("Jobs") or [] if isinstance(j, dict) and j.get("JobId")]


def _place(j: dict) -> str:
    loc = j.get("JobLocation") or {}
    parts = [loc.get("City"), loc.get("State"), loc.get("Country")]
    text = ", ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
    return text or (j.get("LocationName") or "").strip()


def page_description(html: str) -> str:
    """The description shown on a job page with no JSON-LD (2026-12-08): many accounts don't publish a JobPosting,
    so their jobs stayed undescribed and enrichment asked for the same ~3,400 pages on every check, spending the
    Paylocity pace the hr lane needed (it cut 500-1,200 boards short a poll). The text sits in the
    job-preview-details block, from its first job-listing-header ("Description", "Requirements"...) to the
    bottom apply button."""
    start = html.find('class="job-preview-details"')
    if start < 0:
        return ""
    head = html.find('class="job-listing-header"', start)
    if head < 0:
        return ""
    end = min((i for i in (html.find("preview-bottom-apply-btn", head), html.find("powered-by-paylo", head)) if i > 0),
              default=len(html))
    return html_to_text(html[html.rfind("<", 0, head):html.rfind("<", 0, end)])


class PaylocityAdapter(Adapter):
    ats = "paylocity"
    lane = "hr"  # the HR-suite lane (2026-12-06): one host per employer, see lanes.LANES
    min_interval_minutes = 15
    # ~2,550 boards (2026-12-09) don't fit in Paylocity's pace at 15 minutes each (hr polls cut ~800 short), so
    # boards that posted today stay at 15, this week 30, quiet ones 60.
    paced_by_activity = True
    max_concurrency = 6

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(), **_
    ) -> list[NormalizedJob]:
        guid = slug.strip().lower()
        if not re.fullmatch(_GUID, guid):
            raise ValueError(f"Paylocity slug must be the board GUID, got {slug!r}")
        resp = await _get(client, f"{BASE}/Jobs/All/{guid}")
        listed = [j for j in parse_board(resp.text) if not j.get("IsInternal")]
        budget = {"left": DETAILS_PER_FETCH, "refused": False}

        async def build(j: dict) -> NormalizedJob:
            job_id = str(j["JobId"])
            place = _place(j)
            job = NormalizedJob(
                external_id=job_id,
                title=(j.get("JobTitle") or "").strip(),
                url=f"{BASE}/Jobs/Details/{job_id}",
                locations=[place] if place else [],
                remote=bool(j.get("IsRemote")),
                department=(j.get("HiringDepartment") or "").strip(),
                posted_at=parse_iso(j.get("PublishedDate")),
            )
            if job_id not in known_ids and budget["left"] > 0 and not budget["refused"]:
                budget["left"] -= 1
                try:
                    detail = await _get(client, job.url)
                except httpx.HTTPError as e:
                    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429:
                        budget["refused"] = True  # ask for no more job pages this fetch
                    return job  # listed without a description; enrichment retries later
                posting = http_util.json_ld_job(detail.text)
                job.description = html_to_text(posting.get("description") or "") or page_description(detail.text)
                job.locations = http_util.ld_locations(posting) or job.locations
                http_util.set_ld_pay(job, posting)
            return job

        kept = [j for j in listed if (j.get("JobTitle") or "").strip() and not outside_us([_place(j)])]
        return [await build(j) for j in kept]  # one at a time: the Spacer sends one request at a time anyway
