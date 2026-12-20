"""Avature career portals ({tenant}.avature.net/{portal}, or a company's own host in front of one).

slug: "{host}/{portal}", optionally with the locale: "koch.avature.net/careers",
"bloomberg.avature.net/careers", "koch.avature.net/en_US/careers", "apply.deloittece.com/careers".

Verified live (Nov 2026) on Koch (behind gp.com/careers, molex.com...), Bloomberg and Synopsys:
- robots.txt ends with "Disallow: /" but allows each public portal ("Allow: /careers", "Allow: /*/careers")
  apart from URLs with `qtvc=`, and names "Sitemap: https://{host}/{portal}/sitemap_index.xml".
- That index lists one sitemap per locale (Koch: en_US, es_ES, de_DE...; Bloomberg and Synopsys: one).
  The locale sitemap lists every open job as .../{portal}/JobDetail/{title-slug}/{id} with a <lastmod>
  (Koch: 2,689 jobs). <lastmod> equals the RSS feed's pubDate on Koch, but on Synopsys it's later than
  the job's own "Date Posted", so a "Date Posted" field wins when the page has one.
- Not used: the RSS feed (SearchJobs/feed/) lists oldest first, 20 per page, and answers 406 past an
  offset of about 2,000, so it never reaches the newest Koch jobs; SearchJobs HTML pages hold 6 jobs each,
  and their filter field ids differ per tenant, so the US can't be filtered on the server.
- Job pages have no JSON-LD. Every tenant uses the same "article__content__view__field" blocks, each an
  optional __label and a __value ("Location(s)", "Country", "City", "Date Posted", "Company", plus the
  description in unlabeled or "Job Description" blocks), so a new job costs one request.
"""

import asyncio
import time
import html as htmllib
import re
from collections.abc import Set
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util

# Avature's shared servers answer 406 to a burst of requests (15 boards in one poll, 2026-11-10; the same
# boards worked minutes later): a sign to slow down, like 429.
_RETRY = (406, 429, 503)
from app.sources.base import Adapter, NormalizedJob, parse_iso

DETAIL_CONCURRENCY = 3
DETAILS_PER_FETCH = 300  # job pages read per fetch; the rest are read by the next polls
# When a portal's locale sitemap comes back empty (Deloitte's since 2026-11-10, 1,400 open jobs), its
# SearchJobs pages are read instead: 10 jobs a page whatever jobRecordsPerPage asks, one page at a time.
SEARCH_PAGE_SIZE = 10
SEARCH_MAX_PAGES = 300
# The search fallback reads every page at most this often, and only the newest pages in between: Avature's
# servers are shared, and after one live read of Deloitte's 150 pages 24 other Avature boards got 406 (2026-11-11).
# Decided here, not through full_scan_every, which would make sitemap boards close jobs only on full scans.
SEARCH_FULL_EVERY_SECONDS = 6 * 3600
SEARCH_PAGE_DELAY = 3.0  # seconds between pages: back to back, Deloitte answered 406 (slow down) in a live poll, and after 150 pages at 1.5 s it refused us for weeks (2026-11-11)
MIN_DESCRIPTION_BLOCK = 150  # unlabeled blocks shorter than this are titles, buttons or notes

_LOCALE = re.compile(r"^[a-z]{2}_[A-Z]{2}$")
_SITEMAP_LOC = re.compile(r"<sitemap>\s*<loc>\s*([^<\s]+)\s*</loc>", re.I)
_JOB = re.compile(
    r"<loc>\s*(https?://[^<\s]+?/JobDetail/(?:([^<\s]*)/)?(\d+))\s*</loc>(?:\s*<lastmod>\s*([^<\s]+)\s*</lastmod>)?",
    re.I)
# A job link may carry a query after its id (Synopsys: ".../19126?businessTitle=Workplace+Resources%2C+Sr"), and
# some portals call the job page Job-Description (Maximus: ".../careers/Job-Description/PIP-Nurse-UK-Sheffield/45386").
_SEARCH_JOB = re.compile(r'href="(https?://[^"]+?/(?:JobDetail|Job-Description)/(?:([^"/?]*)/)?(\d+))(?:\?[^"]*)?"', re.I)
_DETECT = re.compile(
    r"^https?://([^/?#]+)/(?:([a-z]{2}_[A-Z]{2})/)?([A-Za-z0-9_-]+)/(?:JobDetail|SearchJobs|Login|Register|"
    r"ApplicationMethods|sitemap)\b", re.I)
_AVATURE_LINK = re.compile(
    r"https?://([a-z0-9-]+\.avature\.net)/(?:([a-z]{2}_[A-Z]{2})/)?([A-Za-z0-9_-]+)(?=[/?\"'#&\s])", re.I)
_FIELD = re.compile(r'<div\s+class="article__content__view__field(?:\s[^"]*)?"', re.I)
_LABEL = re.compile(r'<div\s+class="article__content__view__field__label[^"]*"[^>]*>(.*?)</div>', re.S | re.I)
_DIV = re.compile(r"<(/?)div\b[^>]*>", re.I)
# Two more templates (2026-12-14): every place and description of their jobs was being lost, so ~4,000 open jobs
# (TotalEnergies, Tesco, NVA, Mettler Toledo, EA, MetLife, AmeriLife...) had no location and never reached the US
# feed. TotalEnergies' fields are <dl class="article__content__view__field"><dt>label</dt><dd>value</dd></dl>;
# NVA's are <span data-map="item-title"> / <span data-map="item-value"> pairs, with the description in an
# itemprop="description" block.
_DL_FIELD = re.compile(
    r'<dl\s+class="article__content__view__field(?:\s[^"]*)?"[^>]*>\s*(?:<dt[^>]*>(.*?)</dt>)?\s*<dd[^>]*>(.*?)</dd>',
    re.S | re.I)
# University of Phoenix: <p class="fieldSetLabel">Location:</p> <div class="fieldSetValue">US-AZ - Phoenix</div>.
_FIELDSET = re.compile(r'<p\s+class="fieldSetLabel"[^>]*>(.*?)</p>\s*<div\s+class="fieldSetValue"[^>]*>(.*?)</div>',
                       re.S | re.I)
# Frequentis: the header's first <span> under "moreDetail" is the place, state first ("Maryland, Columbia").
_MORE_DETAIL_PLACE = re.compile(r'<div\s+class="[^"]*\bmoreDetail\b[^"]*"[^>]*>\s*<span>(.*?)</span>', re.S | re.I)
_ITEM_PAIR = re.compile(r'<span\s+data-map="item-title"[^>]*>(.*?)</span>\s*<span\s+data-map="item-value"[^>]*>(.*?)</span>',
                        re.S | re.I)
_RICH_DESCRIPTION = re.compile(r'<div\s+class="article__content[^"]*"[^>]*itemprop="description"[^>]*>(.*?)</div>\s*</article>',
                               re.S | re.I)
# Deloitte's template: og:title is "Check out this job at Deloitte, {title}", places are paragraphs in the
# header, and the description is only in the page's JSON-LD (all 1,421 Deloitte jobs were saved without one).
_SHARE_PREFIX = re.compile(r"^Check out this job at [^,]{1,60},\s*", re.I)
_HEADER_PLACES = re.compile(r'<div class="article__header--locations[^"]*"[^>]*>(.*?)</div>\s*</div>', re.S | re.I)
_PARAGRAPH = re.compile(r'<p class="paragraph">(.*?)</p>', re.S | re.I)
_OG_TITLE = re.compile(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', re.I)
_TITLE_TAG = re.compile(r"<title>(.*?)</title>", re.S | re.I)
_APPLY_TAIL = re.compile(r"\s*\|\s*apply now\s*$", re.I)
_VIRTUAL_ONLY = re.compile(r"^(?:virtual|remote|work from home|home based|anywhere)(?:\s*,\s*(?:virtual|remote))?$", re.I)
_REMOTE_WORD = re.compile(r"\bremote\b", re.I)
_US_REMOTE = re.compile(r"\bremote(?:ly)?\b[^.]{0,40}?\b(?:within|in|from|across|anywhere in)\s+(?:the\s+)?"
                        r"(?:United States|U\.?S\.?A?\b|continental U)", re.I)


def _complete_places(html: str, job_id: str, locations: list[str]) -> list[str]:
    """Places the parser can place (2026-12-19). MetLife writes "Location: Virtual, Virtual" while its <title> is
    "Lead Product Owner - Virtual, United States - 19942 - MetLife"; Mettler Toledo writes only "Nottingham" while
    its JSON-LD names the country."""
    if locations and all(_VIRTUAL_ONLY.match(p.strip()) for p in locations):
        tag = _TITLE_TAG.search(html)
        parts = [p.strip() for p in html_to_text(tag.group(1)).split(" - ")] if tag else []
        if job_id in parts:
            i = parts.index(job_id)
            if i >= 2 and "," in parts[i - 1]:
                return [parts[i - 1]]
    if len(locations) == 1 and "," not in locations[0]:
        address = http_util.json_ld_job(html).get("jobLocation") or {}
        address = address[0] if isinstance(address, list) and address else address
        address = address.get("address") if isinstance(address, dict) else None
        country = address.get("addressCountry") if isinstance(address, dict) else None
        country = country.get("name") if isinstance(country, dict) else country
        if isinstance(country, str) and country.strip() and country.strip().lower() not in locations[0].lower():
            return [f"{locations[0]}, {country.strip()}"]
    return locations
# Pages a portal's home links that are never its job search.
_NOT_SEARCH = {"JobDetail", "Job-Description", "Home", "Login", "Register", "Logout", "ApplicationMethods", "sitemap.xml", "Profile",
               "SavedJobs", "TalentCommunity", "Privacy", "Cookies", "FAQ", "Accessibility"}
_OTHER_PLATFORMS = (".teamtailor.com", ".greenhouse.io", ".lever.co", ".ashbyhq.com", ".workable.com",
                    ".smartrecruiters.com", ".breezy.hr", ".recruitee.com", ".bamboohr.com", ".myworkdayjobs.com",
                    ".icims.com", ".jobvite.com", ".applytojob.com")
_NOT_PORTAL = {"portal", "_cms", "favicon.ico", "sitemap.xml", "robots.txt", "image", "images"}

# Avature's portal assets and field markup.
PAGE_MARKER = re.compile(r"avature\.net|article__content__view__field|/portal/\d+/(?:images|favicon)", re.I)

_DATE_FORMATS = ("%d-%b-%Y", "%d-%B-%Y", "%m/%d/%Y", "%d/%m/%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y",
                 "%d %b %Y", "%Y/%m/%d", "%d.%m.%Y")


def parse_slug(slug: str) -> tuple[str, str, str]:
    """(host, locale or "", portal) from a slug."""
    slug = slug.strip().strip("/")
    if "://" in slug:
        slug = slug.split("://", 1)[1]
    parts = [p for p in slug.split("/") if p]
    if len(parts) == 2:
        return parts[0].lower(), "", parts[1]
    if len(parts) == 3 and _LOCALE.match(parts[1]):
        return parts[0].lower(), parts[1], parts[2]
    raise ValueError(f"Avature slug must look like 'host/portal' or 'host/xx_XX/portal', got {slug!r}")


def detect(url: str) -> str | None:
    """'koch.avature.net/careers' for an Avature portal URL; None otherwise.

    Any *.avature.net URL with a portal path counts. On a company's own host, only Avature's page names
    (JobDetail, SearchJobs...) identify one.
    """
    url = url.strip()
    m = _DETECT.match(url)
    if m:
        if m.group(1).lower().endswith(_OTHER_PLATFORMS):  # Teamtailor's /connect/login is no Avature portal
            return None
        return f"{m.group(1).lower()}/{m.group(3)}"
    parts = urlsplit(url if "://" in url else f"https://{url}")
    host = (parts.hostname or "").lower()
    if not host.endswith(".avature.net"):
        return None
    segments = [s for s in parts.path.split("/") if s]
    if segments and _LOCALE.match(segments[0]):
        segments = segments[1:]
    if not segments or segments[0].lower() in _NOT_PORTAL:
        return None
    return f"{host}/{segments[0]}"


def slug_from_page(url: str, html: str) -> str | None:
    """The Avature portal a careers page is, or links to (gp.com/careers links koch.avature.net/careers)."""
    found = detect(url)
    if found:
        return found
    html = html or ""
    counts: dict[str, int] = {}
    for host, _locale, portal in _AVATURE_LINK.findall(html):
        if portal.lower() not in _NOT_PORTAL:
            key = f"{host.lower()}/{portal}"
            counts[key] = counts.get(key, 0) + 1
    if counts:
        return max(counts, key=counts.get)
    if "article__content__view__field" in html:  # an Avature portal on the company's own host
        parts = urlsplit(url if "://" in url else f"https://{url}")
        segments = [s for s in parts.path.split("/") if s and not _LOCALE.match(s)]
        if parts.hostname and segments:
            return f"{parts.hostname.lower()}/{segments[0]}"
    return None


def parse_date(text: str) -> datetime | None:
    text = (text or "").strip()
    if not text:
        return None
    iso = parse_iso(text)
    if iso:
        return iso
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _block(html: str, start: int) -> str:
    """The <div> starting at `start`, through its matching </div>."""
    depth = 0
    for m in _DIV.finditer(html, start):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            return html[start:m.end()]
    return html[start:]


def page_fields(html: str) -> list[tuple[str, str]]:
    """[(label or "", value text)] for every field on a job page: article__content__view__field blocks (div or
    dl/dt/dd), data-map item-title/item-value pairs, and an itemprop="description" block (unlabeled)."""
    out = []
    for m in _FIELD.finditer(html):
        block = _block(html, m.start())
        label_match = _LABEL.search(block)
        label = html_to_text(label_match.group(1)).strip() if label_match else ""
        value_html = block.replace(label_match.group(0), "", 1) if label_match else block
        value = html_to_text(value_html).strip()
        if value:
            out.append((label, value))
    for label_html, value_html in _DL_FIELD.findall(html):
        value = html_to_text(value_html).strip()
        if value:
            out.append((html_to_text(label_html or "").strip(), value))
    for label_html, value_html in _FIELDSET.findall(html):
        value = html_to_text(value_html).strip()
        if value:
            out.append((html_to_text(label_html).strip(), value))
    for label_html, value_html in _ITEM_PAIR.findall(html):
        value = html_to_text(value_html).strip()
        if value:
            out.append((html_to_text(label_html).strip(), value))
    for description_html in _RICH_DESCRIPTION.findall(html):
        value = html_to_text(description_html).strip()
        if value:
            out.append(("", value))
    return out


_INLINE_KEY = re.compile(r"(locations?(?:\(s\))?|state|province|country)\s*(?::\s*(.*))?$", re.I)  # "Label: value" or "Label"


def state_first(place: str) -> str:
    """"Maryland, Columbia" -> "Columbia, Maryland": a US state written before its city (Frequentis), which the
    place parser would otherwise read as a state and a country-like word."""
    from app.pipeline.filters import US_STATES

    parts = [p.strip() for p in place.split(",")]
    names = {n.lower() for n in US_STATES.values()} if isinstance(US_STATES, dict) else set()
    if len(parts) == 2 and parts[0].lower() in names and parts[1].lower() not in names:
        return f"{parts[1]}, {parts[0]}"
    return place


def inline_places(value: str) -> list[str]:
    """Places from an unlabeled field that starts with its own "Location" label (2026-12-14). EA writes
    "Locations: Los Angeles - Chatsworth, California, United States of America / Location: Vancouver - Great
    Northern Way / State: British Columbia / Country: Canada" (State/Country lines belong to the place above);
    MetLife writes "Location" on one line and "Tokyo, Japan" on the next. ~900 described EA, MetLife, Mettler Toledo
    and Tesco jobs had no place and never reached the US feed."""
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    first = _INLINE_KEY.match(lines[0]) if lines and len(value) <= 600 else None
    if not first or not first.group(1).lower().startswith("location"):
        return []
    places: list[list[str]] = []
    for line in lines:
        if len(line) > 150:
            break
        m = _INLINE_KEY.match(line)
        rest = (m.group(2) or "").strip() if m else ""
        if m and m.group(1).lower().startswith("location"):
            places.append([rest] if rest else [])
        elif m and places:
            if rest:
                places[-1].append(rest)
        elif places and not places[-1]:
            places[-1].append(line)
        else:
            break
    return [", ".join(p) for p in places if p]


def _title_from_slug(slug_text: str, job_id: str) -> str:
    text = re.sub(rf"-{job_id}$", "", slug_text or "")
    return text.replace("-", " ").strip()


def parse_job_page(html: str, job_id: str) -> dict:
    """{title, locations, description, posted_at, remote, company} from a JobDetail page."""
    fields = page_fields(html)
    by_label: dict[str, str] = {}
    for label, value in fields:
        if label:
            by_label.setdefault(label.lower().rstrip(":"), value)

    def first(*patterns: str) -> str:
        for pattern in patterns:
            for label, value in by_label.items():
                if re.fullmatch(pattern, label):
                    return value
        return ""

    title = first(r"job title", r"title", r"position title")
    if not title:
        og = _OG_TITLE.search(html)
        tag = _TITLE_TAG.search(html)
        title = og.group(1) if og and og.group(1).strip() else (
            html_to_text(tag.group(1)).split(" - ")[0] if tag else "")
    # og:title is escaped twice on some tenants ("Analytics &amp;amp; Sales"); titles may end in "-{id}".
    title = htmllib.unescape(htmllib.unescape(title)).strip()
    title = re.sub(rf"\s*-\s*{job_id}\s*$", "", title)
    title = _SHARE_PREFIX.sub("", title)
    title = _APPLY_TAIL.sub("", title)  # MetLife's og:title is "Lead Product Owner | Apply Now"

    location = first(r"locations?(\(s\))?", r"job locations?", r"work locations?", r"primary location",
                     r"preferred location", r"states?/provinces?/cities")
    if location:
        locations = [p.strip() for p in re.split(r"\s*\|\s*|\n+", location) if p.strip()]
    else:
        place = ", ".join(p for p in (first(r"city"), first(r"state|state/province|province|region"),
                                      first(r"country|country/region|jurisdiction / country")) if p)
        locations = [place] if place else []
    if not locations:
        header = _HEADER_PLACES.search(html)
        if header:
            locations = [t for t in (html_to_text(p).strip() for p in _PARAGRAPH.findall(header.group(1))) if t]
    if not locations:  # the label inside an unlabeled block (EA, MetLife), or a few lines into it (Koch, Wilson HCG)
        for label, value in fields:
            if label:
                continue
            lines = value.splitlines()
            for k, line in enumerate(lines[:10]):
                if (k == 0 or re.match(r"\s*locations?\s*:", line, re.I)) and (
                        locations := inline_places("\n".join(lines[k:k + 6]))):
                    break
            if locations:
                break
    if not locations and (more := _MORE_DETAIL_PLACE.search(html)):
        locations = [state_first(t) for t in [html_to_text(more.group(1)).strip()] if t and len(t) <= 80]
    if not locations:  # the page's JSON-LD (University of Phoenix, Frequentis, Maximus, Mettler Toledo, Slalom)
        locations = [p for p in http_util.ld_locations(http_util.json_ld_job(html)) if p]
    locations = _complete_places(html, job_id, locations)

    description_parts = [
        value for label, value in fields
        if (not label and len(value) >= MIN_DESCRIPTION_BLOCK)
        or re.search(r"description|responsibilit|qualification|requirement|about the (role|job)", label, re.I)
    ]
    description = "\n\n".join(dict.fromkeys(description_parts))
    remote_value = first(r"(eligible for )?remote( eligible| jobs?| work)?", r"remote eligible", r"workplace type")
    if not locations and _US_REMOTE.search(description[:4000]) and _REMOTE_WORD.search(remote_value):
        locations = ["United States (Remote)"]  # Jack Henry: only "Remote", "remotely within the United States"
    posted_at = parse_date(first(r"date posted", r"posted( date| on)?", r"posting date", r"publish(ed)? date"))
    if not description:  # Deloitte's template has the description only in its JSON-LD
        ld = http_util.json_ld_job(html)
        description = html_to_text(ld.get("description") or "")
        posted_at = posted_at or parse_iso(ld.get("datePosted"))
    return {
        "title": title,
        "locations": locations,
        "description": description,
        "posted_at": posted_at,
        "remote": remote_value.lower().startswith(("yes", "remote", "fully remote"))
        or any("remote" in loc.lower() for loc in locations),
        # Not "Business" (2026-12-06): Two Sigma's pages say "Business: Investment Management", a division, and
        # all 61 of its jobs showed that as the employer. Koch's "Company: Molex" names a real company.
        "company": first(r"company", r"company name", r"hiring company", r"legal entity"),
    }


def parse_sitemap(xml: str) -> list[dict]:
    """[{id, url, slug, lastmod}] for every JobDetail URL in a locale sitemap."""
    jobs: dict[str, dict] = {}
    for url, slug_text, job_id, lastmod in _JOB.findall(xml):
        jobs.setdefault(job_id, {"id": job_id, "url": htmllib.unescape(url), "slug": slug_text, "lastmod": lastmod})
    return list(jobs.values())


def pick_locale(sitemaps: list[str]) -> list[str]:
    """The English locale's sitemap (en_US first), or the first one."""
    for pattern in (r"/en_US/", r"/en_[A-Z]{2}/"):
        hits = [s for s in sitemaps if re.search(pattern, s)]
        if hits:
            return hits[:1]
    return sitemaps[:1]


class AvatureAdapter(Adapter):
    ats = "avature"
    name = "avature"
    # One sitemap request per poll (up to ~4 MB with its hreflang alternates), plus one page per new job.
    min_interval_minutes = 60
    lane = "slow"
    # One portal at a time: Avature's servers are shared, and with search pages read on 30 portals at once (2026-12-05)
    # 14 of them answered 406 (slow down).
    max_concurrency = 1

    def __init__(self) -> None:
        self._incomplete: set[str] = set()
        self._full_search_at: dict[str, float] = {}  # slug -> time.monotonic() of its last full search
        self._search_urls: dict[str, str] = {}  # portal base URL -> its job search page

    def last_fetch_complete(self, slug: str) -> bool:
        return slug not in self._incomplete

    async def _search(
        self, client: httpx.AsyncClient, search_url: str, known_ids: Set[str] | None = None,
    ) -> tuple[list[dict], bool]:
        """Jobs on the portal's SearchJobs pages, and whether the list reached its end.

        With known_ids (a partial scan) it stops after the first page with no unknown job, newest first.
        """
        jobs: dict[str, dict] = {}
        for page in range(SEARCH_MAX_PAGES):
            try:
                resp = await http_util.get(
                    client, search_url, params={"jobRecordsPerPage": SEARCH_PAGE_SIZE, "jobOffset": page * SEARCH_PAGE_SIZE},
                    follow_redirects=True, retry_statuses=_RETRY)
            except (httpx.HTTPStatusError, *http_util.TRANSIENT_ERRORS):
                # A refusal or error deep into the list (NVA answered 500 and Koch 406 near offset 2,000 on
                # 2026-12-13, after ~200 good pages) keeps the pages read; the scan is incomplete, so it closes
                # nothing. An error on the first page still fails the fetch.
                if not jobs:
                    raise
                return list(jobs.values()), False
            fresh = 0
            for url, slug_text, job_id in _SEARCH_JOB.findall(resp.text):
                if job_id not in jobs:
                    jobs[job_id] = {"id": job_id, "url": htmllib.unescape(url), "slug": slug_text, "lastmod": ""}
                    fresh += 1
            if not fresh:
                return list(jobs.values()), True
            if known_ids is not None and all(j in known_ids for j in list(jobs)[-fresh:]):
                return list(jobs.values()), False
            await asyncio.sleep(SEARCH_PAGE_DELAY)
        return list(jobs.values()), False

    @staticmethod
    async def _lists_jobs(client: httpx.AsyncClient, url: str, at_least: int) -> bool:
        try:
            resp = await http_util.get(client, url, params={"jobRecordsPerPage": SEARCH_PAGE_SIZE, "jobOffset": 0},
                                       follow_redirects=True, retry_statuses=_RETRY)
        except httpx.HTTPStatusError:
            return False
        return len(set(_SEARCH_JOB.findall(resp.text))) >= at_least

    async def _search_url(self, client: httpx.AsyncClient, base: str) -> str:
        """The portal's job search page (`base` is "https://{host}/[locale/]{portal}/"). Most portals call it SearchJobs;
        some name it themselves (Two Sigma: OpenRoles), so then the portal's home page is read and the page it links
        most that lists jobs is used. Remembered per portal for the life of the worker."""
        if base in self._search_urls:
            return self._search_urls[base]
        url = base + "SearchJobs/"
        if not await self._lists_jobs(client, url, 1):
            home = await http_util.get(client, base.rstrip("/"), follow_redirects=True, retry_statuses=_RETRY)
            root = str(home.url).rstrip("/") + "/"
            counts: dict[str, int] = {}
            for path in re.findall(r'href="' + re.escape(root) + r'([A-Za-z][A-Za-z0-9_-]*)/?["?]', home.text):
                if path not in _NOT_SEARCH:
                    counts[path] = counts.get(path, 0) + 1
            for path in sorted(counts, key=lambda p: -counts[p])[:4]:
                await asyncio.sleep(SEARCH_PAGE_DELAY)
                if await self._lists_jobs(client, root + path + "/", 2):
                    url = root + path + "/"
                    break
        self._search_urls[base] = url
        return url

    async def _sitemap(self, client: httpx.AsyncClient, host: str, locale: str, portal: str) -> tuple[str | None, str]:
        """(the locale sitemap, its URL); the text is None when the sitemap is empty."""
        if locale:
            url = f"https://{host}/{locale}/{portal}/sitemap.xml"
        else:
            url = f"https://{host}/{portal}/sitemap_index.xml"
        text = (await http_util.get(client, url, follow_redirects=True, retry_statuses=_RETRY)).text
        for _depth in range(2):
            if "<sitemapindex" not in text[:2000]:
                break
            chosen = pick_locale([htmllib.unescape(s) for s in _SITEMAP_LOC.findall(text)])
            if not chosen:
                break
            url = chosen[0]
            text = (await http_util.get(client, url, follow_redirects=True, retry_statuses=_RETRY)).text
        if not text.strip() and url.endswith("/sitemap.xml"):
            return None, url
        if "<urlset" not in text[:2000]:
            # An error or challenge page: a failed fetch, not "no jobs" (which would close every job).
            raise ValueError(f"no Avature job sitemap for {host}/{portal}")
        if not _JOB.search(text):
            # A sitemap of the portal's own pages only (RelatedJobs, SearchJobsData...): by 2026-12-05 32 of 46
            # tracked portals (Koch, Siemens, Synopsys, EA, Two Sigma, MetLife...) listed no JobDetail URL any
            # more and were saved as "ok (0 open)". Their SearchJobs pages still list every job.
            return None, url
        return text, url

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, full: bool = True, known_ids: Set[str] = frozenset(),
        first_scan: bool = False,
    ) -> list[NormalizedJob]:
        host, locale, portal = parse_slug(slug)
        text, sitemap_url = await self._sitemap(client, host, locale, portal)
        if text is None:
            last_full = self._full_search_at.get(slug)
            read_all = first_scan or last_full is None or time.monotonic() - last_full >= SEARCH_FULL_EVERY_SECONDS
            base = (sitemap_url[: -len("sitemap.xml")] if sitemap_url.endswith("/sitemap.xml")
                    else f"https://{host}/{locale + '/' if locale else ''}{portal}/")
            listed, complete = await self._search(
                client, await self._search_url(client, base), None if read_all else known_ids)
            # A full read cut short by an error deep in the list (NVA, Koch) still counts, so the next polls in the
            # next 6 h read only the newest pages instead of ~200 pages each (code review 2026-12-13).
            if read_all and listed:
                self._full_search_at[slug] = time.monotonic()
            if not listed:  # an empty sitemap and no search results: not trusted as "no jobs"
                raise ValueError(f"no Avature job sitemap or search results for {host}/{portal}")
            (self._incomplete.discard if complete else self._incomplete.add)(slug)
        else:
            listed = parse_sitemap(text)
            self._incomplete.discard(slug)
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
        # New jobs past the budget are left for the next polls (they stay new), so a portal's first scan doesn't
        # send thousands of job-page requests to Avature's shared servers at once (Koch: 2,689 jobs).
        new_ids = [j["id"] for j in listed if j["id"] not in known_ids]
        allowed = set(new_ids[:DETAILS_PER_FETCH])

        async def build(j: dict) -> NormalizedJob | None:
            job = NormalizedJob(
                external_id=j["id"],
                title=_title_from_slug(j["slug"], j["id"]) or j["id"],
                url=j["url"],
                posted_at=parse_date(j["lastmod"]),
            )
            if j["id"] in known_ids:
                return job
            if j["id"] not in allowed:
                return None
            async with sem:
                try:
                    page = await http_util.get(client, j["url"], follow_redirects=True, retry_statuses=_RETRY)
                except httpx.HTTPError:
                    return None  # still new next poll, so it gets another try
            info = parse_job_page(page.text, j["id"])
            if not info["title"] and not info["description"]:
                return None
            job.title = info["title"] or job.title
            job.locations = info["locations"]
            job.description = info["description"]
            job.posted_at = info["posted_at"] or job.posted_at
            job.remote = info["remote"]
            job.company_name = info["company"]
            return job

        jobs = await asyncio.gather(*(build(j) for j in listed))
        return [j for j in jobs if j is not None]
