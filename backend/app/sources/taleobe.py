"""Taleo Business Edition (*.tbe.taleo.net), 2026-12-24: Oracle's ATS for smaller employers and colleges.

Not Taleo Enterprise (taleo.py, `{tenant}.taleo.net/careersection`). A TBE career site is an org code and a career
web site number on one data-centre host: `https://phf.tbe.taleo.net/phf03/ats/careers/v2/searchResults?org=CALTECH
&cws=37`. Its RSS feed (`/{dc}/ats/servlet/Rss?org=&cws=&WebPage=SRCHR_V2&WebVersion=2&_rss_version=2`, linked from
the search page) lists every open job in one request: title, link (`requisition.jsp?...&rid=N`), pubDate,
`taleo:reqId`, `taleo:location` ("Pasadena, CA"), `taleo:department` and the full `taleo:html-description`; the
channel title is "{EMPLOYER} Job Feed". Links that name no data-centre path (`/dispatcher/servlet/DispatcherServlet?
org=X&act=redirectCwsV2&cws=N`) redirect to the site's search page, which names it; `resolve` finds it once.

slug: "{host}|{dc}|{org}|{cws}", e.g. "phf.tbe.taleo.net|phf03|CALTECH|37" ({dc} may be empty until resolved).
"""
from __future__ import annotations

import html as htmllib
import re
from email.utils import parsedate_to_datetime
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob

_HOST = r"([a-z0-9]{2,8}\.tbe\.taleo\.net)"
_DETECT = re.compile(_HOST + r"/(?:([a-z]{2,4}\d{2})/ats/|dispatcher/servlet/)[^\"'\s<>]*?[?&](?:amp;)?org=([A-Za-z0-9_]+)"
                     r"[^\"'\s<>]*?[?&](?:amp;)?cws=(\d+)", re.I)
_DETECT_CWS_FIRST = re.compile(_HOST + r"/(?:([a-z]{2,4}\d{2})/ats/|dispatcher/servlet/)[^\"'\s<>]*?[?&](?:amp;)?"
                               r"cws=(\d+)[^\"'\s<>]*?[?&](?:amp;)?org=([A-Za-z0-9_]+)", re.I)
PAGE_MARKER = re.compile(r"(?<![a-z0-9-])[a-z0-9]{2,8}\.tbe\.taleo\.net/", re.I)
_DC = re.compile(r"tbe\.taleo\.net/([a-z]{2,4}\d{2})/ats/", re.I)
_ITEM = re.compile(r"<item>(.*?)</item>", re.S)
_CITY = re.compile(r",\s*[A-Z]{2}\b")
_resolved: dict[str, str] = {}


def detect(url: str) -> str | None:
    text = (url or "").replace("&amp;", "&")
    m = _DETECT.search(text)
    if m:
        host, dc, org, cws = m.groups()
    else:
        m = _DETECT_CWS_FIRST.search(text)
        if not m:
            return None
        host, dc, cws, org = m.groups()
    return f"{host.lower()}|{dc or ''}|{org.upper()}|{cws}"  # the path is case-sensitive ("CH17")


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def parse_slug(slug: str) -> tuple[str, str, str, str]:
    host, dc, org, cws = (slug.split("|") + ["", "", "", ""])[:4]
    return host, dc, org, cws


def _tag(xml: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", xml, re.S)
    if not m:
        return ""
    text = m.group(1).strip()
    if text.startswith("<![CDATA["):
        text = text[9:-3]
    return htmllib.unescape(text).strip()


def employer(xml: str) -> str:
    """The channel title without " Job Feed"."""
    head = xml.split("<item>", 1)[0]
    return re.sub(r"\s*Job Feed\s*$", "", _tag(head, "title"), flags=re.I).strip()


def parse_feed(xml: str, host: str, dc: str, org: str, cws: str) -> list[NormalizedJob]:
    jobs = []
    for item in _ITEM.findall(xml or ""):
        rid, title = _tag(item, "taleo:reqId"), re.sub(r"\s+", " ", _tag(item, "title"))
        if not rid or not title:
            continue
        place = _tag(item, "taleo:location")
        posted = None
        try:
            posted = parsedate_to_datetime(_tag(item, "pubDate"))
        except (TypeError, ValueError):
            pass
        job = NormalizedJob(
            external_id=rid, title=title,
            url=f"https://{host}/{dc}/ats/careers/v2/viewRequisition?org={org}&cws={cws}&rid={rid}",
            locations=[place] if place else [], posted_at=posted,
            description=html_to_text(_tag(item, "taleo:html-description") or _tag(item, "description")).strip())
        job.department = _tag(item, "taleo:department")
        jobs.append(job)
    # Some sites name a building or "All Locations" instead of a city: such a job gets the site's commonest
    # "City, ST" (Wilmington University's "WU Sports Complex"), so it isn't left out of the US feed.
    cities = [j.locations[0] for j in jobs if j.locations and _CITY.search(j.locations[0])]
    if cities:
        usual = max(set(cities), key=cities.count)
        for j in jobs:
            if not j.locations or not _CITY.search(j.locations[0]):
                j.locations = [usual]
    return jobs


class TaleoBEAdapter(Adapter):
    ats = "taleobe"
    max_concurrency = 4
    min_interval_minutes = 30

    async def resolve(self, client: httpx.AsyncClient, slug: str) -> str:
        """The data-centre path for a slug found through the dispatcher link."""
        host, dc, org, cws = parse_slug(slug)
        if dc:
            return dc
        if slug in _resolved:
            return _resolved[slug]
        resp = await client.get(f"https://{host}/dispatcher/servlet/DispatcherServlet?org={org}&act=redirectCwsV2"
                                f"&cws={cws}", headers={"User-Agent": http_util.bot_user_agent()},
                                follow_redirects=True, timeout=30)
        m = _DC.search(str(resp.url)) or _DC.search(resp.text)
        if not m:
            raise ValueError("Taleo Business Edition site: no data-centre path found")
        _resolved[slug] = m.group(1)
        return _resolved[slug]

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    **_) -> list[NormalizedJob]:
        host, _dc, org, cws = parse_slug(slug)
        dc = await self.resolve(client, slug)
        resp = await http_util.get(client, f"https://{host}/{dc}/ats/servlet/Rss?org={org}&cws={cws}"
                                           f"&WebPage=SRCHR_V2&WebVersion=2&_rss_version=2",
                                   headers={"User-Agent": http_util.bot_user_agent()}, timeout=60)
        resp.raise_for_status()
        try:  # declared UTF-8, but some feeds carry Windows-1252 dashes and quotes
            text = resp.content.decode("utf-8")
        except UnicodeDecodeError:
            text = resp.content.decode("cp1252", errors="replace")
        if "<rss" not in text[:2000]:
            raise ValueError("Taleo Business Edition feed answered no RSS")  # never read as "no jobs"
        return parse_feed(text, host, dc, org, cws)
