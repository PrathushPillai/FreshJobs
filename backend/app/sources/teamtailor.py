"""Teamtailor career sites ({company}.teamtailor.com, or the company's own host), 2026-12-20.

One public RSS feed per site lists every published job with its description, publish date, remote status and
structured places (tt:locations: city, country): https://{host}/jobs.rss. robots.txt disallows only the app,
messages and internal-jobs paths (it asks for no AI training, which this isn't); Teamtailor's terms bind its
customers, not readers of career sites. Mostly European employers: only jobs with a US place (or none stated) are
kept by the feed's usual US rules downstream.

slug: the career site's host, e.g. "career.teamtailor.com".
"""
from __future__ import annotations

import html as htmllib
import re
from email.utils import parsedate_to_datetime

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob

_DETECT = re.compile(r"(?<![a-z0-9-])([a-z0-9][a-z0-9-]{0,62}\.(?:[a-z]{2}\.)?teamtailor\.com)", re.I)
PAGE_MARKER = re.compile(r"(?<![a-z0-9-])[a-z0-9-]{1,63}\.(?:[a-z]{2}\.)?teamtailor\.com", re.I)
_NOT_SITES = ("www.", "app.", "assets.", "scripts.", "api.", "support.", "docs.", "status.", "partner.", "cdn.")
_STATE_NAMED = {"georgia": "GE"}
_ITEM = re.compile(r"<item>(.*?)</item>", re.S)
_LOCATION = re.compile(r"<tt:location>(.*?)</tt:location>", re.S)


def detect(url: str) -> str | None:
    m = _DETECT.search(url or "")
    if not m:
        return None
    host = m.group(1).lower()
    return None if host.startswith(_NOT_SITES) else host


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def _tag(xml: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", xml, re.S)
    if not m:
        return ""
    text = m.group(1).strip()
    if text.startswith("<![CDATA["):
        text = text[9:-3]
    return htmllib.unescape(text).strip()


def parse_feed(xml: str) -> list[NormalizedJob]:
    jobs = []
    for item in _ITEM.findall(xml or ""):
        title, link = _tag(item, "title"), _tag(item, "link")
        guid = _tag(item, "guid") or link
        if not title or not link:
            continue
        places = []
        for loc in _LOCATION.findall(item):
            country = _tag(loc, "tt:country")
            # A country named like a US state ("Tbilisi, Georgia") would read as that state: its ISO code instead.
            country = _STATE_NAMED.get(country.lower(), country)
            parts = [_tag(loc, "tt:city"), country]
            place = ", ".join(p for p in parts if p) or _tag(loc, "tt:name")
            if place:
                places.append(place)
        try:
            posted = parsedate_to_datetime(_tag(item, "pubDate"))
        except (TypeError, ValueError):
            posted = None
        jobs.append(NormalizedJob(
            external_id=guid,
            title=title,
            url=link,
            locations=places,
            remote=_tag(item, "remoteStatus").lower() == "fully",
            description=html_to_text(_tag(item, "description")),
            department=_tag(item, "tt:department"),
            posted_at=posted,
        ))
    return jobs


class TeamtailorAdapter(Adapter):
    ats = "teamtailor"
    lane = "hr"  # one host per employer
    max_concurrency = 6
    min_interval_minutes = 30

    async def fetch(self, client: httpx.AsyncClient, slug: str, **_) -> list[NormalizedJob]:
        resp = await http_util.get(client, f"https://{slug}/jobs.rss", headers={"User-Agent": http_util.bot_user_agent()},
                                   follow_redirects=True)
        if resp.status_code == 404:
            raise ValueError(f"no Teamtailor site {slug!r}")
        resp.raise_for_status()
        if "<rss" not in resp.text[:500]:
            raise ValueError("not a Teamtailor jobs feed")  # never read as "no jobs"
        return parse_feed(resp.text)
