"""PageUp career sites (careers.pageuppeople.com), 2026-12-23: used by US universities (Cal State campuses, Kenyon,
Robert Morris...) and by many employers abroad (PageUp is Australian).

Every site publishes all its open jobs in one RSS feed, `https://careers.pageuppeople.com/{instance}/{code}/en-us/rss/`:
each item has the link (`.../job/{id}`), title, pubDate, and `job:` fields (refNo, location, the full description as
escaped HTML, closingDate, workType...). No job page is read. robots.txt allows the external sites; `/*/ci/` (internal
careers) is disallowed and never used.

`job:location` is often a region or a campus ("Northern California|East Bay", "Moon Campus"), so a slug may carry the
institution's own place after a "|": "873/eb|Hayward, CA". A job whose location names no "City, ST" gets that place.

IT only (titles `tech_roles.classify` doesn't call "other"). slug: "{instance}/{code}[|{home place}]".
"""
from __future__ import annotations

import html as htmllib
import re
from email.utils import parsedate_to_datetime
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline

REQUEST_SPACING = 1.0
_DETECT = re.compile(r"careers\.pageuppeople\.com/(\d{2,6})/(?!ci/)([a-z]{1,8})/", re.I)
PAGE_MARKER = re.compile(r"careers\.pageuppeople\.com/\d{2,6}/[a-z]{1,8}/", re.I)
_ITEM = re.compile(r"<item>(.*?)</item>", re.S)
_PACE = http_util.Spacer(REQUEST_SPACING)


def detect(url: str) -> str | None:
    m = _DETECT.search(url or "")
    return f"{m.group(1)}/{m.group(2).lower()}" if m else None


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def _tag(item: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", item, re.S)
    return htmllib.unescape(m.group(1)).strip() if m else ""


def _date(value: str):
    try:
        return parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        return None


_STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
           "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
           "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR"}


def us_places(raw: str) -> list[str]:
    """The "City, ST" places in a PageUp location, which often mixes labels and values: "Campus Site, Fairfax, VA,
    Workplace Type, Hybrid Eligible" or "Mississippi - Main Campus, Main Campus - Starkville, MS" (2026-12-27: the
    labels had become cities called "Campus Site", "Workplace Type" and "Main Campus")."""
    parts = [p.strip() for p in raw.split(",")]
    out = []
    for i in range(1, len(parts)):
        code = re.match(r"([A-Z]{2})(?:\s+\d{5})?$", parts[i])
        if code and code.group(1) in _STATES and parts[i - 1]:
            city = parts[i - 1].rsplit(" - ", 1)[-1].strip()
            place = f"{city}, {code.group(1)}"
            if city and place not in out:
                out.append(place)
    return out


def items(xml: str, home: str = "") -> list[NormalizedJob]:
    jobs = []
    for it in _ITEM.findall(xml or ""):
        link, title = _tag(it, "link"), _tag(it, "title")
        m = re.search(r"/job/(\d+)", link)
        if not m or not title:
            continue
        place = re.sub(r"\s*\|\s*", ", ", _tag(it, "job:location"))
        places = us_places(place)
        if not places:
            places = [home] if home else ([place] if place else [])
        text = _tag(it, "job:description") or _tag(it, "description")
        jobs.append(NormalizedJob(
            external_id=m.group(1), title=title, url=link, locations=places,
            department=_tag(it, "job:workType"),
            posted_at=_date(_tag(it, "pubDate")),
            valid_through=parse_deadline(_tag(it, "job:closingDate") or None),
            description=html_to_text(text) if "<" in text else text,
            remote=bool(re.search(r"\bremote\b", place, re.I)),
        ))
    return jobs


class PageUpAdapter(Adapter):
    ats = "pageup"
    lane = "hr"
    max_concurrency = 3
    min_interval_minutes = 30

    def id_scope(self, slug: str) -> str | None:
        instance = slug.partition("/")[0]
        return f"{instance}/" if instance.isdigit() else None

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        site, _, home = slug.partition("|")
        if not re.fullmatch(r"\d{2,6}/[a-z]{1,8}", site) or site.split("/")[1] == "ci":
            raise ValueError(f"bad PageUp slug {slug!r}")
        await _PACE.wait()
        resp = await client.get(f"https://careers.pageuppeople.com/{site}/en-us/rss/",
                                headers={"User-Agent": http_util.bot_user_agent()}, timeout=40, follow_redirects=True)
        if resp.status_code == 404:
            raise ValueError(f"no PageUp site {site!r}")
        resp.raise_for_status()
        if "<rss" not in resp.text[:500]:
            raise ValueError("PageUp feed is not RSS")
        return [j for j in items(resp.text, home.strip()) if classify(j.title) != "other"]
