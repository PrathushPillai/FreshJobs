"""A company's own careers page, for employers with no ATS board behind it (e.g. wizer-training.com/careers).

slug: the careers page URL. Three ways of finding the jobs, tried in order:

1. schema.org JobPosting data (JSON-LD) on the page itself. Sites add it so Google Jobs lists them.
2. Links to one page per job (/careers/data-analyst, /jobs/123, ...): each new one is fetched once, and
   read from its JobPosting data, or else from its <h1> and text if it reads like a job description.
3. Jobs written out on the page: a heading naming a role ("Support Specialist (Hybrid)"), followed by a
   section that reads like a job description (location, responsibilities, requirements, apply...).

It's a complete feed: a job that disappears from the page is closed. Polled hourly, since small
companies post rarely and these pages aren't APIs.

A slug that is a sitemap (ends in .xml, e.g. jobs.publix.com/job_opening-sitemap.xml; 2026-12-08) lists one page per
job: big employers' own career sites (Publix: Kenexa BrassRing behind a Next.js site, no JSON-LD) publish one so Google
can find every job. Its same-site job pages are the jobs; at most SITEMAP_PAGES_PER_FETCH new ones are read a fetch,
IT-looking URLs first (the rest are read in later polls), each the same way as a linked job page, after robots.txt.
"""

import asyncio
import hashlib
import html as htmllib
import re
from collections.abc import Set
from urllib.parse import urljoin, urlparse

import httpx

from app.pipeline.detect import detect_board
from app.pipeline.normalize import html_to_text
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.http_util import json_ld_jobs, ld_locations, ld_pay

MAX_JOB_PAGES = 60
SITEMAP_PAGES_PER_FETCH = 100
DETAIL_CONCURRENCY = 3

_ROLE = re.compile(
    r"\b(engineer|developer|scientist|analyst|designer|manager|specialist|associate|coordinator|representative|"
    r"consultant|architect|administrator|intern|internship|lead|director|officer|technician|assistant|"
    r"accountant|recruiter|writer|marketer|strategist|researcher|advocate|agent|executive|head of)\b",
    re.I,
)
# Words that show a block of text is a job description rather than a product blurb.
_JOB_MARKERS = re.compile(
    r"responsibilit|requirement|qualification|what you.ll do|who you are|about the role|role overview|"
    r"experience level|years of experience|location:|salary|compensation|apply|benefits|full[- ]time",
    re.I,
)
_JOB_PATH = re.compile(r"/(jobs?|careers?|positions?|openings?|vacanc(?:y|ies)|opportunit(?:y|ies)|roles?|join-us|job-openings)/[^/?#]+", re.I)
_HEADING = re.compile(r"<(h[1-4])\b[^>]*>(.*?)</\1>", re.I | re.S)
_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.I | re.S)
_ANCHOR = re.compile(r"<a\b[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
_DATE_LINE = re.compile(r"date posted\s*:?\s*\n?\s*([A-Z][a-z]{2,8}\.? \d{1,2},? \d{4}|\d{4}-\d{2}-\d{2})", re.I)
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)
# A sitemap's job pages sit under a folder named for jobs: /jobs/, /job-opening/, /careers/positions/...
_SITEMAP_JOB_PATH = re.compile(r"/[^/]*(?:job|career|position|opening|vacanc|role)[^/]*/[^/?#]+", re.I)
_LOCATION_LINE = re.compile(r"location\s*:?\s*\n?\s*([^\n]{2,80})", re.I)


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _same_site(a: str, b: str) -> bool:
    ha, hb = (urlparse(a).hostname or "").removeprefix("www."), (urlparse(b).hostname or "").removeprefix("www.")
    return ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha)


def _short_id(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def _from_ld(p: dict, page_url: str) -> NormalizedJob | None:
    title = _text(str(p.get("title") or p.get("name") or ""))
    if not title:
        return None
    ident = p.get("identifier")
    ident = ident.get("value") if isinstance(ident, dict) else ident
    url = p.get("url") if isinstance(p.get("url"), str) else page_url
    locations = ld_locations(p)
    remote = "TELECOMMUTE" in str(p.get("jobLocationType") or "").upper()
    return NormalizedJob(
        external_id=str(ident or url if url != page_url else ident or _short_id(title)),
        title=title,
        url=urljoin(page_url, url),
        locations=locations,
        remote=remote or any("remote" in loc.lower() for loc in locations),
        description=html_to_text(htmllib.unescape(str(p.get("description") or ""))),
        posted_at=parse_iso(str(p.get("datePosted") or "")),
        valid_through=parse_deadline(p.get("validThrough")),
        **ld_pay(p),
    )


def inline_jobs(page: str, page_url: str) -> list[NormalizedJob]:
    """Jobs written out on the page itself: a role heading followed by a job-description section."""
    heads = list(_HEADING.finditer(page))
    jobs = []
    for i, m in enumerate(heads):
        # Headings often carry a badge ("Support Specialist (Hybrid)   Boston, MA"): the title is the first part.
        parts = [p.strip() for p in re.split(r"\s{3,}|\n", htmllib.unescape(re.sub(r"<[^>]+>", "\n", m.group(2)))) if p.strip()]
        title = parts[0] if parts else ""
        if not title or len(title) > 120 or not _ROLE.search(title):
            continue
        # The section runs to the next heading of the same or a higher level (sub-headings like
        # "What you'll do" belong to it).
        level = int(m.group(1)[1])
        end = next((h.start() for h in heads[i + 1 :] if int(h.group(1)[1]) <= level), min(len(page), m.end() + 20_000))
        section = html_to_text(page[m.end() : end])
        if len(section) < 200 or len(_JOB_MARKERS.findall(section)) < 2:
            continue
        loc = _LOCATION_LINE.search(section)
        location = (loc.group(1).strip() if loc else "") or (parts[1] if len(parts) > 1 else "")
        jobs.append(
            NormalizedJob(
                external_id=_short_id(title.lower()),
                title=title,
                url=page_url,
                locations=[location] if location else [],
                remote="remote" in (title + " " + location).lower(),
                description=section[:20_000],
            )
        )
    return jobs


def job_links(page: str, page_url: str) -> dict[str, str]:
    """Same-site links that look like one page per job: {url: link text}."""
    links: dict[str, str] = {}
    base_path = urlparse(page_url).path.rstrip("/")
    for href, inner in _ANCHOR.findall(page):
        url = urljoin(page_url, htmllib.unescape(href)).split("#")[0]
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not _same_site(url, page_url) or detect_board(url):
            continue
        if parsed.path.rstrip("/") == base_path or not _JOB_PATH.search(parsed.path):
            continue
        text = _text(inner)
        if url not in links and 2 <= len(text) <= 150:
            links[url] = text
        if len(links) >= MAX_JOB_PAGES:
            break
    return links


# Pages that build their JobPosting data in the browser from script variables (Parsons' Webflow site, 2026-12-10:
# `var jobTitle = "..."; var postedDate = "Nov 19, 2026"; var addressLocality = "Aberdeen"; ...`), so the HTML has no
# JSON-LD and its <h1> is a menu heading ("Where we work").
_SCRIPT_VAR = re.compile(r"""\bvar\s+(jobTitle|jobDescriptionHtml|postedDate|addressLocality|addressRegion|addressCountry)\s*=\s*("(?:[^"\\]|\\.)*")\s*;""")


def _script_job(page: str, url: str) -> NormalizedJob | None:
    import json

    found = {}
    for name, literal in _SCRIPT_VAR.findall(page):
        try:
            found.setdefault(name, json.loads(literal))
        except ValueError:
            continue
    title = _text(found.get("jobTitle") or "")
    if not title or len(title) > 300:
        return None
    place = ", ".join(p.strip() for p in (found.get(k) or "" for k in ("addressLocality", "addressRegion", "addressCountry")) if p.strip())
    description = html_to_text(htmllib.unescape(found.get("jobDescriptionHtml") or ""))
    return NormalizedJob(
        external_id=url, title=title, url=url, locations=[place] if place else [],
        remote="remote" in (title + " " + place).lower(), description=description[:20_000],
        posted_at=_posted(found.get("postedDate") or ""),
    )


def _page_job(page: str, url: str, link_text: str) -> NormalizedJob | None:
    ld = json_ld_jobs(page)
    if ld:
        job = _from_ld(ld[0], url)
        if job:
            job.external_id = url
        return job
    if job := _script_job(page, url):
        return job
    h1 = _H1.search(page)
    # The page's <h1>, or the link text, whichever names a role; navigation or team pages name none.
    title = next((t for t in (_text(h1.group(1)) if h1 else "", link_text) if t and len(t) <= 150 and _ROLE.search(t)), "")
    body = html_to_text(re.sub(r"<(script|style|nav|header|footer)\b.*?</\1>", " ", page, flags=re.S | re.I))
    if not title or len(_JOB_MARKERS.findall(body)) < 2:
        return None  # a blog post or team page, not a job
    loc = _LOCATION_LINE.search(body)
    date = _DATE_LINE.search(body)
    return NormalizedJob(
        external_id=url, title=title[:300], url=url, locations=[loc.group(1).strip()] if loc else [],
        remote="remote" in (title + " " + (loc.group(1) if loc else "")).lower(), description=body[:20_000],
        posted_at=_posted(date.group(1)) if date else None,
    )


def _posted(text: str):
    from datetime import datetime, timezone
    for fmt in ("%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.replace(".", ""), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _url_title(url: str) -> str:
    """The title a job URL carries: its wordiest path part ("/mobile-associate-retail-sales/job/0026005B..." and
    "/en/jobs/279317/senior-application-security-architect/" both give the title, not the id)."""
    parts = [p for p in urlparse(url).path.split("/") if p]
    best = max(parts, key=lambda p: (len(re.findall(r"[a-z]{2,}", p.lower())), len(p)), default="")
    return best.replace("-", " ").replace("_", " ")


def sitemap_job_links(xml: str, sitemap_url: str) -> list[str]:
    """Same-site job pages a sitemap lists, IT-looking ones first (by the title in the URL)."""
    links = []
    for loc in _LOC.findall(xml):
        url = htmllib.unescape(loc).split("#")[0]
        path = urlparse(url).path
        if _same_site(url, sitemap_url) and _SITEMAP_JOB_PATH.search(path) and not detect_board(url) and url not in links:
            links.append(url)
    rank = {"tech": 0, "edge": 1, "other": 2}
    return sorted(links, key=lambda u: rank.get(classify(_url_title(u)), 2))


_NUMBERED_SITEMAP = re.compile(r"^(.*?sitemap[-_]?)(\d+)(\.xml)$", re.I)
SITEMAP_PARTS_MAX = 20


async def sitemap_parts(client: httpx.AsyncClient, url: str) -> list[tuple[str, str]]:
    """(text, url) of every part of a job sitemap. A sitemap index is read child by child; a numbered sitemap
    (".../sitemap1.xml") also brings its siblings 2, 3... until one lists nothing. Bright Horizons' Phenom site splits
    its ~570 jobs between sitemap1 and sitemap2 and moves jobs between them, so reading only sitemap1 closed and
    reopened ~40 jobs every few hours (2026-12-16). A part that answers an error fails the whole fetch, so a missing
    part never closes the jobs it lists."""
    resp = await client.get(url, follow_redirects=True)
    resp.raise_for_status()
    if "<sitemapindex" in resp.text[:3000].lower():
        out = []
        children = [htmllib.unescape(u) for u in _LOC.findall(resp.text)]
        for child in [u for u in children if urlparse(u).path.lower().endswith(".xml") and _same_site(u, url)][:SITEMAP_PARTS_MAX]:
            r = await client.get(child, follow_redirects=True)
            r.raise_for_status()
            out.append((r.text, str(r.url)))
        return out
    out = [(resp.text, str(resp.url))]
    m = _NUMBERED_SITEMAP.match(url)
    if m:
        for n in range(int(m.group(2)) + 1, int(m.group(2)) + SITEMAP_PARTS_MAX):
            r = await client.get(f"{m.group(1)}{n}{m.group(3)}", follow_redirects=True)
            if r.status_code == 404:
                break
            r.raise_for_status()
            if "<urlset" not in r.text[:3000].lower() or not _LOC.search(r.text):
                break  # an empty part (or the home page a missing part redirects to): the last one was the end
            out.append((r.text, str(r.url)))
    return out


# Sitemap pages read that weren't a job (a role overview, a blog post) or that robots.txt disallows: not read again
# while this process runs (Publix's sitemap lists ~430 store-role pages beside its corporate jobs).
_not_jobs: set[str] = set()


# Job-board and aggregator hosts: a careers page whose jobs link there lists other employers' jobs. houston.com/jobs
# (the Greater Houston Partnership's board of Adzuna listings) was tracked as "Houston Advanced Research Center" and
# put 2,953 other employers' jobs under that name (found 2026-12-20).
_JOB_BOARD_HOSTS = re.compile(r"(?:^|\.)(?:adzuna|indeed|ziprecruiter|linkedin|glassdoor|jooble|talent|careerbuilder|"
                              r"monster|simplyhired|jobs2careers|recruit|careerjet|whatjobs|jobrapido|neuvoo|"
                              r"snagajob|dice|builtin|wellfound|getwork|lensa)\.(?:com|net|co|io)$", re.I)


def on_job_board(url: str) -> bool:
    return bool(_JOB_BOARD_HOSTS.search(urlparse(url or "").hostname or ""))


class WebsiteAdapter(Adapter):
    ats = "website"
    min_interval_minutes = 60

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(), **kw
    ) -> list[NormalizedJob]:
        jobs = await self._fetch(client, slug, known_ids=known_ids)
        own = [j for j in jobs if not on_job_board(j.url)]
        if jobs and not own:
            raise ValueError("this page lists jobs on a job board (other employers' jobs), not its own")
        return own

    async def _fetch(
        self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset()
    ) -> list[NormalizedJob]:
        url = slug if "://" in slug else "https://" + slug
        if urlparse(url).path.lower().endswith(".xml"):
            return await self._from_sitemap(client, url, known_ids)
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        page, page_url = resp.text, str(resp.url)

        jobs = [j for j in (_from_ld(p, page_url) for p in json_ld_jobs(page)) if j]
        if jobs:
            return jobs

        links = job_links(page, page_url)
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def one(link: str, text: str) -> NormalizedJob | None:
            if link in known_ids:  # already saved with its full description
                return NormalizedJob(external_id=link, title=text, url=link)
            async with sem:
                try:
                    r = await client.get(link, follow_redirects=True)
                except httpx.HTTPError:
                    return None
            return _page_job(r.text, link, text) if r.status_code == 200 else None

        jobs = [j for j in await asyncio.gather(*(one(u, t) for u, t in links.items())) if j]
        return jobs or inline_jobs(page, page_url)

    async def _from_sitemap(self, client: httpx.AsyncClient, url: str, known_ids: Set[str]) -> list[NormalizedJob]:
        links = []
        for text, final_url in await sitemap_parts(client, url):
            links += [u for u in sitemap_job_links(text, final_url) if u not in links]
        rank = {"tech": 0, "edge": 1, "other": 2}
        links.sort(key=lambda u: rank.get(classify(_url_title(u)), 2))
        if not links:
            raise ValueError(f"{url}: the sitemap lists no job pages")
        known = [NormalizedJob(external_id=u, title=_url_title(u), url=u) for u in links if u in known_ids]
        new = [u for u in links if u not in known_ids and u not in _not_jobs][:SITEMAP_PAGES_PER_FETCH]
        parts = urlparse(url)
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
        refused = []  # a 403/429 (a rate limit or a bot check): no more pages this fetch

        async def one(link: str) -> NormalizedJob | None:
            if refused:
                return None
            if not await http_util.robots_allows(client, f"{parts.scheme}://{parts.netloc}", urlparse(link).path or "/"):
                _not_jobs.add(link)
                return None
            async with sem:
                try:
                    r = await client.get(link, follow_redirects=True)
                except httpx.HTTPError:
                    return None  # tried again next poll
            if r.status_code in (403, 429):
                refused.append(r.status_code)
            if r.status_code in (404, 410):  # taken down but still in the sitemap (Parsons): not asked again
                _not_jobs.add(link)
            if r.status_code != 200:
                return None
            job = _page_job(r.text, link, "")
            if job is None:
                _not_jobs.add(link)
            return job

        return known + [j for j in await asyncio.gather(*(one(u) for u in new)) if j]
