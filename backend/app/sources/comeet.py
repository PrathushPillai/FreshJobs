"""Comeet careers (Nimble, many Israeli-founded tech companies with US offices).

slug: "{company uid}|{token}", e.g. "09.00F|90F365A5187121E2D4B121E1B2D90F365A365A" (Nimble). Both are public: a
company's careers page loads its positions from Comeet's careers API with them
(`https://www.comeet.co/careers-api/2.0/company/09.00F/positions?token=...`), and Comeet's own hosted careers page
(`www.comeet.com/jobs/nimbleway/09.00F`) carries them in `COMPANY_DATA` ("company_uid", "token"). Reading that
widget API with the token the company publishes was approved by the user on 2026-12-12.

Verified live (Dec 2026):
- www.comeet.co/robots.txt redirects to www.comeet.com/robots.txt, which disallows only WordPress paths and
  tracking queries for every agent, so /careers-api/ is allowed; it's checked anyway (`http_util.robots_allows`).
- GET /careers-api/2.0/company/{uid}/positions?token={token} returns every published position as a JSON list
  (Nimble: 22 positions, 29 KB): uid, name, department, employment_type, experience_level, workplace_type
  ("Remote", "Hybrid", "On-site"), location {name, city, state, country (ISO code), is_remote},
  url_comeet_hosted_page, url_active_page (the company's own page, often with junk query strings), time_updated.
- `location.is_remote` is true for hybrid positions too, so only workplace_type "Remote" counts as remote.
- `time_updated` is not a posting date: Comeet bumps it often (all 22 of Nimble's were updated within four days), so
  it's used only for jobs that are new after the first scan (where it's close to the posting time), never for a
  first scan's baseline.
- `&details=true` adds `details` [{name: "Description" / "Responsibilities" / "Requirements" / "About us", value:
  HTML, order}] (203 KB for Nimble), so it's asked for only when the plain list has a position we don't know:
  one request per check, two when there's something new.
- A wrong uid or token answers HTTP 400 {"message": "Account uid or token are not valid"}.
"""

import re
from collections.abc import Set

import httpx

from app.pipeline.filters import US_STATES
from app.pipeline.locations import COUNTRY_CODES
from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_iso

API = "https://www.comeet.co/careers-api/2.0/company"
ROBOTS_HOST = "https://www.comeet.com"  # www.comeet.co/robots.txt redirects here

_UID = r"[0-9A-Fa-f]{1,4}\.[0-9A-Fa-f]{1,6}"
_TOKEN = r"[0-9A-Fa-f]{16,64}"
_API_URL = re.compile(rf"comeet\.com?/careers-api/2\.0/company/({_UID})/positions[^\"'`\s]*?[?&]token=({_TOKEN})", re.I)
_DETECT = re.compile(rf"^https?://(?:www\.)?comeet\.com?/careers-api/2\.0/company/({_UID})/positions\b.*?[?&]token=({_TOKEN})",
                     re.I)
# The careers widget's settings (`comeetInit({"company-uid": "...", "token": "..."})`) or a hosted page's COMPANY_DATA.
_PAGE_UID = re.compile(rf"""["']?company[-_]uid["']?\s*[:=]\s*["']({_UID})["']""", re.I)
_PAGE_TOKEN = re.compile(rf"""["']?token["']?\s*[:=]\s*["']({_TOKEN})["']""", re.I)
_SLUG = re.compile(rf"^({_UID})\|({_TOKEN})$")

# Country codes the shared table lacks, above all those that read as a US state ("Chisinau, MD" is Moldova).
MORE_COUNTRIES = {
    "AL": "Albania", "GA": "Gabon", "ID": "Indonesia", "LA": "Laos", "MA": "Morocco", "MD": "Moldova",
    "ME": "Montenegro", "MN": "Mongolia", "MO": "Macao", "MS": "Montserrat", "MT": "Malta", "NC": "New Caledonia",
    "NE": "Niger", "PA": "Panama", "SC": "Seychelles", "SD": "Sudan", "TN": "Tunisia", "VA": "Vatican City",
    "KY": "Cayman Islands", "PR": "Puerto Rico", "GU": "Guam", "VI": "U.S. Virgin Islands", "IS": "Iceland",
    "UA": "Ukraine", "GR": "Greece", "HU": "Hungary", "BG": "Bulgaria", "RS": "Serbia", "HR": "Croatia",
    "EE": "Estonia", "LT": "Lithuania", "LV": "Latvia", "SK": "Slovakia", "SI": "Slovenia", "CY": "Cyprus",
    "TR": "Turkey", "EG": "Egypt", "NG": "Nigeria", "KE": "Kenya", "VN": "Vietnam", "TH": "Thailand",
    # GE (Georgia) stays a code: its name reads as the US state.
    "HK": "Hong Kong", "PE": "Peru", "UY": "Uruguay", "LU": "Luxembourg", "AM": "Armenia", "AZ": "Azerbaijan",
}

PAGE_MARKER = re.compile(r"comeet\.com?/(?:careers-api|jobs/)|comeetInit\s*\(|comeet-careers", re.I)


def parse_slug(slug: str) -> tuple[str, str]:
    m = _SLUG.match((slug or "").strip())
    if not m:
        raise ValueError(f"not a Comeet slug (uid|token): {slug!r}")
    return m.group(1).upper(), m.group(2).upper()


def _slug(uid: str, token: str) -> str:
    return f"{uid.upper()}|{token.upper()}"


def detect(url: str) -> str | None:
    """A careers-API URL with its token. Hosted pages (comeet.com/jobs/{name}/{uid}) don't carry the token in the
    URL: `slug_from_page` finds it in the page."""
    m = _DETECT.match((url or "").strip())
    return _slug(m.group(1), m.group(2)) if m else None


def slug_from_page(url: str, html: str) -> str | None:
    html = html or ""
    m = _API_URL.search(html)
    if m:
        return _slug(m.group(1), m.group(2))
    uid, token = _PAGE_UID.search(html), _PAGE_TOKEN.search(html)
    if uid and token:
        return _slug(uid.group(1), token.group(1))
    return None


def _text(value) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _place(loc: dict) -> str:
    """"New York, NY, United States" from Comeet's location: city, state and an ISO country code, often only some
    of them, with `name` the location's label ("New York", "Florida", "Montreal, Canada", "US (Remote)")."""
    if not isinstance(loc, dict):
        return ""
    code = _text(loc.get("country")).upper()
    # GE stays a code (the name "Georgia" reads as the US state; "Tbilisi, GE" is read as the country).
    country = "GE" if code == "GE" else (COUNTRY_CODES.get(code) or MORE_COUNTRIES.get(code) or ("" if code in US_STATES else code))
    city, state, name = _text(loc.get("city")), _text(loc.get("state")), _text(loc.get("name"))
    if city and code == "US" and not re.search(r"[A-Za-z]", city):
        city = ""  # a garbled city (VAST Data's "California" is "בשךןכםרמןש, CA, US"): the state still places it
    if not city:
        # Only a label ("Florida", "Philadelphia, Pennsylvania"): keep it, with the country when it doesn't say it.
        if name and not (state and code == "US" and name.lower() in ("united states", "us", "usa")):
            low = name.lower()
            return name if not country or country.lower() in low or (code == "US" and "us" in low.split()) \
                else f"{name}, {country}"
    parts: list[str] = []
    for p in (city, state, country):
        if p and p not in parts:
            parts.append(p)
    return ", ".join(parts) or name


def description(details) -> str:
    """The position's sections ("Description", "Responsibilities", "Requirements"...) as plain text."""
    if not isinstance(details, list):
        return ""
    out = []
    for d in sorted((d for d in details if isinstance(d, dict)), key=lambda d: d.get("order") or 0):
        text = html_to_text(d.get("value") or "")
        if text:
            name = (d.get("name") or "").strip()
            out.append(f"{name}\n{text}" if name and name.lower() != "description" else text)
    return "\n\n".join(out)


class ComeetAdapter(Adapter):
    ats = "comeet"
    min_interval_minutes = 15
    max_concurrency = 4

    async def _positions(self, client: httpx.AsyncClient, uid: str, token: str, details: bool) -> list[dict]:
        params = {"token": token, **({"details": "true"} if details else {})}
        resp = await http_util.get(client, f"{API}/{uid}/positions", params=params,
                                   headers={"User-Agent": http_util.bot_user_agent()})
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError(f"Comeet answered {type(data).__name__}, not a list of positions")
        return [p for p in data if isinstance(p, dict) and p.get("uid") and p.get("name")]

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(), first_scan: bool = False, **_
    ) -> list[NormalizedJob]:
        uid, token = parse_slug(slug)
        if not await http_util.robots_allows(client, ROBOTS_HOST, f"/careers-api/2.0/company/{uid}/positions"):
            raise ValueError("www.comeet.com/robots.txt disallows the careers API")
        positions = await self._positions(client, uid, token, details=False)
        described: dict[str, str] = {}
        if any(str(p["uid"]) not in known_ids for p in positions):  # membership only: vet's known_ids holds all
            for p in await self._positions(client, uid, token, details=True):
                described[str(p["uid"])] = description(p.get("details"))

        jobs = []
        for p in positions:
            pid = str(p["uid"])
            place = _place(p.get("location"))
            job = NormalizedJob(
                external_id=pid,
                title=" ".join(str(p["name"]).split()),
                url=p.get("url_comeet_hosted_page") or p.get("url_recruit_hosted_page") or "",
                locations=[place] if place else [],
                remote=(p.get("workplace_type") or "").strip().lower() == "remote",
                description=described.get(pid, ""),
                department=(p.get("department") or "").strip(),
                # time_updated churns: only a job new since the last check is dated by it (see the module notes)
                posted_at=None if first_scan or pid in known_ids else parse_iso(p.get("time_updated")),
            )
            if job.url:
                jobs.append(job)
        return jobs
