"""Job boards from public lists of ATS board slugs, each checked live before it's added.

    python -m app.pipeline.bulk_discovery board-lists [--dry-run] [--ats greenhouse lever ...] [--limit N]

Researched 2026-11-12 (both MIT-licensed, raw GitHub files):
- Riley-Dorrington/job-board-aggregator `data/{ats}_companies.json`: JSON arrays of slugs, refreshed daily by its
  own scraper: Greenhouse ~8,300, Lever ~4,400, Ashby ~3,200, Workday ~11,900 (`tenant|wdN|site`, our format),
  BambooHR ~11,300, iCIMS ~10,100 (portal subdomains such as `careers-acme`). Some slugs are junk.
- veresk06/open-ats-feed `actor/data/companies.json` (as of 2026-09): slugs found in Common Crawl and checked
  against each vendor's API, with a `live` list per provider: Greenhouse, Ashby, Lever, Breezy, Recruitee
  (and Teamtailor, which we have no adapter for).

Against our sources on 2026-11-12 that was ~45,000 untracked slugs, too many to add blindly: dead or non-US
boards would cost polls. So each is fetched once (`vet`), with the ATS's own adapter where one list request
gives every job's place (Greenhouse, Lever, Ashby, BambooHR, Breezy, Recruitee, iCIMS: passed `ALL_KNOWN`, so
no per-job detail request is made), and with a single 20-job list call for Workday. A board is added only if
at least one job is in the US (`filters.is_us_location`). Each verdict is kept in `probe_cache`
(`bl:{ats}:{slug}`, `found` = "us:N" or "no"), so later runs skip slugs checked in the last `RECHECK_DAYS`.
"""

import asyncio
import logging
import re
from collections.abc import Set
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Company, ProbeCache
from app.pipeline.filters import is_us_location
from app.pipeline.harvest import board_key, name_from_slug

log = logging.getLogger(__name__)

RAW = "https://raw.githubusercontent.com"
RILEY = f"{RAW}/Riley-Dorrington/job-board-aggregator/main/data/" + "{ats}_companies.json"
RILEY_ATS = ("greenhouse", "lever", "ashby", "workday", "bamboohr", "icims")
OPEN_ATS = f"{RAW}/veresk06/open-ats-feed/main/actor/data/companies.json"
OPEN_ATS_PROVIDERS = ("greenhouse", "ashby", "lever", "breezy", "recruitee")
# storesignalhq/ats-job-boards (CC BY 4.0, "StoreSignal ATS job boards directory", refreshed about monthly; added
# 2026-12-05): ~15,600 boards with at least one open job, found in Common Crawl and checked against each API, as
# CSV `ats,slug,company_name,open_jobs,board_url,api_url`. Greenhouse, Ashby, Recruitee, Lever and (since `vet`
# reads it, 2026-12-05) SmartRecruiters are read; Workable is not (covered by its job search).
STORESIGNAL = f"{RAW}/storesignalhq/ats-job-boards/main/boards.csv"
# Employer names the lists give, by board_key: used instead of a name made from the slug when a board is added.
LIST_NAMES: dict[tuple[str, str], str] = {}
SUPPORTED = ("greenhouse", "lever", "ashby", "bamboohr", "breezy", "recruitee", "icims", "workday",
             # 2026-12-05, for Common Crawl's boards: one list request each (SmartRecruiters pages its list;
             # with every id "known" none of them reads a job page)
             "smartrecruiters", "rippling", "gem", "jobvite", "pinpoint",
             # 2026-12-07: Paylocity's list page carries every job's place (job pages only for new ids)
             "paylocity",
             # 2026-12-19: one JSON feed per board
             "jobscore",
             # 2026-12-20: one RSS feed per Teamtailor site
             "teamtailor",
             # 2026-12-20: one JSON list per ApplicantPro site (plus its /jobs/ page once for the domain id)
             "applicantpro",
             "ukg", "brassring",
             # 2026-12-24: one session page plus a 100-job list request
             "paycom",
             # 2026-12-24: one RSS feed per Taleo Business Edition site
             "taleobe",
             "peopleadmin", "cornerstone", "pageup",
             # 2026-12-12: Comeet answers every position in one list request (details only for unknown ids)
             "comeet")
# 8, not 20 (2026-11-30): the check shares the server's address with the polls, and Greenhouse and Workable both
# rate-limited that address by volume in November. Others: DEFAULT_CONCURRENCY (their own small servers).
CONCURRENCY = {"greenhouse": 8, "lever": 8, "ashby": 8, "smartrecruiters": 3, "rippling": 3, "gem": 3, "jobvite": 3,
               "paylocity": 2}
DEFAULT_CONCURRENCY = 6
RECHECK_DAYS = 30
_SLUG_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._|-]{1,120}$")


class _AllKnown(Set):
    """known_ids that contains every id: adapters then skip per-job detail requests."""

    def __contains__(self, item) -> bool:
        return True

    def __iter__(self):
        return iter(())

    def __len__(self) -> int:
        return 1  # truthy: Greenhouse's "first scan" (content=true) is for an empty known_ids


ALL_KNOWN = _AllKnown()


def normalize_slug(ats: str, slug: str) -> str | None:
    """The list's slug in our form, or None for one we can't use."""
    slug = (slug or "").strip().strip("/")
    if not _SLUG_OK.match(slug):
        return None
    if ats == "icims":
        slug = slug.lower().removesuffix(".icims.com")
        if slug.startswith("careers-"):
            return slug.removeprefix("careers-")  # our slug: careers-{slug}.icims.com
        return f"{slug}.icims.com"  # another prefix (uscareers-acme...): the full host works too
    if ats == "workday":
        parts = slug.split("|")
        if len(parts) != 3 or not all(parts) or "." in parts[2]:
            return None  # a site named after a file (robots.txt) is no career site
        return slug
    if "|" in slug:
        return None
    return slug


def parse_lists(riley: dict[str, list], open_ats: dict) -> list[tuple[str, str]]:
    """(ats, slug) from both lists, in our slug form, without duplicates."""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for ats, slugs in riley.items():
        for s in slugs or []:
            if isinstance(s, str) and (n := normalize_slug(ats, s)):
                out.setdefault(board_key(ats, n), (ats, n))
    for ats, data in ((open_ats or {}).get("providers") or {}).items():
        if ats not in OPEN_ATS_PROVIDERS:
            continue
        for row in data.get("live") or []:
            s = row[0] if isinstance(row, list) and row else row
            if isinstance(s, str) and (n := normalize_slug(ats, s)):
                out.setdefault(board_key(ats, n), (ats, n))
    return list(out.values())


def parse_storesignal(text: str) -> list[tuple[str, str, str]]:
    """(ats, slug, company name) from StoreSignal's boards.csv, for the platforms we can check, in our slug form."""
    import csv
    import io

    out = []
    for row in csv.DictReader(io.StringIO(text or "")):
        ats = (row.get("ats") or "").strip().lower()
        if ats in SUPPORTED and (n := normalize_slug(ats, row.get("slug") or "")):
            out.append((ats, n, (row.get("company_name") or "").strip()[:200]))
    return out


async def fetch_lists(client: httpx.AsyncClient) -> list[tuple[str, str]]:
    riley: dict[str, list] = {}
    for ats in RILEY_ATS:
        try:
            r = await client.get(RILEY.format(ats=ats))
            riley[ats] = r.json() if r.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            riley[ats] = []
        log.info("Riley-Dorrington %s: %d slugs", ats, len(riley[ats]))
    try:
        r = await client.get(OPEN_ATS)
        open_ats = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        open_ats = {}
    out = parse_lists(riley, open_ats)
    seen = {board_key(a, s) for a, s in out}
    try:
        r = await client.get(STORESIGNAL)
        rows = parse_storesignal(r.text) if r.status_code == 200 else []
    except httpx.HTTPError:
        rows = []
    log.info("StoreSignal: %d boards on platforms we check", len(rows))
    for ats, slug, name in rows:
        key = board_key(ats, slug)
        if name:
            LIST_NAMES[key] = name
        if key not in seen:
            seen.add(key)
            out.append((ats, slug))
    return out


async def _workday_jobs(client: httpx.AsyncClient, slug: str) -> list[tuple[str, bool, str]]:
    from app.sources.workday import board_host

    tenant, wd, site = slug.split("|")
    r = await client.post(f"{board_host(tenant, wd)}/wday/cxs/{tenant}/{site}/jobs",
                          json={"limit": 20, "offset": 0, "searchText": "", "appliedFacets": {}})
    r.raise_for_status()
    out = []
    for p in r.json().get("jobPostings") or []:
        text = p.get("locationsText") or ""
        if not re.fullmatch(r"\d+ Locations", text):  # a count, not a place
            out.append((text, "remote" in (p.get("remoteType") or text).lower(), p.get("title") or ""))
    return out


_EURO_TITLE = re.compile(r"\((?:[mwfhd]\s*/\s*){1,2}[mwfhd]\)|\bF/H\b|\bH/F\b|\ball genders\b|\bm/w/d\b|\bw/m/d\b", re.I)


async def vet(client: httpx.AsyncClient, ats: str, slug: str) -> tuple[int, int, int] | None:
    """(jobs seen, US jobs, US IT jobs) on the board, or None if it can't be read (dead, wrong slug, blocked).

    An IT job here is one whose title `tech_roles.classify` calls clearly IT ("tech"). The feed also keeps "could
    be IT" titles ("edge") so no IT job is lost, but that is too loose to add a whole employer on: the E-Verify
    pass (2026-12-11) added a fruit-bouquet chain on "Fruit Expert and Designer", a hospital cleaning firm on
    "Floor Tech" and hotels on "Engineer"."""
    from app.pipeline.tech_roles import classify
    from app.sources import ADAPTERS

    try:
        if ats == "workday":
            places = await _workday_jobs(client, slug)
        else:
            jobs = await ADAPTERS[ats].fetch(client, slug, full=True, known_ids=ALL_KNOWN, first_scan=False)
            places = [(" | ".join(j.locations), j.remote, j.title) for j in jobs]
    except Exception:  # noqa: BLE001 - any failure means "not a board we can use"
        return None
    if ats in ("peopleadmin", "cornerstone"):
        # US colleges' sites, whose feeds often place a job only on "Campus" (2026-12-21): a job counts as US
        # unless its place is a real place abroad.
        us = [title for text, remote, title in places
              if "," not in text or is_us_location(text, remote)]
    elif places and not any(text for text, _remote, _title in places):
        # A list with no places at all can't say which jobs are in the US. Only Avature's search pages are judged
        # by their titles alone (places are on the job pages, which a check never reads: St. Jude's 219 read
        # "0 US"); elsewhere a place-less list is no evidence (2026-12-13: Bull's French SuccessFactors site,
        # Pester's German one and Prodware's Spanish portal went in that way). European gender tags ("m/w/d",
        # "F/H", "all genders") never count.
        us = ([title for _text, _remote, title in places if not _EURO_TITLE.search(title)]
              if ats == "avature" else [])
    else:
        us = [title for text, remote, title in places if is_us_location(text, remote)]
    return len(places), len(us), sum(1 for title in us if classify(title) == "tech")


def _verdict(found: str | None) -> tuple[int, int | None]:
    """(US jobs, US IT jobs) from a saved verdict: "us:N it:M", or "us:N" from before IT jobs were counted
    (IT unknown: None), or "no"."""
    us, it = 0, None
    for part in (found or "").split():
        key, _, value = part.partition(":")
        if key in ("us", "it") and value.isdigit():
            if key == "us":
                us = int(value)
            else:
                it = int(value)
    return us, it


def _us_jobs(found: str | None) -> int:
    return _verdict(found)[0]


def _found(result: tuple[int, ...] | None) -> str:
    if not result or not result[1]:
        return "no"
    return f"us:{result[1]}" + (f" it:{result[2]}" if len(result) > 2 else "")


# Test and sandbox boards (2026-12-12: the nightly check added SmartRecruiters' "Rhaegal - Arago Sandbox", 587 sample
# jobs, and a Rippling "Dunder Mifflin<guid>" board of test postings; Gem's vercel-ats-sandbox before that).
_TEST_BOARD = re.compile(r"sandbox|(?<![a-z])(?:test|demo|dummy)(?![a-z])|dunder[ -]?mifflin", re.I)
_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def is_test_board(ats: str, slug: str, name: str = "") -> bool:
    """A sandbox, test or demo board, or a slug with a GUID glued on (a copy an ATS made for testing). Paylocity and
    ADP boards are GUIDs by design, and so are UKG's (`{host}/{tenant}/{board guid}`)."""
    if _TEST_BOARD.search(slug.replace("_", "-")) or _TEST_BOARD.search(name or ""):
        return True
    return ats not in ("paylocity", "adp", "ukg", "paycom") and bool(_GUID.search(slug))


async def from_board_lists(client: httpx.AsyncClient, only: list[str] | None = None, dry_run: bool = False,
                           limit: int | None = None, max_add: int | None = None, it_only: bool = False,
                           candidates: list[tuple[str, str]] | None = None) -> int:
    """Check every untracked slug on the lists and add the boards with US jobs.

    `it_only` (2026-11-30, the feed is for IT job seekers): add only boards with at least one US IT job, the
    most US IT jobs first. A board checked before IT jobs were counted is checked again.

    `max_add` adds only that many (the most US jobs first): a new board's first scan saves its whole list, and
    2,459 at once (2026-11-13) left the fast lane saving first scans for about an hour while existing boards
    waited. The rest keep their verdicts, so the next run adds the next batch without checking again."""
    if candidates is None:  # else boards found elsewhere (Common Crawl), checked the same way
        candidates = await fetch_lists(client)
    since = datetime.now(timezone.utc) - timedelta(days=RECHECK_DAYS)
    with SessionLocal() as session:
        tracked = {board_key(c.ats, c.slug) for c in session.scalars(select(Company))}
        recent = {k: found for k, at, found in session.execute(
            select(ProbeCache.company_key, ProbeCache.probed_at, ProbeCache.found)
            .where(ProbeCache.company_key.like("bl:%"))) if at and at >= since}
    untracked = [(a, s) for a, s in candidates
                 if a in SUPPORTED and (not only or a in only) and board_key(a, s) not in tracked
                 and not is_test_board(a, s, LIST_NAMES.get(board_key(a, s), ""))]
    # Checked recently (a dry run, or a run cut short): its verdict stands, and a board with US jobs is added.
    def key(a: str, s: str) -> str:
        return f"bl:{a}:{s.lower()}"

    def rank(us: int, it: int | None) -> int:
        return (it or 0) if it_only else us

    unknown_it = {key(a, s) for a, s in untracked
                  if it_only and _verdict(recent.get(key(a, s)))[0] and _verdict(recent.get(key(a, s)))[1] is None}
    cached = [(a, s, rank(*_verdict(recent.get(key(a, s))))) for a, s in untracked
              if (recent.get(key(a, s)) or "").startswith("us:") and key(a, s) not in unknown_it]
    cached = [c for c in cached if c[2] > 0]
    todo = [(a, s) for a, s in untracked if key(a, s) not in recent or key(a, s) in unknown_it]
    if limit:
        todo = todo[:limit]
    log.info("board lists: %d slugs, %d untracked and not checked in %d days", len(candidates), len(todo), RECHECK_DAYS)

    sems = {a: asyncio.Semaphore(CONCURRENCY.get(a, DEFAULT_CONCURRENCY)) for a in SUPPORTED}
    verdicts: list[tuple[str, str, tuple[int, int] | None]] = []
    done = 0

    async def one(ats: str, slug: str) -> None:
        nonlocal done
        async with sems[ats]:
            result = await vet(client, ats, slug)
        verdicts.append((ats, slug, result))
        done += 1
        if done % 1000 == 0:
            log.info("board lists: %d / %d checked, %d with US jobs so far", done, len(todo),
                     sum(1 for *_, r in verdicts if r and r[1]))

    await asyncio.gather(*(one(a, s) for a, s in todo))
    fresh = [(a, s, rank(r[1], r[2] if len(r) > 2 else None)) for a, s, r in verdicts if r and r[1] > 0]
    good = sorted([g for g in fresh if g[2] > 0] + cached, key=lambda g: -g[2])
    waiting = 0
    if max_add is not None and len(good) > max_add:
        good, waiting = good[:max_add], len(good) - max_add
    by_ats: dict[str, list[int]] = {}
    for a, s, r in verdicts:
        row = by_ats.setdefault(a, [0, 0, 0, 0, 0, 0])  # checked, readable, with US jobs, US jobs, with IT, IT
        row[0] += 1
        if r:
            row[1] += 1
            if r[1]:
                row[2] += 1
                row[3] += r[1]
            if len(r) > 2 and r[2]:
                row[4] += 1
                row[5] += r[2]
    for a, (n, ok, us, jobs, with_it, it) in sorted(by_ats.items()):
        log.info("  %-12s checked %6d  readable %6d  with US jobs %6d (%d US jobs)  with US IT jobs %6d (%d)",
                 a, n, ok, us, jobs, with_it, it)

    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        for a, s, r in verdicts:
            session.merge(ProbeCache(company_key=key(a, s)[:200], probed_at=now, found=_found(r)))
        if not dry_run:
            for a, s, _ in good:
                name = LIST_NAMES.get(board_key(a, s)) or name_from_slug(s.split("|")[0].removesuffix(".icims.com"))
                session.add(Company(name=name, ats=a, slug=s, enabled=True))
        session.commit()
    log.info("board lists: %d boards with US %sjobs (%d from earlier checks)%s%s", len(good), "IT " if it_only else "", len(cached),
             " (dry run: not added)" if dry_run else " added", f"; {waiting} more wait for the next run" if waiting else "")
    return len(good)


# The daily refresh (2026-12-12, the user's request): the lists grow (StoreSignal monthly, Riley daily) and a "no"
# verdict expires after RECHECK_DAYS, but nothing ran from_board_lists after the first rollouts, so new boards on
# the lists were never added. Once a day, in the night's quiet hours (UTC), the hourly upkeep checks up to
# REFRESH_CHECKS slugs not checked in 30 days (the 30-day expiry spreads ~56k slugs over the month) and adds up to
# REFRESH_MAX_ADD boards with a US clearly-IT job. Workday is left out: its Cloudflare challenge would save "no"
# for 30 days.
REFRESH_HOURS_UTC = range(6, 11)  # 1-6 AM Eastern
REFRESH_CHECKS = 3000
REFRESH_MAX_ADD = 100


def refresh_step(session, now: datetime | None = None) -> dict | str:
    """One daily run of the board-list check (see above); the hourly upkeep calls it every hour."""
    from app.sources import http_util

    now = now or datetime.now(timezone.utc)
    if now.hour not in REFRESH_HOURS_UTC:
        return "not in the night window"
    marker = f"boardlists:{now.date().isoformat()}"
    if session.get(ProbeCache, marker):
        return "done today"
    session.merge(ProbeCache(company_key=marker, probed_at=now, found="started"))
    session.commit()

    async def go() -> int:
        async with http_util.client(timeout=30, follow_redirects=True,
                                    headers={"User-Agent": http_util.bot_user_agent()}) as client:
            return await from_board_lists(client, only=[a for a in SUPPORTED if a != "workday"], it_only=True,
                                          limit=REFRESH_CHECKS, max_add=REFRESH_MAX_ADD)

    added = asyncio.run(go())
    session.merge(ProbeCache(company_key=marker, probed_at=datetime.now(timezone.utc), found=f"added:{added}"))
    session.commit()
    return {"added": added}
