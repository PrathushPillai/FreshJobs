"""ADP Workforce Now recruiting career centers
(workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={cid}&ccId=...).

slug: the career center's cid (a GUID), optionally "{cid}|{ccId}" when ccId isn't the usual
"19000101_000001", e.g. "755a7d59-7228-4f58-8652-0928bf9894cc".

Verified live (Nov 2026). workforcenow.adp.com serves no robots.txt (the path redirects to ADP's
login page), so nothing is disallowed; the career center page itself reads this public JSON:
- GET /mascsr/default/careercenter/public/events/staffing/v1/job-requisitions
  ?cid=&ccId=&lang=en_US&locale=en_US&$top=20&$skip=N -> {"jobRequisitions": [{itemID,
  requisitionTitle, requisitionLocations[{address{cityName, countrySubdivisionLevel1{codeValue},
  countryCode}, nameCode{shortName}}], postDate, customFieldGroup{dateFields[PostingDate (UTC)],
  stringFields[ExternalJobID]}, workLevelCode, organizationalUnits}], "meta": {"totalNumber"}}.
  $skip is 1-based (skip=1 is the first job). No description in the list.
- GET .../job-requisitions/{itemID}?cid=&ccId=&lang=&locale= -> the same plus requisitionDescription
  (HTML), one request per new job.
A cid whose career center is switched off answers 500 {"developerMessage": "An internal server error
occurred..."}; that's reported as a failed fetch. ADP's other recruiting product (myjobs.adp.com,
ADP Recruiting Management) is a separate app and isn't covered.
"""

import asyncio
import logging
import re
import time
from collections import Counter
from collections.abc import Set
from urllib.parse import parse_qs, urlparse

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_iso
from app.sources.hr_common import outside_us

API = "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions"
BOARD = "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
DEFAULT_CCID = "19000101_000001"
PAGE_SIZE = 20
MAX_PAGES = 100
DETAIL_CONCURRENCY = 3
log = logging.getLogger(__name__)

# Paced (2026-12-08): adding 110 boards found in Common Crawl sent their first scans (every new job's description, 3 at
# a time per board, 4 boards at once) in one burst, and ADP answered 429 to 80 of 1,312 boards, old ones included,
# while each 429 was retried at once. As for Paylocity: every request goes through one Spacer; a 429 is not retried,
# pauses all ADP requests PAUSE_AFTER_429 and makes the spacing SLOWER_FACTOR slower (up to MAX_SPACING); RELAX_AFTER
# successes in a row bring it back down to FLOOR_SPACING; a fetch reads at most DETAILS_PER_FETCH descriptions (the
# rest are saved without one, and enrichment fills them in later polls), and a refused description ends that fetch's.
#
# 500s in a burst are a refusal too (2026-12-13): from 2026-12-12 06:21 UTC about half of ~1,840 ADP boards failed each
# slow pass with HTTP 500 (500-1,500 an hour), in bursts of ~370 in 3 minutes at the start of a pass, while single
# requests to the same boards a minute later answered 200 on every list page and description. A 500 comes back at once,
# so the pace never slowed and the pass raced through every due board. A lone 500 is still just a failed board (a
# switched-off career center answers 500 for good), but BURST_500 of them within BURST_WINDOW seconds pause and slow
# ADP like a 429. The floor went from 0.1 to 0.25 s, the pace the boards had when the 500s began.
REQUEST_SPACING = 0.3
FLOOR_SPACING = 0.25
PAUSE_AFTER_429 = 60.0
BURST_500 = 3
BURST_WINDOW = 60.0
SLOWER_FACTOR = 1.5
MAX_SPACING = 10.0
RELAX_AFTER = 100
RELAX_FACTOR = 0.9
DETAILS_PER_FETCH = 30
_spacer = http_util.Spacer(REQUEST_SPACING)
_pace = {"seconds": REQUEST_SPACING, "ok": 0}
_recent_500: list[float] = []


def _slow_down(why: str) -> None:
    _pace["seconds"] = min(MAX_SPACING, max(REQUEST_SPACING, _pace["seconds"]) * SLOWER_FACTOR)
    _pace["ok"] = 0
    _spacer.seconds = _pace["seconds"]
    _spacer.pause(PAUSE_AFTER_429)
    log.warning("ADP %s: pausing %.0f s, spacing now %.2f s", why, PAUSE_AFTER_429, _pace["seconds"])


def _refused(status: int) -> bool:
    """True when this answer means ADP is refusing our pace (a 429, or a burst of 500s); slows and pauses ADP then."""
    if status == 429:
        _slow_down("429")
        return True
    if status == 500:
        now = time.monotonic()
        _recent_500[:] = [t for t in _recent_500 if now - t < BURST_WINDOW] + [now]
        if len(_recent_500) >= BURST_500:
            _recent_500.clear()
            _slow_down(f"{BURST_500} HTTP 500s within {BURST_WINDOW:.0f} s")
            return True
    return False


async def _get(client: httpx.AsyncClient, url: str, params: dict, headers: dict) -> httpx.Response:
    await _spacer.wait()
    try:
        resp = await http_util.get(client, url, params=params, headers=headers, retry_statuses=(503,))
    except httpx.HTTPStatusError as e:
        e.refused = _refused(e.response.status_code)
        raise
    _pace["ok"] += 1
    if _pace["ok"] >= RELAX_AFTER and _pace["seconds"] > FLOOR_SPACING:
        _pace["seconds"] = max(FLOOR_SPACING, _pace["seconds"] * RELAX_FACTOR)
        _pace["ok"] = 0
        _spacer.seconds = _pace["seconds"]
    return resp
_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_URL = re.compile(r"https?://workforcenow\.adp\.com/mascsr/default/mdf/recruitment/recruitment\.html\?[^\s\"'<>]*", re.I)
PAGE_MARKER = re.compile(r"workforcenow\.adp\.com/mascsr/default/mdf/recruitment/recruitment\.html\?[^\"'<>]*cid=" + _GUID, re.I)


def parse_slug(slug: str) -> tuple[str, str]:
    cid, _, ccid = slug.strip().partition("|")
    if not re.fullmatch(_GUID, cid.strip()):
        raise ValueError(f"ADP slug must be a career center cid (GUID), got {slug!r}")
    return cid.strip().lower(), ccid.strip() or DEFAULT_CCID


def detect(url: str) -> str | None:
    m = _URL.match(url.replace("&amp;", "&").replace("&#038;", "&").strip())
    if not m:
        return None
    query = parse_qs(urlparse(m.group(0)).query)
    cid = (query.get("cid") or [""])[0]
    if not re.fullmatch(_GUID, cid):
        return None
    ccid = (query.get("ccId") or [DEFAULT_CCID])[0]
    return cid.lower() if ccid == DEFAULT_CCID else f"{cid.lower()}|{ccid}"


def slug_from_page(url: str, html: str) -> str | None:
    text = html.replace("&amp;", "&").replace("&#038;", "&")
    found = Counter(s for s in (detect(m.group(0)) for m in _URL.finditer(text)) if s)
    return found.most_common(1)[0][0] if found else None


def _field(req: dict, kind: str, code: str, key: str) -> str:
    for f in (req.get("customFieldGroup") or {}).get(kind) or []:
        if ((f.get("nameCode") or {}).get("codeValue")) == code:
            return f.get(key) or ""
    return ""


def _locations(req: dict) -> list[str]:
    out = []
    for loc in req.get("requisitionLocations") or []:
        addr = loc.get("address") or {}
        parts = [addr.get("cityName"), (addr.get("countrySubdivisionLevel1") or {}).get("codeValue"), addr.get("countryCode")]
        text = ", ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
        text = text or ((loc.get("nameCode") or {}).get("shortName") or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def us_only_board(meta: dict) -> bool:
    """The career center's location list (meta.links LOCATION, "Site, City, ST, US") names only US places."""
    countries = set()
    for link in meta.get("links") or []:
        if link.get("schema") != "LOCATION":
            continue
        for arg in link.get("payLoadArguments") or []:
            parts = [p.strip() for p in (arg.get("argumentValue") or "").split(",")]
            if len(parts) >= 3 and re.fullmatch(r"[A-Z]{2}", parts[-1]):
                countries.add(parts[-1])
    return countries == {"US"}


def _in_us(locations: list[str]) -> list[str]:
    """For a US-only career center: a job with no place, or only a site name ("Jerome Avenue", "Telecommute"),
    is somewhere in the US. Found 2026-12-10: 1,204 of 29,285 open ADP jobs (284 IT) had no US place and left
    the US feed; ADP leaves the address blank when the requisition's work site has none."""
    if not locations:
        return ["United States"]
    return [loc if "," in loc or re.search(r"united states|\busa?\b", loc, re.I) else f"{loc}, United States"
            for loc in locations]


class ADPAdapter(Adapter):
    ats = "adp"
    min_interval_minutes = 30
    lane = "slow"
    max_concurrency = 4

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(), **_
    ) -> list[NormalizedJob]:
        cid, ccid = parse_slug(slug)
        params = {"cid": cid, "ccId": ccid, "lang": "en_US", "locale": "en_US"}
        headers = {"Accept": "application/json"}
        listed: dict[str, dict] = {}
        total = None
        us_only = False
        for page in range(MAX_PAGES):
            resp = await _get(client, API, {**params, "$top": PAGE_SIZE, "$skip": 1 + page * PAGE_SIZE}, headers)
            data = resp.json()
            total = (data.get("meta") or {}).get("totalNumber", total)
            if page == 0:
                us_only = us_only_board(data.get("meta") or {})
            fresh = [r for r in data.get("jobRequisitions") or [] if r.get("itemID") and r["itemID"] not in listed]
            if not fresh:
                break
            listed.update((r["itemID"], r) for r in fresh)
            if total is not None and len(listed) >= total:
                break

        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
        budget = {"left": DETAILS_PER_FETCH, "refused": False}

        async def build(req: dict) -> NormalizedJob:
            item = req["itemID"]
            locations = _locations(req)
            if us_only:
                locations = _in_us(locations)
            job_id = _field(req, "stringFields", "ExternalJobID", "stringValue") or item
            job = NormalizedJob(
                external_id=item,
                title=(req.get("requisitionTitle") or "").strip(),
                url=f"{BOARD}?cid={cid}&ccId={ccid}&jobId={job_id}&lang=en_US",
                locations=locations,
                remote=any("remote" in loc.lower() for loc in locations),
                department=", ".join(
                    (u.get("nameCode") or {}).get("shortName") or "" for u in req.get("organizationalUnits") or []
                ).strip(", "),
                posted_at=parse_iso(_field(req, "dateFields", "PostingDate", "dateValue")) or parse_iso(req.get("postDate")),
            )
            if item not in known_ids and budget["left"] > 0 and not budget["refused"]:
                budget["left"] -= 1
                async with sem:
                    if budget["refused"]:
                        return job
                    try:
                        resp = await _get(client, f"{API}/{item}", params, headers)
                        job.description = html_to_text(resp.json().get("requisitionDescription") or "")
                    except httpx.HTTPStatusError as e:
                        if e.response.status_code in (429, 500):
                            budget["refused"] = True  # no more descriptions this fetch
                    except (httpx.HTTPError, ValueError):
                        pass  # listed without a description; enrichment retries later
            return job

        kept = [r for r in listed.values() if (r.get("requisitionTitle") or "").strip() and not outside_us(_locations(r))]
        return list(await asyncio.gather(*(build(r) for r in kept)))
