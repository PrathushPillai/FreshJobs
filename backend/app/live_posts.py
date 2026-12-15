"""Real people posting about a job, from places that allow reading them (the Reach out tab, 2026-12-15).

- Hacker News: a "Who is hiring?" job is a comment written by the person hiring (often a founder or engineer),
  usually with an email. `hn_poster` gives the commenter's handle, profile and comment links (the author comes
  from the public Algolia HN API, one request, cached) and the emails written in the post.
- Y Combinator startups: YC's company pages name the founders, with their LinkedIn and X links, and its job
  pages the hiring manager; at a startup of a few dozen people the founder is usually who hires. The YC poll
  saves the founders on the source (Company.people) at no extra request; `startup_team` shows them for any job
  at that startup. (Mastodon's tech servers need a login for hashtags; #getfedihired is mostly job seekers.)
- Bluesky: its public API (api.bsky.app; bsky.app/robots.txt invites API use) has full-text post search.
  `bluesky_posts` looks for recent posts by people saying the employer is hiring, for this role or their own
  team. A live check (2026-12-15: Anthropic, Stripe, Datadog, NVIDIA, Microsoft) found mostly job-board bots and
  chatter, so those are left out (bot accounts and bot wording, the name far from "hiring", neither the role
  nor a first-person "we're hiring"): it shows little, but what it shows is a person.

LinkedIn is never read: its User Agreement forbids automated access. Its live searches are links the user opens
in their own browser (app/outreach.py). Mastodon was looked at too: its full-text search needs a login, and its
hashtag timelines are mostly job-board bots, so it isn't used.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from app.recruiters import core_title, short_company

UA = "FreshJobsBot/1.0 (+https://freshjobs-prathu.duckdns.org/bot.html)"
HN_ITEM = "https://hn.algolia.com/api/v1/items/{id}"
BSKY_SEARCH = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"
BSKY_DAYS = 30  # posts older than this are about other openings
BSKY_MAX = 6  # posts shown
CACHE_SECONDS = 3 * 3600

_cache: dict[str, tuple[float, object]] = {}

_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+(?:@|\s*[\[(]\s*at\s*[\])]\s*)[\w-]+(?:(?:\.|\s*[\[(]\s*dot\s*[\])]\s*)[\w-]+)+", re.I)
_AT = re.compile(r"\s*[\[(]\s*at\s*[\])]\s*", re.I)
_DOT = re.compile(r"\s*[\[(]\s*dot\s*[\])]\s*", re.I)
_HIRING = re.compile(r"\b(hiring|we'?re looking for|join (?:our|my|the) team|open role|open position|now recruiting|"
                     r"apply (?:here|now|today)|job opening|is looking for)\b", re.I)
_JOB_BOARD = re.compile(r"job|gig|hire|hiring|career|remote|recruit|vacanc|tracker|alert|interview|talent|web3|"
                        r"spotd|opening|work.?in", re.I)
# What job-board bots write: "Apply here", "Job Alert", "Swipe & apply", emoji fields ("📍 Location:").
_BOT_TEXT = re.compile(r"apply here|job alert|swipe|position:|company:|open roles:|new (?:remote )?job|"
                       r"roles verified|\U0001F4CD|\U0001F3E2|\U0001F4BC", re.I)
# A person saying they or their team hire: the posts worth writing back to.
_FIRST_PERSON = re.compile(r"\b(we'?re hiring|we are hiring|i'?m hiring|i am hiring|my team is hiring|our team is hiring|"
                           r"(?:my|our) team is (?:looking|growing)|join (?:my|our) team|we'?re looking for|i'?m looking for|"
                           r"(?:dm|message) me|reach out to me|hiring manager here|my (?:new )?team)\b", re.I)
# A first-person post must be about tech hiring, not a clinical study or a newsroom.
_TECH = re.compile(r"\b(engineers?|engineering|developers?|software|data|scientists?|ml|ai|machine learning|"
                   r"product|security|analysts?|designers?|research(?:ers?)?|devops|sre|infra\w*|platform|"
                   r"backend|frontend|full.?stack|cloud|it)\b", re.I)
NEAR = 80  # characters between the employer's name and the hiring words
_STOP = {"senior", "junior", "staff", "principal", "lead", "sr", "jr", "i", "ii", "iii", "iv", "the", "and", "of",
         "for", "remote", "hybrid", "us", "usa", "new", "grad", "intern"}


def _cached(key: str, make):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    value = make()
    _cache[key] = (time.monotonic(), value)
    return value


def emails_in(text: str) -> list[str]:
    """Emails written in a post, including the "name [at] company [dot] com" forms people use against spam."""
    out = []
    for m in _EMAIL.findall(text or ""):
        e = _DOT.sub(".", _AT.sub("@", m)).strip(".").lower()
        if "@" in e and "." in e.split("@", 1)[1] and e not in out:
            out.append(e)
    return out[:3]


def hn_poster(comment_id: str, text: str, client: httpx.Client | None = None) -> dict | None:
    """Who wrote a Hacker News "Who is hiring?" job: handle, links and the emails in the post."""
    if not str(comment_id).isdigit():
        return None

    def author():
        try:
            with (client or httpx.Client(timeout=8, headers={"User-Agent": UA})) as c:
                r = c.get(HN_ITEM.format(id=comment_id))
                return (r.json().get("author") or "") if r.status_code == 200 else ""
        except (httpx.HTTPError, ValueError):
            return ""

    handle = _cached(f"hn:{comment_id}", author)
    return {
        "handle": handle or None,
        "profile_url": f"https://news.ycombinator.com/user?id={handle}" if handle else None,
        "comment_url": f"https://news.ycombinator.com/item?id={comment_id}",
        "emails": emails_in(text),
    }


_MANAGER = re.compile(r"^Hiring manager: ([^.\n]{3,80})\.", re.M)


def startup_team(session, job) -> dict | None:
    """The people a YC startup names for this job: the hiring manager on YC's job page (kept in the description
    as "Hiring manager: ..."), and the founders from its YC company page (Company.people, saved by the poll).
    A job at a YC company listed on another board (Ashby, Greenhouse...) finds the YC source by the employer's
    name, so its founders show too."""
    from urllib.parse import urlencode

    from sqlalchemy import func, select

    from app.models import Company

    yc = job.company if job.company.ats == "yc" else None
    if yc is None:
        names = {n.lower() for n in (job.company_name or "", short_company(job.company_name or "")) if n}
        if names:
            yc = session.scalar(select(Company).where(Company.ats == "yc", func.lower(Company.name).in_(names),
                                                      Company.people.isnot(None)).limit(1))
    m = _MANAGER.search(job.description or "") if job.company.ats == "yc" else None
    founders = list((yc.people if yc else None) or [])
    if not founders and not m:
        return None
    co = short_company(job.company_name or (yc.name if yc else ""))
    manager = None
    if m:
        name = m.group(1).strip()
        manager = {"name": name, "search": "https://www.linkedin.com/search/results/people/?"
                   + urlencode({"keywords": f'"{name}" {co}'})}
    return {"company_url": f"https://www.ycombinator.com/companies/{yc.slug}" if yc else None,
            "hiring_manager": manager, "founders": founders}


def _role_words(title: str) -> list[str]:
    words = re.findall(r"[a-z][a-z+#.]*", core_title(title).lower())
    return [w for w in words if w not in _STOP and len(w) > 1]


def _near(text: str, company: str, phrase: re.Pattern) -> bool:
    """The employer's name, as a word, and `phrase` within NEAR characters ("Acme is hiring", "hiring at Acme")."""
    low = text.lower()
    for m in re.finditer(r"(?<![\w])" + re.escape(company.lower()) + r"(?![\w])", low):
        if phrase.search(low[max(0, m.start() - NEAR): m.end() + NEAR]):
            return True
    return False


def pick_posts(posts: list[dict], company: str, title: str, now: datetime | None = None) -> list[dict]:
    """Bluesky posts by people saying the employer is hiring: the name near "hiring", and either the role named
    (every role word) or a first-person "we're / I'm / my team is hiring". Job-board bots, duplicates and posts
    older than BSKY_DAYS are left out. Role matches first, then newest first."""
    now = now or datetime.now(timezone.utc)
    co = short_company(company)
    role = _role_words(title)
    out, seen = [], set()
    for p in posts:
        rec = p.get("record") or {}
        text = rec.get("text") or ""
        if not text or not _near(text, co, _HIRING):
            continue
        author = p.get("author") or {}
        handle = author.get("handle") or ""
        if _JOB_BOARD.search(handle + " " + (author.get("displayName") or "")) or _BOT_TEXT.search(text):
            continue
        low = text.lower()
        role_match = bool(role) and all(re.search(r"(?<![\w])" + re.escape(w), low) for w in role)
        if not role_match and not (_near(text, co, _FIRST_PERSON) and _TECH.search(text)):
            continue
        key = re.sub(r"\W+", " ", low).strip()[:120]
        if key in seen:
            continue
        seen.add(key)
        rkey = (p.get("uri") or "").rsplit("/", 1)[-1]
        try:
            at = datetime.fromisoformat((rec.get("createdAt") or p.get("indexedAt") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at < now - timedelta(days=BSKY_DAYS):
            continue
        out.append({
            "source": "bluesky", "author": author.get("displayName") or handle, "handle": handle,
            "profile_url": f"https://bsky.app/profile/{handle}",
            "url": f"https://bsky.app/profile/{handle}/post/{rkey}",
            "text": text[:400], "at": at.isoformat(), "role_match": role_match,
        })
    out.sort(key=lambda x: x["at"], reverse=True)
    out.sort(key=lambda x: not x["role_match"])  # stable: role matches first, each part newest first
    return out[:BSKY_MAX]


def bluesky_posts(company: str, title: str, client: httpx.Client | None = None) -> list[dict]:
    """Recent Bluesky posts by people saying the employer is hiring (cached a few hours per employer and role)."""
    co = short_company(company or "")
    if len(co) < 2:
        return []

    def search():
        since = (datetime.now(timezone.utc) - timedelta(days=BSKY_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            with (client or httpx.Client(timeout=10, headers={"User-Agent": UA})) as c:
                r = c.get(BSKY_SEARCH, params={"q": f'"{co}" hiring', "sort": "latest", "limit": 100, "since": since})
                if r.status_code != 200:
                    return None
                return r.json().get("posts") or []
        except (httpx.HTTPError, ValueError):
            return None

    posts = _cached(f"bsky:{co.lower()}", search)
    if posts is None:
        _cache.pop(f"bsky:{co.lower()}", None)  # a failure isn't remembered
        return []
    return pick_posts(posts, company, title)
