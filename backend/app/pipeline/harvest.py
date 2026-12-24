"""Find new company boards in aggregator job links.

Most jobs on aggregators (SimplifyJobs, Google Jobs, The Muse...) link to the employer's own ATS
board, e.g. https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/... . Each such link
tells us a board we can poll directly, so every job that employer posts reaches us minutes after
posting instead of whenever the aggregator picks it up. No network requests: only URL parsing.
"""

import logging
import re
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Company
from app.pipeline.detect import detect_board
from app.sources import auto_addable

log = logging.getLogger(__name__)

# Big-company sites tracked by one hand-made source each: a link to them is never a new board.
_SINGLETONS = {"amazon", "microsoft", "google", "apple"}


_OPAQUE = re.compile(r"[0-9a-fA-F]{12,}|\d+")
# Boards whose slug is an id but whose API names the employer (Paycom's company-name): kept as candidates, named
# when added (2026-12-24).
NAMED_BY_API = ("paycom",)


def board_key(ats: str, slug: str) -> tuple[str, str]:
    return ats, slug.lower()


_GUID_TAIL = re.compile(r"[-_]?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def name_from_slug(slug: str, keep_portal_words: bool = False) -> str:
    """"acme-labs" -> "Acme Labs"; a Workday "tenant|wd5|Site" -> its tenant; a website URL -> its host."""
    base = slug.split("|")[0]
    if "://" in base:
        base = base.split("://", 1)[1].split("/")[0].removeprefix("www.").split(".")[0]
    # "getaround-bfe987b9-0ea4-..." (Polymer, Ashby): the id is no part of the name ("Getaround Bfe987B9 0Ea4 ...").
    base = _GUID_TAIL.sub("", base) or base
    return _tidy_slug_name(base, keep_portal_words)


# A web address's ending glued to the slug: "atg-intelligence-com" (Gem), "us-corp-footlocker.icims.com".
# Only .com and .io: "-net", "-org", "-fyi" are often real words ("Community Health Net[work]").
_DOMAIN_TAIL = re.compile(r"(?:\.icims\.com|[-_.](?:com|io))$", re.I)


_PORTAL_PREFIX = re.compile(r"^(?:(?:external|internal|global|us)[-_])?(?:careers?|jobs)[-_](?=[a-z0-9]{3})", re.I)


# A portal word glued or joined to the end: "koothjobs" -> "Kooth", "aalyria-careers" -> "Aalyria".
_PORTAL_SUFFIX = re.compile(r"(?<=[a-z0-9]{3})[-_]?(?:careers?|jobs)$", re.I)


def _tidy_slug_name(base: str, keep_portal_words: bool = False) -> str:
    stem = base
    while (shorter := _DOMAIN_TAIL.sub("", stem)) != stem and shorter:
        stem = shorter
    # A portal address's own words ("external-careers-friedkin.icims.com") are not the employer's name.
    if not keep_portal_words:
        stem = _PORTAL_PREFIX.sub("", stem) or stem
        stem = _PORTAL_SUFFIX.sub("", stem) or stem  # "koothjobs", "aalyria-careers" (2026-12-20)
    name = stem.replace("-", " ").replace("_", " ").title()
    return re.sub(r"(?<= )Ai$", "AI", name)  # "Blaze Ai" -> "Blaze AI"


def legacy_name_from_slug(slug: str) -> str:
    """What name_from_slug gave before 2026-12-15 ("Atg Intelligence Com"): boards added then still carry it."""
    base = slug.split("|")[0]
    if "://" in base:
        base = base.split("://", 1)[1].split("/")[0].removeprefix("www.").split(".")[0]
    base = _GUID_TAIL.sub("", base) or base
    return base.replace("-", " ").replace("_", " ").title()


def clean_name(name: str | None) -> str:
    name = (name or "").strip()
    return name if 0 < len(name) <= 80 else ""


def board_candidates(urls: Iterable[str]) -> list[tuple[str, str]]:
    """(ats, slug) of every board linked, by the rules harvest() adds boards by, in first-seen order: for lists of
    links too long to add blind (Common Crawl), which board_lists.from_board_lists then checks for US IT jobs."""
    seen: set[tuple[str, str]] = set()
    out = []
    for url in urls:
        hit = detect_board(url)
        if not hit or hit[0] in _SINGLETONS or not auto_addable(hit[0]):
            continue
        key = board_key(*hit)
        if key in seen or (hit[0] not in NAMED_BY_API and _OPAQUE.fullmatch(name_from_slug(hit[1]).replace(" ", ""))):
            continue
        seen.add(key)
        out.append(hit)
    return out


def harvest(session: Session, links: Iterable[tuple[str, str]], limit: int) -> list[Company]:
    """Add up to `limit` untracked boards found in (company name, job URL) pairs. Doesn't commit.

    Boards linked by more jobs go first, so a capped run adds the most active employers.
    """
    if limit <= 0:
        return []
    tracked = {board_key(c.ats, c.slug) for c in session.scalars(select(Company))}
    found: dict[tuple[str, str], tuple[str, str, str]] = {}  # key -> (ats, slug, company name)
    counts: dict[tuple[str, str], int] = {}  # key -> how many jobs link to it
    for name, url in links:
        hit = detect_board(url)
        if not hit or hit[0] in _SINGLETONS or not auto_addable(hit[0]):
            continue
        key = board_key(*hit)
        if key in tracked:
            continue
        counts[key] = counts.get(key, 0) + 1
        board_name = clean_name(name) or name_from_slug(hit[1])
        if _OPAQUE.fullmatch(board_name.replace(" ", "")):
            continue  # an ID (ADP's career-center GUIDs) would be the employer's name in the feed
        found.setdefault(key, (hit[0], hit[1], board_name))

    added = []
    for key in sorted(found, key=lambda k: -counts[k])[:limit]:
        ats, slug, name = found[key]
        company = Company(name=name, ats=ats, slug=slug)
        session.add(company)
        added.append(company)
        log.info("Harvested %s board for %s: %s", ats, name, slug)
    return added
