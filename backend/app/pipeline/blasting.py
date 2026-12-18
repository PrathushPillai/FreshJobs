"""Location blasting: one employer listing the same posting, word for word, in many cities (Indeed bans it).

Past cases, caught by hand before this existed: AO Garcia Agency (Lever, 3,156 copies of 156 work-from-home sales
roles across US and Canadian towns, 2026-11-15) and Syms Strategic Group (JazzHR, 246 jobs of 5 IT titles copied
across cities, 2026-12-03). Such copies get `listing_flag = "blast"`: the listing-quality badge (amber, "Same ad in
many cities") and More -> "Hide possible scams, MLM & mass-posted ads" (`hide_flagged`). Shown, never hidden unasked.

A blast is a cluster of one employer's (company_key) open jobs, not repeats and not clearly non-IT, with
- the same title (loosely: "Java Developer - Austin, TX" and "Java Developer (Remote)" group together),
- the same description once places, numbers and punctuation are taken out (`text_key`: the job's own city and state
  words, and every digit, so "Location: Austin, TX 78701" doesn't make two copies differ),
- at least MIN_COPIES jobs in at least MIN_PLACES different places,
and the copies are pointless as separate listings: either the job is remote (one remote job listed in 40 towns), or
the employer's blasted copies are at least EMPLOYER_SHARE of all its open jobs (AO Garcia, Syms, BC Tech Pro: nearly
all of their jobs). A chain or a big employer hiring one role in many places (Apple's store technical specialists in
20 cities, Tractor Supply's groomers, Marriott's engineers, Capital One's full-stack engineers) has many other jobs,
so its copies are a small share and nothing is flagged. Measured on the server 2026-12-12: 38 employers, 5,287 open
jobs (BC Tech Pro, ATIA, Bluelight, DellFor, Roljobs, Jobgether, Bjak...), and the closed jobs of AO Garcia (3,749
copies) and Syms (649) are caught; numbers in CLAUDE.md.

Cheap by design (13 GB database on a ~10 MB/s disk): titles come index-only from ix_jobs_company_titles, filters
from ix_jobs_id_feed, places from ix_job_locations_job_place; descriptions are read only for the jobs in title
groups of MIN_COPIES or more (~25k jobs, ~20 s on the server). Non-IT jobs keep no description (described NULL), so
they're never examined, and blasting of IT jobs is what matters.

Runs from the hourly upkeep every EVERY_HOURS (`step`), and the health monitor reuses `find_blasts` for the
employers among the newest US jobs (`app/health.py`, "location blasting").

    python -m app.pipeline.blasting --dry-run      # list the blasts, change nothing
    python -m app.pipeline.blasting                # flag them now (the first run is the backfill)
"""

from __future__ import annotations

import argparse
import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

MIN_COPIES = 10  # jobs with the same title and text...
MIN_PLACES = 10  # ...in at least this many different places
EMPLOYER_SHARE = 0.25  # blasted copies at least this share of the employer's open jobs (not a chain)
REMOTE_SHARE = 0.5  # or most copies are remote: the place means nothing
EVERY_HOURS = 3  # upkeep runs hourly; a full pass reads ~25k descriptions, so every 3 hours
STATE_PREFIX = "blast:"  # probe_cache rows: "blast:<company_key>" for each employer flagged, "blast:last-run"
LAST_RUN = STATE_PREFIX + "last-run"
_CHUNK = 500

_WORD = re.compile(r"[a-z]+")
_TITLE_TAIL = re.compile(r"\s+[-–—|]\s+.*$|,.*$")  # " - Austin, TX", " | Remote", ", Latin America"
_TITLE_BRACKETS = re.compile(r"\(.*?\)|\[.*?\]")  # "(Remote)", "[R12345]"
_TITLE_NOISE = re.compile(r"[^a-z+#]+")  # numbers and punctuation


def title_key(title: str) -> str:
    """The title for grouping copies: lowercased, without a place tail, brackets, numbers or punctuation."""
    t = _TITLE_TAIL.sub("", (title or "").lower().strip())
    return " ".join(_TITLE_NOISE.sub(" ", _TITLE_BRACKETS.sub(" ", t)).split())


def text_key(description: str, location: str = "", places: list[tuple] | tuple = ()) -> str:
    """A hash of the description with the job's own place words, every number and all punctuation taken out, so
    copies that differ only in "Location: Austin, TX 78701" hash the same."""
    drop = set(_WORD.findall((location or "").lower()))
    for p in places:
        drop.update(_WORD.findall(" ".join(x or "" for x in p).lower()))
    words = [w for w in _WORD.findall((description or "").lower()) if w not in drop]
    return hashlib.sha1(" ".join(words).encode()).hexdigest()[:16]


@dataclass
class Blast:
    company_key: str
    company_name: str
    title: str
    job_ids: list[int]
    places: int  # different places among the copies
    remote: float  # share of copies that are remote
    reason: str = ""  # "remote" or "most of its jobs"


@dataclass
class _Employer:
    open_jobs: int = 0
    groups: dict = field(default_factory=lambda: defaultdict(list))  # title_key -> [(id, title)]


def _ids(ids) -> str:
    return ",".join(str(int(i)) for i in ids)


def _employers(session, keys: list[str] | None) -> dict[str, _Employer]:
    """Every open job's id and title per employer, index-only (ix_jobs_company_titles)."""
    out: dict[str, _Employer] = defaultdict(_Employer)
    sql = ("SELECT company_key, id, title FROM jobs INDEXED BY ix_jobs_company_titles WHERE closed_at IS NULL "
           "AND company_key IS NOT NULL AND company_key != ''")
    rows = []
    if keys is None:
        rows = session.execute(text(sql)).all()
    else:
        for k in keys:
            rows += session.execute(text(sql + " AND company_key = :k"), {"k": k}).all()
    for key, jid, title in rows:
        e = out[key]
        e.open_jobs += 1
        e.groups[title_key(title)].append((jid, title))
    return out


def _eligible(session, ids: list[int]) -> set[int]:
    """Of these ids, the jobs that count: not a repeat, not clearly non-IT. Index-only (ix_jobs_id_feed)."""
    keep: set[int] = set()
    for i in range(0, len(ids), _CHUNK):
        keep.update(j for (j,) in session.execute(text(
            f"SELECT id FROM jobs INDEXED BY ix_jobs_id_feed WHERE id IN ({_ids(ids[i:i + _CHUNK])}) "
            "AND is_repost = 0 AND it_role IS NOT 'other'")))
    return keep


def _places(session, ids: list[int]) -> dict[int, list[tuple]]:
    out: dict[int, list[tuple]] = defaultdict(list)
    for i in range(0, len(ids), _CHUNK):
        for jid, country, state, city in session.execute(text(
                "SELECT job_id, country, state, city FROM job_locations INDEXED BY ix_job_locations_job_place "
                f"WHERE job_id IN ({_ids(ids[i:i + _CHUNK])})")):
            out[jid].append((city, state, country))
    return out


def find_blasts(session, keys: list[str] | None = None) -> list[Blast]:
    """The blasts among open jobs, for these employers (company_keys) or all of them."""
    employers = _employers(session, keys)
    candidates = {k: {t: g for t, g in e.groups.items() if len(g) >= MIN_COPIES and t}
                  for k, e in employers.items()}
    candidates = {k: g for k, g in candidates.items() if g}
    ids = [jid for groups in candidates.values() for g in groups.values() for jid, _ in g]
    ok = _eligible(session, ids)
    out: list[Blast] = []
    for key, groups in candidates.items():
        clusters: list[Blast] = []
        for g in groups.values():
            g_ids = [jid for jid, _ in g if jid in ok]
            if len(g_ids) < MIN_COPIES:
                continue
            places = _places(session, g_ids)
            by_text: dict[str, list] = defaultdict(list)
            name = ""
            for i in range(0, len(g_ids), _CHUNK):
                for jid, desc, loc, remote, cname, title in session.execute(text(
                        "SELECT id, (SELECT t.description FROM job_texts t WHERE t.job_id = jobs.id), location, remote, company_name, title FROM jobs "
                        f"WHERE id IN ({_ids(g_ids[i:i + _CHUNK])})")):
                    name = cname or name
                    if desc and len(desc.strip()) >= 100:  # no description: nothing to compare
                        by_text[text_key(desc, loc, places.get(jid, ()))].append((jid, loc, bool(remote), title))
            for copies in by_text.values():
                where = set()
                for jid, loc, _, _ in copies:
                    where.update(places.get(jid) or [(" ".join((loc or "").lower().split()), None, None)])
                if len(copies) >= MIN_COPIES and len(where) >= MIN_PLACES:
                    remote = sum(c[2] for c in copies) / len(copies)
                    clusters.append(Blast(key, name, copies[0][3], sorted(c[0] for c in copies), len(where), remote))
        if not clusters:
            continue
        share = sum(len(b.job_ids) for b in clusters) / max(employers[key].open_jobs, 1)
        for b in clusters:
            if share >= EMPLOYER_SHARE:
                b.reason = f"{share:.0%} of its open jobs are copies"
            elif b.remote >= REMOTE_SHARE:
                b.reason = "a remote job listed in many places"
            else:
                continue
            out.append(b)
    out.sort(key=lambda b: -len(b.job_ids))
    return out


def apply(session, blasts: list[Blast], scanned: list[str] | None = None) -> dict:
    """Flag the blasts' copies "blast" (never over "scam" or "mlm"), and unflag the open jobs of employers flagged
    before that aren't copies any more (copies closed, a group shrank). `scanned` = the employers looked at (None:
    all), so a partial pass never unflags employers it didn't look at. Remembers flagged employers in probe_cache."""
    from app.models import ProbeCache

    now = datetime.now(timezone.utc)
    flagged: dict[str, set[int]] = defaultdict(set)
    for b in blasts:
        flagged[b.company_key].update(b.job_ids)
    before = {k[len(STATE_PREFIX):] for (k,) in session.execute(text(
        "SELECT company_key FROM probe_cache WHERE company_key >= :a AND company_key < :b AND company_key != :last"),
        {"a": STATE_PREFIX, "b": STATE_PREFIX[:-1] + chr(ord(STATE_PREFIX[-1]) + 1), "last": LAST_RUN})}
    counts = {"employers": len(flagged), "jobs": sum(len(v) for v in flagged.values()), "flagged": 0, "unflagged": 0}
    for key, id_set in flagged.items():
        ids = sorted(id_set)
        for i in range(0, len(ids), _CHUNK):
            counts["flagged"] += session.execute(text(
                f"UPDATE jobs SET listing_flag = 'blast' WHERE id IN ({_ids(ids[i:i + _CHUNK])}) "
                "AND listing_flag IS NULL")).rowcount
        session.merge(ProbeCache(company_key=STATE_PREFIX + key, probed_at=now, found=f"{len(ids)} copies"))
    for key in before | set(flagged):
        if scanned is not None and key not in scanned:
            continue
        keep = flagged.get(key, set())
        stale = [j for (j,) in session.execute(text(
            "SELECT id FROM jobs INDEXED BY ix_jobs_company_titles WHERE company_key = :k AND closed_at IS NULL"),
            {"k": key}) if j not in keep]
        for i in range(0, len(stale), _CHUNK):
            counts["unflagged"] += session.execute(text(
                f"UPDATE jobs SET listing_flag = NULL WHERE id IN ({_ids(stale[i:i + _CHUNK])}) "
                "AND listing_flag = 'blast'")).rowcount
        if key not in flagged:
            session.execute(text("DELETE FROM probe_cache WHERE company_key = :k"), {"k": STATE_PREFIX + key})
    session.commit()
    return counts


def step(session, now: datetime | None = None, force: bool = False) -> dict | str:
    """The upkeep's run: a full pass every EVERY_HOURS."""
    from app.models import ProbeCache

    now = now or datetime.now(timezone.utc)
    last = session.get(ProbeCache, LAST_RUN)
    if not force and last and last.probed_at and now - last.probed_at < timedelta(hours=EVERY_HOURS) - timedelta(minutes=5):
        return "ran recently"
    counts = apply(session, find_blasts(session))
    session.merge(ProbeCache(company_key=LAST_RUN, probed_at=now, found=f"{counts['employers']} employers"))
    session.commit()
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description="Find (and flag) location blasting among open jobs.")
    ap.add_argument("--dry-run", action="store_true", help="list the blasts, change nothing")
    args = ap.parse_args()
    from app.db import SessionLocal

    with SessionLocal() as session:
        blasts = find_blasts(session)
        per: dict[str, list[Blast]] = defaultdict(list)
        for b in blasts:
            per[b.company_key].append(b)
        for key, bs in sorted(per.items(), key=lambda kv: -sum(len(b.job_ids) for b in kv[1])):
            print(f"{bs[0].company_name or key}: {sum(len(b.job_ids) for b in bs)} copies of {len(bs)} postings "
                  f"({bs[0].reason})")
            for b in bs[:5]:
                print(f"    {len(b.job_ids)} x {b.title!r} in {b.places} places, {b.remote:.0%} remote")
        print(f"{len(per)} employers, {sum(len(b.job_ids) for b in blasts)} jobs")
        if not args.dry_run:
            print(step(session, force=True))


if __name__ == "__main__":
    main()
