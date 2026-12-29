"""One board tracked twice, found and switched off once a night (2026-12-14, the user's OK).

Discovery, harvesting and the board lists each add boards on their own, so the same board kept getting a second
row: a Workday site in another letter case under a DOL legal name (`target|wd5|targetcareers` and
`TargetCareers`, often the wrong name: Boston Medical Center as "BMC HELIX"), Oracle sections of one tenant that
list the same jobs, a `locationId=` or "United States" subset of a full board, an Ashby slug in two cases. Every job
then showed twice, or the dedupe hid the older board's jobs as copies of the newer one's. A hand pass on
2026-12-14 switched off 83 such boards (61,757 copies).

`step` (hourly upkeep, the search once a night in `RUN_HOURS_UTC`): enabled boards of one platform and one tenant
or host (`host_of`) whose open jobs share external ids. Where at least `MIN_SHARED` ids are shared and they are
`AUTO_SHARE` of the smaller board's open jobs, the smaller board (on a tie the newer) is a copy: everything it lists
is on the other, so switching it off loses nothing. Only when the board kept had a good fetch last time
(`fail_streak` 0), at most `MAX_PER_NIGHT` a night. Its open jobs close (a `closed` event), and open jobs hidden as
repeats of its jobs are shown again (`unhide`). A poll already in flight can reopen a switched-off board's jobs,
so every hourly run re-closes the open jobs of boards switched off in the last `RECLOSE_HOURS` (probe_cache
`copyoff:<id>`). Pairs sharing less (`REPORT_SHARE`..`AUTO_SHARE`: a US filter of a board that also lists jobs
abroad, a tenant's internal site) are only reported in the summary (`copyboards:last`), which health shows.
One employer on two platforms under two names (Arcadis on Oracle HCM and Eightfold) is found by `find_cross_pairs`
(same name word, `names_agree`, near-identical open jobs by title and place) and handled the same way.
iCIMS boards are compared all together by job id and title (its ids are numbers per portal, and its copies sit on
other hosts: an old name that redirects; 38 such hosts were found by hand on 2026-12-14). Never aggregators (their ids are other boards' ids).
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.models import Company, Job, JobEvent, ProbeCache

log = logging.getLogger(__name__)

RUN_HOURS_UTC = range(5, 11)  # midnight to 6 AM Eastern
MIN_SHARED = 10
AUTO_SHARE = 0.98
REPORT_SHARE = 0.5
MAX_PER_NIGHT = 20
RECLOSE_HOURS = 30
SKIP_ATS = {"icims"}
# Platforms whose job ids are unique across the whole platform (numbers or uuids one backend hands out): two boards
# listing the same ids list the same postings, whatever their names. Certus' Recruitee board and its old address
# "americansafetycouncil" (a redirect) listed the same 7 jobs, too few for MIN_SHARED and named unlike each other
# (2026-12-14, found by the health check). Their boards are compared all together, and an identical job list of
# MIN_SHARED_GLOBAL+ jobs is a copy without the name check.
GLOBAL_ID_ATS = {"greenhouse", "lever", "ashby", "recruitee", "smartrecruiters", "rippling", "workable"}
MIN_SHARED_GLOBAL = 3
STATUS = "switched off: a copy (the same board is tracked as board {keep})"
DETAIL = "a copy: the same board is tracked as {name}"
LAST = "copyboards:last"
OFF = "copyoff:"


def host_of(ats: str, slug: str) -> str:
    """The tenant or host a board lives on: boards on one can list the same jobs under one id space."""
    s = (slug or "").lower()
    if ats in ("workday", "oracle_hcm", "eightfold", "taleo"):
        return s.split("|")[0]
    if ats in ("phenom", "radancy", "jibe", "avature", "successfactors", "website"):
        return s.split("/")[0].split("|")[0]
    return s  # one board per slug: only letter case can make two (Ashby "Talos-Trading" and "talos-trading")


def _single_employer_ats() -> set[str]:
    from app.sources import ADAPTERS

    return {k for k, a in ADAPTERS.items() if not getattr(a, "aggregator", False)}


def find_pairs(session: Session) -> list[dict]:
    """Pairs of enabled boards on one host sharing open job ids, most shared first. iCIMS boards are compared all
    together, by job id and title: a portal's copies sit on other hosts (an old name that redirects), and iCIMS
    ids are numbers per portal, so only the id and the title together name one posting."""
    ok_ats = _single_employer_ats()
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    boards = {}
    for c in session.execute(select(Company.id, Company.ats, Company.slug, Company.name, Company.fail_streak)
                             .where(Company.enabled.is_(True))):
        if c.ats in ok_ats:
            whole = c.ats in SKIP_ATS or c.ats in GLOBAL_ID_ATS
            groups[(c.ats, "*" if whole else host_of(c.ats, c.slug))].append(c.id)
            boards[c.id] = c
    pairs: list[dict] = []
    for (ats, host), ids in groups.items():
        if len(ids) < 2:
            continue
        keys: dict[int, set[str]] = {}
        for cid in ids:
            if ats in SKIP_ATS:  # reads the job rows: id and title (non-IT rows carry no description)
                keys[cid] = {f"{e}|{(t or '').strip().lower()}" for e, t in session.execute(text(
                    "SELECT external_id, title FROM jobs WHERE company_id = :c AND closed_at IS NULL"), {"c": cid})}
            else:  # index-only: (company_id, external_id, ..., closed_at) in ix_jobs_company_sync
                keys[cid] = {r[0] for r in session.execute(text(
                    "SELECT external_id FROM jobs INDEXED BY ix_jobs_company_sync "
                    "WHERE company_id = :c AND closed_at IS NULL"), {"c": cid})}
        owners: dict[str, list[int]] = defaultdict(list)  # key -> boards listing it, so no pair is compared blind
        for cid, ks in keys.items():
            for k in ks:
                owners[k].append(cid)
        shared_by: dict[tuple[int, int], int] = defaultdict(int)
        for who in owners.values():
            if 1 < len(who) <= 20:
                for i, a in enumerate(who):
                    for b in who[i + 1:]:
                        shared_by[(min(a, b), max(a, b))] += 1
        for (a, b), shared in shared_by.items():
            na, nb = len(keys[a]), len(keys[b])
            identical = ats in GLOBAL_ID_ATS and keys[a] == keys[b]
            if shared < MIN_SHARED and not (identical and shared >= MIN_SHARED_GLOBAL):
                continue
            # the copy: the board with fewer open jobs (all of them on the other), on a tie the newer one
            copy = (a if na < nb else b) if na != nb else max(a, b)
            keep = b if copy == a else a
            pairs.append({"copy": copy, "keep": keep, "shared": shared, "share": round(shared / min(na, nb), 3),
                          "ats": ats, "copy_name": boards[copy].name, "keep_name": boards[keep].name,
                          "keep_failing": bool(boards[keep].fail_streak), "identical": identical,
                          "host_named": host != "*" and host_named(boards[copy].name, host)})
    pairs.sort(key=lambda p: (-p["share"], -p["shared"]))
    return pairs


CROSS_GROUP_MAX = 40  # a name word shared by more boards than this is too common to pair on ("health", "group")
# Words too common to name an employer on their own; pairs still need names_agree and near-identical job lists.
_COMMON_WORDS = {"the", "and", "inc", "llc", "corp", "company", "group", "services", "university", "health",
                 "medical", "center", "national", "american", "united", "international", "global", "first",
                 "systems", "solutions", "technologies", "technology", "state", "city", "county", "bank",
                 # industry words: Alexion Pharmaceuticals and AstraZeneca Pharmaceuticals LP "agreed" on one
                 "pharmaceuticals", "pharmaceutical", "pharma", "holdings", "partners", "industries", "enterprises",
                 "healthcare", "financial", "software", "energy", "insurance", "capital", "labs", "laboratories",
                 "operating", "operations", "management", "associates", "consulting", "communications", "networks",
                 "products", "therapeutics", "sciences", "foods", "motor", "motors", "worldwide", "america",
                 "usa", "north", "south", "east", "west", "new", "care", "physical", "therapy", "hospital",
                 "school", "schools", "public", "credit", "union", "trading", "retail", "stores", "store"}


def _distinctive(name: str) -> list[str]:
    return [w for w in _words(name) if len(w) >= 3 and w not in _PORTAL_WORDS and w not in _COMMON_WORDS
            and "careers" not in w]


def distinctive_names_agree(a: str, b: str) -> bool:
    """names_agree on a distinctive word only (cross-platform pairs): "Arcadis" / "Arcadis U.S., Inc." agree,
    "Alexion Pharmaceuticals" / "AstraZeneca Pharmaceuticals LP" don't."""
    ca, cb = "".join(_words(a)), "".join(_words(b))
    return bool(ca and cb) and (any(w in cb for w in _distinctive(a)) or any(w in ca for w in _distinctive(b)))


def _open_counts(session: Session) -> dict[int, int]:
    """Open jobs per board, index-only (ix_jobs_company_sync carries company_id and closed_at)."""
    return dict(session.execute(text(
        "SELECT company_id, count(*) FROM jobs INDEXED BY ix_jobs_company_sync "
        "WHERE closed_at IS NULL GROUP BY company_id")).all())


def _title_place_keys(session: Session, cid: int, key: str) -> Counter:
    """(title, places) of a board's open jobs, index-only: titles from ix_jobs_company_titles (company_key,
    first_seen_at, closed_at, company_id, title), places from ix_job_locations_job_place."""
    rows = session.execute(text(
        "SELECT id, title FROM jobs INDEXED BY ix_jobs_company_titles "
        "WHERE company_key = :k AND closed_at IS NULL AND company_id = :c"), {"k": key, "c": cid}).all()
    places: dict[int, list[str]] = defaultdict(list)
    ids = [r[0] for r in rows]
    for i in range(0, len(ids), 500):
        chunk = ",".join(map(str, ids[i:i + 500]))
        for job_id, city, state in session.execute(text(
                f"SELECT job_id, city, state FROM job_locations WHERE job_id IN ({chunk})")):
            places[job_id].append(f"{(city or '').lower()},{(state or '').lower()}")
    return Counter(f"{(t or '').strip().lower()}|{';'.join(sorted(places.get(i, [])))}" for i, t in rows)


def find_cross_pairs(session: Session) -> list[dict]:
    """One employer tracked on two platforms under two names (2026-12-14: Arcadis's Eightfold site, "Arcadis U.S.,
    Inc.", listed the same 1,225 jobs as its Oracle HCM board, "Arcadis"). Their jobs have different employer keys,
    so the dedupe never pairs them and every job showed twice; the health check found it, a person fixed it.
    Candidates: enabled single-employer boards on different platforms with `MIN_SHARED`+ open jobs each, different
    employer keys (one key: the dedupe already marks the copies), a distinctive name word in common and
    `names_agree`. Compared by open jobs' title and places (index-only); the share is of the smaller board."""
    from app.pipeline.normalize import company_key

    ok_ats = _single_employer_ats()
    counts = _open_counts(session)
    boards = {c.id: c for c in session.execute(
        select(Company.id, Company.ats, Company.name, Company.fail_streak).where(Company.enabled.is_(True)))
        if c.ats in ok_ats and c.ats != "yc" and counts.get(c.id, 0) >= MIN_SHARED}  # YC pages carry visa policy
    keys = {cid: company_key(c.name or "") for cid, c in boards.items()}
    by_word: dict[str, list[int]] = defaultdict(list)
    for cid, c in boards.items():
        for w in set(_distinctive(c.name)):
            by_word[w].append(cid)
    candidates: set[tuple[int, int]] = set()
    for ids in by_word.values():
        if len(ids) > CROSS_GROUP_MAX:
            continue
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                ca, cb = boards[a], boards[b]
                if ca.ats != cb.ats and keys[a] and keys[b] and keys[a] != keys[b] and distinctive_names_agree(ca.name, cb.name):
                    candidates.add((min(a, b), max(a, b)))
    cache: dict[int, Counter] = {}
    pairs = []
    for a, b in sorted(candidates):
        for cid in (a, b):
            if cid not in cache:  # the key its jobs carry (an adapter may name the employer its own way)
                stored = session.scalar(text("SELECT company_key FROM jobs INDEXED BY ix_jobs_company_sync "
                                             "WHERE company_id = :c AND closed_at IS NULL LIMIT 1"), {"c": cid})
                cache[cid] = _title_place_keys(session, cid, stored) if stored else Counter()
        ka, kb = cache[a], cache[b]
        na, nb = sum(ka.values()), sum(kb.values())
        if min(na, nb) < MIN_SHARED:
            continue
        shared = sum((ka & kb).values())
        if shared < MIN_SHARED:
            continue
        copy = (a if na < nb else b) if na != nb else max(a, b)
        keep = b if copy == a else a
        pairs.append({"copy": copy, "keep": keep, "shared": shared, "share": round(shared / min(na, nb), 3),
                      "ats": f"{boards[copy].ats}/{boards[keep].ats}", "copy_name": boards[copy].name,
                      "keep_name": boards[keep].name, "keep_failing": bool(boards[keep].fail_streak)})
    pairs.sort(key=lambda p: (-p["share"], -p["shared"]))
    return pairs


_PORTAL_WORDS = {"hub", "apply", "jobs", "job", "internal", "referral", "sourcing", "agency", "offer", "general",
                 "app", "external", "global", "worldwide", "us", "all", "confidential", "indeedeasyapply", "employment"}


def _words(name: str) -> list[str]:
    import re

    return [w for w in re.findall(r"[a-z0-9]+", (name or "").lower())]


def portal_code(name: str) -> bool:
    """A name made from a portal's host ("Hub Princeton", "Externalcareers Ohsu", "Rydercareers Ryder")."""
    return any(w in _PORTAL_WORDS or "careers" in w or w.endswith("hub") for w in _words(name))


def host_named(name: str, host: str) -> bool:
    """A board named after its host, not an employer ("Eofe.Fa.Us2.Oraclecloud" on eofe.fa.us2.oraclecloud.com, a
    second section of BNY's Oracle tenant): on one host it is the copy whatever the other board is called."""
    letters = "".join(_words(name))
    return len(letters) >= 6 and letters in re.sub(r"[^a-z0-9]", "", host.lower())


def names_agree(a: str, b: str) -> bool:
    """Two boards' names name one employer: a word of 3+ letters of one (not a portal word) inside the other
    written without spaces ("Ruralking Indeedeasyapply" / "Rural King", "Hub Hochunk" / "Ho Chunk"). Hubs
    listing other employers' jobs ("Emerus" listing Baylor Scott & White's) don't agree and are left for a look."""
    ca, cb = "".join(_words(a)), "".join(_words(b))
    wa = [w for w in _words(a) if len(w) >= 3 and w not in _PORTAL_WORDS and "careers" not in w]
    wb = [w for w in _words(b) if len(w) >= 3 and w not in _PORTAL_WORDS and "careers" not in w]
    return bool(ca and cb) and (any(w in cb for w in wa) or any(w in ca for w in wb))


def switch_off(session: Session, copy_id: int, keep_id: int, now: datetime) -> int:
    """Switch a copy board off, close its open jobs and show again the kept board's jobs hidden as its copies."""
    copy, keep = session.get(Company, copy_id), session.get(Company, keep_id)
    copy.enabled = False
    copy.last_status = STATUS.format(keep=keep_id)
    closed = close_open(session, copy_id, DETAIL.format(name=keep.name), now)
    session.merge(ProbeCache(company_key=f"{OFF}{copy_id}", probed_at=now, found=f"keep {keep_id}"))
    session.commit()
    unhide(session, [copy_id])
    return closed


def close_open(session: Session, company_id: int, detail: str, now: datetime) -> int:
    ids = list(session.scalars(select(Job.id).where(Job.company_id == company_id, Job.closed_at.is_(None))))
    if ids:
        session.execute(update(Job).where(Job.id.in_(ids)).values(closed_at=now)
                        .execution_options(synchronize_session=False))
        session.add_all(JobEvent(job_id=j, kind="closed", at=now, detail=detail) for j in ids)
    return len(ids)


def unhide(session: Session, board_ids: list[int]) -> int:
    """Open jobs hidden as repeats of a job on these (switched-off) boards are no copies any more: show them.
    The dedupe often marked the older board's jobs as copies of the newer board's, so without this they'd vanish."""
    if not board_ids:
        return 0
    ids = [r[0] for r in session.execute(text(
        "SELECT j.id FROM jobs j JOIN jobs o ON o.id = j.repost_of_id WHERE j.closed_at IS NULL AND j.is_repost = 1 "
        f"AND o.company_id IN ({','.join(str(int(b)) for b in board_ids)}) AND o.closed_at IS NOT NULL"))]
    for i in range(0, len(ids), 200):
        chunk = ",".join(map(str, ids[i:i + 200]))
        session.execute(text(f"UPDATE jobs SET is_repost = 0, repost_of_id = NULL WHERE id IN ({chunk})"))
        session.execute(text(f"DELETE FROM job_events WHERE job_id IN ({chunk}) "
                             "AND kind IN ('duplicate', 'repost', 'resurfaced')"))
        session.commit()
    return len(ids)


def reclose(session: Session, now: datetime) -> dict:
    """Re-close jobs a poll in flight reopened on boards switched off lately, and show their copies again."""
    rows = session.execute(select(ProbeCache).where(ProbeCache.company_key >= OFF, ProbeCache.company_key < OFF[:-1] + ";",
                                                     ProbeCache.probed_at >= now - timedelta(hours=RECLOSE_HOURS))).scalars().all()
    closed = 0
    boards = []
    for r in rows:
        cid = int(r.company_key[len(OFF):])
        c = session.get(Company, cid)
        if c is None or c.enabled:  # switched back on by hand: leave it
            continue
        boards.append(cid)
        closed += close_open(session, cid, "a copy: its board is switched off", now)
    session.commit()
    unhidden = unhide(session, boards)
    return {"reclosed": closed, "unhidden": unhidden} if closed or unhidden else {}


def step(session: Session, now: datetime | None = None, dry_run: bool = False, force: bool = False) -> dict | str:
    now = now or datetime.now(timezone.utc)
    out = reclose(session, now) if not dry_run else {}
    marker = f"copyboards:{now.date().isoformat()}"
    if not dry_run:
        if now.hour not in RUN_HOURS_UTC and not force:
            return out or "not the hour"
        if session.get(ProbeCache, marker):
            return out or "done today"
    pairs = sorted(find_pairs(session) + find_cross_pairs(session), key=lambda p: (-p["share"], -p["shared"]))
    off, closed, report = [], 0, []
    gone: set[int] = set()
    for p in pairs:
        if p["copy"] in gone or p["keep"] in gone:
            continue
        if (p["share"] >= AUTO_SHARE and not p["keep_failing"] and len(off) < MAX_PER_NIGHT
                and (names_agree(p["copy_name"], p["keep_name"]) or p.get("identical") or p.get("host_named"))):
            gone.add(p["copy"])
            off.append(p)
            if not dry_run:
                if portal_code(p["keep_name"]) and not portal_code(p["copy_name"]):
                    # "Hub Princeton" keeps "Princeton University"'s jobs: give it the employer's name
                    from app.pipeline.source_names import rename
                    rename(session, session.get(Company, p["keep"]), p["copy_name"])
                    p["keep_name"] = p["copy_name"]
                    for q in pairs:
                        if q["keep"] == p["keep"]:
                            q["keep_name"] = p["copy_name"]
                closed += switch_off(session, p["copy"], p["keep"], now)
                log.info("copy board %s (%s) switched off: %s of its jobs are on board %s (%s)",
                         p["copy"], p["copy_name"], p["shared"], p["keep"], p["keep_name"])
        elif p["share"] >= REPORT_SHARE:
            report.append(p)
    summary = (f"{len(off)} switched off ({closed:,} jobs closed)"
               + (": " + ", ".join(f"{p['copy_name']} [{p['copy']}]" for p in off[:4]) if off else "")
               + (f"; {len(report)} partly shared, for a look" if report else ""))
    if not dry_run:
        session.merge(ProbeCache(company_key=marker, probed_at=now, found="done"))
        session.merge(ProbeCache(company_key=LAST, probed_at=now, found=summary[:200]))
        session.commit()
    out.update({"switched_off": [(p["copy"], p["keep"], p["shared"]) for p in off], "closed": closed,
                "for_a_look": [(p["copy"], p["keep"], p["share"]) for p in report], "summary": summary})
    return out


def main() -> None:
    import argparse
    import json

    from app.db import SessionLocal

    ap = argparse.ArgumentParser(description="Find boards tracked twice (and switch the copies off)")
    ap.add_argument("--dry-run", action="store_true", help="list the pairs, change nothing")
    args = ap.parse_args()
    with SessionLocal() as s:
        if args.dry_run:
            for p in find_pairs(s) + find_cross_pairs(s):
                if p["share"] >= REPORT_SHARE:
                    print(json.dumps(p))
        else:
            print(json.dumps(step(s, force=True), default=str))


if __name__ == "__main__":
    main()
