"""Store and plant chains: their vaguely-titled jobs hidden, their IT jobs kept (2026-12-14, the user: "automate the
staffing and store checks too").

A hand review kept switching off big employers whose boards are almost all store, plant or care jobs (Chipotle:
13 IT of 7,045 US jobs). Their clearly non-IT jobs are hidden anyway (it_role "other"); what showed in the feed was
the "edge" titles the IT rule keeps on purpose because they *could* be IT: a hotel's "Engineer" (maintenance), a
chain's "Project Manager" (construction), a store's "Technician". Switching such a board off would also drop its
real IT jobs (FedEx's 19, 7-Eleven's 34), which the IT-only rule never does. So instead:

once a night `step` finds boards with at least `MIN_OPEN` open jobs of which under `MAX_IT_SHARE` are clearly IT (or `MIN_OPEN_SMALL` with at most `MAX_IT_SHARE_SMALL`) (the stored it_role, read index-only), records them (probe_cache
`store:<company id>`), and relabels their open "edge" jobs "other". "tech" and "kept" jobs are never touched, and a
title the nightly AI review called IT (`ai_titles.rescued`) keeps "edge". New jobs on such a board get the same
treatment as they're saved (`poller.apply_flags` -> `is_store_board`). A board that stops being one (more IT jobs)
is dropped from the list and its hidden edge titles come back.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import ProbeCache

log = logging.getLogger(__name__)

RUN_HOURS_UTC = range(5, 11)
MIN_OPEN = 200
MAX_IT_SHARE = 0.01
# Smaller employers too (2027-01-02: Turner Construction's 84 jobs were 78 "Project Engineer"-type titles and one IT
# job). A stricter share keeps small hardware and corporate IT units out (Doosan Digital Innovation 5 of 189, UT
# Austin 3 of 144); a read of the boards it catches found architecture, engineering, construction, clinics, schools.
MIN_OPEN_SMALL = 50
MAX_IT_SHARE_SMALL = 0.02
KEY = "store:"

_stores: set[int] | None = None
_loaded_at = 0.0


def is_store_board(session: Session, company_id: int | None) -> bool:
    """Whether this board is on the nightly store list (cached in the process, reloaded hourly)."""
    global _stores, _loaded_at
    if company_id is None:
        return False
    if _stores is None or time.monotonic() - _loaded_at > 3600:
        rows = session.execute(text("SELECT company_key FROM probe_cache WHERE company_key >= :lo AND company_key < :hi"),
                               {"lo": KEY, "hi": KEY[:-1] + ";"}).all()
        _stores, _loaded_at = {int(r[0][len(KEY):]) for r in rows}, time.monotonic()
    return company_id in _stores


def _reset_cache() -> None:
    global _stores
    _stores = None


def find(session: Session) -> dict[int, tuple[int, int]]:
    """{company id: (open jobs, clearly-IT jobs)} for single-employer boards that are store/plant chains. Both
    counts index-only: the ids of open "tech"/"kept" jobs from ix_jobs_id_feed, then every open job's board from
    ix_jobs_company_sync (an index entry carries the row id). Classifying ~1M titles instead took over 20 minutes."""
    from app.sources import ADAPTERS

    multi = {k for k, a in ADAPTERS.items() if getattr(a, "aggregator", False)}
    boards = {cid for cid, ats in session.execute(text("SELECT id, ats FROM companies WHERE enabled = 1"))
              if ats not in multi}
    it_ids = {r[0] for r in session.execute(text(
        "SELECT id FROM jobs INDEXED BY ix_jobs_id_feed WHERE closed_at IS NULL AND it_role IN ('tech', 'kept')"))}
    total: Counter = Counter()
    tech: Counter = Counter()
    for cid, rid in session.execute(text(
            "SELECT company_id, rowid FROM jobs INDEXED BY ix_jobs_company_sync WHERE closed_at IS NULL")):
        if cid in boards:
            total[cid] += 1
            if rid in it_ids:
                tech[cid] += 1
    return {cid: (n, tech[cid]) for cid, n in total.items() if qualifies(n, tech[cid])}


def qualifies(open_jobs: int, it_jobs: int) -> bool:
    if open_jobs >= MIN_OPEN:
        return it_jobs < MAX_IT_SHARE * open_jobs
    return open_jobs >= MIN_OPEN_SMALL and it_jobs <= MAX_IT_SHARE_SMALL * open_jobs


def _relabel(session: Session, company_id: int, hide: bool) -> int:
    """Hide (edge -> other) or bring back (other -> edge, where the title alone says edge) one board's jobs."""
    from app.pipeline import ai_titles
    from app.pipeline.tech_roles import classify

    want_from = "edge" if hide else "other"
    ids = []
    for jid, title in session.execute(text(
            "SELECT id, title FROM jobs WHERE company_id = :c AND closed_at IS NULL AND it_role = :r"),
            {"c": company_id, "r": want_from}):
        if hide and not ai_titles.rescued(session, title or ""):
            ids.append(jid)
        elif not hide and classify(title or "") == "edge":
            ids.append(jid)
    for i in range(0, len(ids), 500):
        chunk = ",".join(map(str, ids[i:i + 500]))
        session.execute(text(f"UPDATE jobs SET it_role = :to WHERE id IN ({chunk})"),
                        {"to": "other" if hide else "edge"})
    session.commit()
    return len(ids)


def step(session: Session, now: datetime | None = None, dry_run: bool = False, force: bool = False) -> dict | str:
    now = now or datetime.now(timezone.utc)
    marker = f"stores-run:{now.date().isoformat()}"
    if not (dry_run or force):
        if now.hour not in RUN_HOURS_UTC:
            return "not the hour"
        if session.get(ProbeCache, marker):
            return "done today"
    found = find(session)
    old = {int(r[0][len(KEY):]) for r in session.execute(text(
        "SELECT company_key FROM probe_cache WHERE company_key >= :lo AND company_key < :hi"),
        {"lo": KEY, "hi": KEY[:-1] + ";"})}
    if dry_run:
        return {"stores": found}
    hidden = back = 0
    for cid, (n, it) in found.items():
        session.merge(ProbeCache(company_key=f"{KEY}{cid}", probed_at=now, found=f"{it} IT of {n}"))
        hidden += _relabel(session, cid, hide=True)
    for cid in old - set(found):
        session.execute(text("DELETE FROM probe_cache WHERE company_key = :k"), {"k": f"{KEY}{cid}"})
        back += _relabel(session, cid, hide=False)
    session.merge(ProbeCache(company_key=marker, probed_at=now, found=f"{len(found)} boards, {hidden} hidden"))
    session.commit()
    _reset_cache()
    log.info("store boards: %d boards, %d vague titles hidden, %d brought back", len(found), hidden, back)
    return {"boards": len(found), "hidden": hidden, "brought_back": back, "no_longer_stores": len(old - set(found))}


def main() -> None:
    import argparse

    from app.db import SessionLocal

    ap = argparse.ArgumentParser(description="Store/plant boards: hide their vague non-IT titles")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with SessionLocal() as s:
        out = step(s, dry_run=args.dry_run, force=True)
        if args.dry_run:
            names = dict(s.execute(text("SELECT id, name FROM companies")).all())
            rows = sorted(out["stores"].items(), key=lambda kv: -kv[1][0])
            print(len(rows), "store boards")
            for cid, (n, it) in rows[:60]:
                print(f"  {cid} {names.get(cid)}: {it} IT titles of {n}")
        else:
            print(out)


if __name__ == "__main__":
    main()
