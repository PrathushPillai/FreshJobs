"""Kenexa BrassRing (IBM/Infinite) Talent Gateway career sites, 2026-12-22.

A site is `https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid={client}&siteid={site}`. Its home page
carries what the search needs: the anti-forgery token (`__RequestVerificationToken`, sent as the `RFT` header), the
session value (`#CookieValue`) and the site's settings (`#searchResults`: total count, the keyword/location fields,
which form fields hold the place). The site's own script then posts:

- `POST /TgNewUI/Search/Ajax/MatchedJobs` for page 1, and
- `POST /TgNewUI/Search/Ajax/ProcessSortAndShowMoreJobs` with `pageNumber` and `SortType` "LastUpdated" for the rest,

50 jobs a page, each with its fields as "Questions": reqid, jobtitle, the full jobdescription (HTML), lastupdated
("22-Dec-2026") and the client's own formtext fields (the place is one of them, e.g. "108 WILMOT ROAD,DEERFIELD,IL
60015"). So one request reads 50 jobs with descriptions, and no job page is needed.

No robots.txt (404); no bot check stood in the way of FreshJobsBot's User-Agent.

IT only: jobs whose title `tech_roles.classify` calls "other" are left out (big retailers list 20,000 store jobs).
Partial scans read the newest pages until one holds only jobs seen before (in memory, per process); every
`full_scan_every`-th poll reads every page, and only that closes jobs.

slug: "{host}|{partnerid}|{siteid}", e.g. "sjobs.brassring.com|26336|5014".
"""
from __future__ import annotations

import html as htmllib
import json
import re
from datetime import datetime, timezone
from typing import Set

import httpx

from app.pipeline.locations import parse_locations
from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob

PAGE_SIZE = 50
MAX_PAGES = 600  # 30,000 jobs
PARTIAL_PAGES = 10
REQUEST_SPACING = 1.0
PAUSE_AFTER_REFUSAL = 300

_DETECT = re.compile(r"(?<![A-Za-z0-9-])((?:[A-Za-z0-9-]{1,63}\.)?brassring\.com)/[^\"'\s<>]{0,300}?"
                     r"partnerid=(\d{1,9})[^\"'\s<>]{0,300}?siteid=(\d{1,9})", re.I)
PAGE_MARKER = re.compile(r"(?<![a-z0-9-])[a-z0-9-]{1,63}\.brassring\.com", re.I)
_TOKEN = re.compile(r'name="__RequestVerificationToken" type="hidden" value="([^"]+)"')
_COOKIE = re.compile(r'id="CookieValue" type="hidden" value="([^"]*)"')
_SETTINGS = re.compile(r'id="searchResults" type="hidden" value="([^"]*)"')
_STREET = re.compile(r"^\s*\d")
_PACE = http_util.Spacer(REQUEST_SPACING)

# Every reqid each site listed (IT or not), per process: a partial scan stops at a page with nothing new.
_seen: dict[str, set[str]] = {}
_capped: set[str] = set()


def detect(url: str) -> str | None:
    m = _DETECT.search(htmllib.unescape(url or ""))
    if not m:
        return None
    host = m.group(1).lower()
    if host == "brassring.com":
        host = "sjobs.brassring.com"
    return f"{host}|{m.group(2)}|{m.group(3)}"


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def parse_slug(slug: str) -> tuple[str, str, str]:
    parts = slug.split("|")
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        raise ValueError(f"not a BrassRing slug: {slug!r}")
    return parts[0], parts[1], parts[2]


def home_url(slug: str) -> str:
    host, partner, site = parse_slug(slug)
    return f"https://{host}/TGnewUI/Search/Home/Home?partnerid={partner}&siteid={site}"


def site_settings(page: str) -> dict:
    """The home page's token, session value and settings; raises ValueError when they're missing."""
    token, cookie, settings = _TOKEN.search(page or ""), _COOKIE.search(page or ""), _SETTINGS.search(page or "")
    if not token or not settings:
        raise ValueError("not a BrassRing search page")
    try:
        data = json.loads(htmllib.unescape(settings.group(1)))
    except ValueError:
        raise ValueError("BrassRing settings unreadable")
    return {"token": token.group(1), "cookie": htmllib.unescape(cookie.group(1)) if cookie else "", "data": data}


def site_name(page: str) -> str:
    """The client's own name, for naming a new board."""
    try:
        name = (site_settings(page)["data"].get("TalentSuiteClientName") or "").strip()
    except ValueError:
        name = ""
    if not name:  # the page title: "Search Jobs at | GardaWorld"
        m = re.search(r"<title[^>]*>([^<]*)</title>", page or "")
        if m and "|" in m.group(1):
            name = htmllib.unescape(m.group(1).rsplit("|", 1)[1]).strip()
    return name


def _place(value: str) -> str:
    """'108 WILMOT ROAD,DEERFIELD,IL 60015' -> 'DEERFIELD, IL 60015' (a street address before the city dropped)."""
    parts = [p.strip() for p in re.split(r"[,;]", value or "") if p.strip()]
    if len(parts) >= 3 and _STREET.match(parts[0]):
        parts = parts[1:]
    return ", ".join(parts)


def _date(value: str) -> datetime | None:
    try:
        d = datetime.strptime((value or "").strip(), "%d-%b-%Y")
    except ValueError:
        return None
    return datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc)


def _text(value: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def _join_place(values: list[str]) -> str:
    """A client's separate place fields as one "City, Region" place: ["California", "Adelanto"] ->
    "Adelanto, California" (a value that names only a state or country goes last)."""
    cities, regions = [], []
    for v in values:
        places = parse_locations(v)
        (regions if places and all(p.city is None for p in places) else cities).append(v)
    return ", ".join(cities + regions)


def job_from(raw: dict, layout: dict | list) -> NormalizedJob | None:
    """One listed job. `layout` (from `_layout`) names the client's own fields: the title it shows (Deltek's
    formtext4 "Partner Support Services Specialist", not the internal jobtitle "Mgr, Support Services"), its
    description and its place fields."""
    if isinstance(layout, list):
        layout = {"place_fields": layout}
    fields = {(q.get("QuestionName") or "").lower(): (q.get("Value") or "") for q in raw.get("Questions") or []}
    rid = fields.get("reqid", "").strip()
    title = _text(fields.get(layout.get("title") or "", "")) or _text(fields.get("jobtitle", ""))
    if not rid or not title:
        return None
    places = []
    location_fields = [f for f in layout.get("location_fields") or [] if _text(fields.get(f, ""))]
    if location_fields:
        joined = _place(_join_place([_text(fields[f]) for f in location_fields]))
        if joined and len(joined) < 200 and parse_locations(joined):
            places.append(joined)
    if not places:
        place_fields = layout.get("place_fields") or []
        for name in place_fields + sorted(k for k in fields if k.startswith("formtext") and k not in place_fields):
            if name in (layout.get("title"), layout.get("summary")):
                continue
            value = _place(_text(fields.get(name, "")))
            # a comma: "City, ST"; a bare word is more often the client's name ("Walgreens" parses as a city)
            if value and "," in value and len(value) < 200 and parse_locations(value):
                places.append(value)
                break
    text = " ".join([title] + places).lower()
    summary = fields.get(layout.get("summary") or "", "") or fields.get("jobdescription") or ""
    return NormalizedJob(
        external_id=rid, title=title, url=raw.get("Link") or "",
        locations=places, remote="remote" in text,
        description=html_to_text(summary),
        posted_at=_date(fields.get("lastupdated", "")),
    )


def _layout(data: dict) -> dict:
    shown = data.get("JobFieldsToDisplay") or {}
    title = shown.get("JobTitle")
    summary = shown.get("Summary")
    locs = [f.strip().lower() for f in (data.get("LocationCustomSolrFields") or "").split(",") if f.strip()]
    return {"title": title.lower() if isinstance(title, str) else "",
            "summary": summary.lower() if isinstance(summary, str) else "",
            "location_fields": locs, "place_fields": _place_fields(data)}


def _place_fields(data: dict) -> list[str]:
    shown = data.get("JobFieldsToDisplay") or {}
    out = []
    for key, value in shown.items():
        if key in ("JobTitle", "Summary"):
            continue
        for v in value if isinstance(value, list) else [value]:
            v = (v or "").lower()
            if v and v not in ("autoreq", "reqid", "jobtitle", "jobdescription", "lastupdated") and v not in out:
                out.append(v)
    return out


class BrassRingAdapter(Adapter):
    ats = "brassring"
    lane = "slow"
    max_concurrency = 2
    min_interval_minutes = 60
    full_scan_every = 6

    def last_fetch_complete(self, slug: str) -> bool:
        return slug not in _capped

    async def _send(self, client: httpx.AsyncClient, method: str, url: str, **kw) -> httpx.Response:
        await _PACE.wait()
        headers = {"User-Agent": http_util.bot_user_agent(), **kw.pop("headers", {})}
        resp = await client.request(method, url, headers=headers, timeout=60, follow_redirects=True, **kw)
        if resp.status_code in (403, 429):
            _PACE.pause(PAUSE_AFTER_REFUSAL)
        return resp

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, full: bool = True,
                    known_ids: Set[str] = frozenset(), first_scan: bool = False, **_) -> list[NormalizedJob]:
        host, partner, site = parse_slug(slug)
        resp = await self._send(client, "GET", home_url(slug))
        resp.raise_for_status()
        s = site_settings(resp.text)
        data = s["data"]
        layout = _layout(data)
        # The site's default country: 223 is the United States (Walgreens', Boston Children's). Boston Children's
        # list carries no place at all, so its jobs would never reach the US feed.
        us_site = str((data.get("ClientSettings") or {}).get("DefCountryId") or "") == "223"
        base = {"partnerId": partner, "siteId": site, "keyword": "", "location": "",
                "keywordCustomSolrFields": data.get("KeywordCustomSolrFields") or "",
                "locationCustomSolrFields": data.get("LocationCustomSolrFields") or "",
                "linkId": "", "Latitude": 0, "Longitude": 0, "facetfilterfields": {"Facet": []},
                "powersearchoptions": {"PowerSearchOption": []}, "SortType": "LastUpdated",
                "encryptedSessionValue": s["cookie"]}
        seen_before = _seen.get(slug)
        read_all = full or first_scan or seen_before is None
        limit = MAX_PAGES if read_all else PARTIAL_PAGES
        ids: set[str] = set()
        jobs: dict[str, NormalizedJob] = {}
        total, page, finished = None, 1, False
        while page <= limit:
            if page == 1:
                body = {"PartnerId": partner, "SiteId": site, "Keyword": "", "Location": "",
                        "KeywordCustomSolrFields": base["keywordCustomSolrFields"],
                        "LocationCustomSolrFields": base["locationCustomSolrFields"], "FacetFilterFields": None,
                        "TurnOffHttps": False, "Latitude": 0, "Longitude": 0,
                        "PowerSearchOptions": {"PowerSearchOption": []}, "encryptedsessionvalue": s["cookie"]}
                r = await self._send(client, "POST", f"https://{host}/TgNewUI/Search/Ajax/MatchedJobs",
                                     json=body, headers={"RFT": s["token"]})
            else:
                r = await self._send(client, "POST",
                                     f"https://{host}/TgNewUI/Search/Ajax/ProcessSortAndShowMoreJobs",
                                     json={**base, "pageNumber": page}, headers={"RFT": s["token"]})
            if r.status_code != 200:
                if page == 1:
                    r.raise_for_status()
                    raise ValueError(f"BrassRing search answered {r.status_code}")
                break  # keep what was read; the scan counts as incomplete
            try:
                answer = json.loads(r.content.decode("utf-8", errors="replace"))
            except ValueError:
                if page == 1:
                    raise ValueError("BrassRing search answer unreadable")
                break
            if total is None:
                total = int(answer.get("JobsCount") or 0)
            rows = ((answer.get("Jobs") or {}).get("Job")) or []
            new_here = False
            for raw in rows:
                job = job_from(raw, layout)
                if not job:
                    continue
                if job.external_id not in ids:
                    ids.add(job.external_id)
                    if seen_before is None or job.external_id not in seen_before:
                        new_here = True
                if classify(job.title) != "other":
                    if not job.locations and us_site:
                        job.locations = ["United States"]
                    jobs.setdefault(job.external_id, job)
            if not rows or len(ids) >= total or page * PAGE_SIZE >= total:
                finished = True
                break
            if not read_all and not new_here:
                break
            page += 1
        if read_all:
            # Complete only when every listed job was read (pages shift while a scan runs: allow 2%).
            if finished and total is not None and len(ids) >= total * 0.98:
                _capped.discard(slug)
                _seen[slug] = ids
            else:
                _capped.add(slug)
                _seen[slug] = (seen_before or set()) | ids
        else:
            _capped.add(slug)  # a partial scan never closes anything
            _seen[slug] = (seen_before or set()) | ids
        return list(jobs.values())
