"""Bring back a hidden copy once the job it copies has closed (2026-12-27).

A job found on a second source while the same posting is open elsewhere is saved hidden, as a "duplicate" of that
original (`is_repost`, `repost_of_id`, a JobEvent "duplicate"). Nothing ever un-hid it when the original closed, so
when the original's board stopped answering (Workday refuses us; its jobs close after 45 days unseen,
pipeline/unseen_close) the posting vanished from the feed while its copy on the employer's Phenom or Radancy site was
still open: ~81,000 such copies were due at the end of December 2026.

Hourly (and right after the nightly long-unseen close): open duplicates whose original is closed. Per original, one
copy is kept visible (an employer's own board before an aggregator, a described one first, then the newest); it loses
its repeat flag and its repeat events. Other copies of the same original are pointed at the kept one and stay hidden.
A copy its own source hasn't listed for SEEN_DAYS stays hidden (the original closed and the copy is as stale: Workday
copies of The Muse's jobs). Reposts and resurfaced jobs are left alone: their original being closed is what makes them reposts.
CLI: python -m app.pipeline.copies [--dry-run]
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import is_sqlite

log = logging.getLogger(__name__)

CHUNK = 900
SEEN_DAYS = 14
WRITE_BATCH = 200


def _aggregator_sources(session: Session) -> set[int]:
    from app.sources import ADAPTERS

    agg = {ats for ats, a in ADAPTERS.items() if getattr(a, "aggregator", False)}
    if not agg:
        return set()
    marks = ",".join(f"'{a}'" for a in agg)
    return {r[0] for r in session.execute(text(f"SELECT id FROM companies WHERE ats IN ({marks})"))}


def find(session: Session) -> tuple[list[int], list[tuple[int, int]]]:
    """(copies to show, (copy, new original) pairs to repoint)."""
    hint = "INDEXED BY ix_job_events_kind_job " if is_sqlite else ""
    ids = [r[0] for r in session.execute(text(
        f"SELECT DISTINCT job_id FROM job_events {hint}WHERE kind = 'duplicate'"))]
    agg = _aggregator_sources(session)
    seen = (datetime.now(timezone.utc) - timedelta(days=SEEN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    groups: dict[int, list[tuple]] = {}
    for i in range(0, len(ids), CHUNK):
        chunk = ",".join(map(str, ids[i:i + CHUNK]))
        for jid, orig, company, described in session.execute(text(
                "SELECT j.id, j.repost_of_id, j.company_id, j.described FROM jobs j JOIN jobs o ON o.id = j.repost_of_id "
                f"WHERE j.id IN ({chunk}) AND j.closed_at IS NULL AND j.is_repost = 1 AND o.closed_at IS NOT NULL "
                "AND j.last_seen_at >= :seen"), {"seen": seen}):
            groups.setdefault(orig, []).append((company in agg, not described, -jid, jid))
    show, repoint = [], []
    for rows in groups.values():
        rows.sort()
        keep = rows[0][3]
        show.append(keep)
        repoint += [(r[3], keep) for r in rows[1:]]
    return show, repoint


def _write(session: Session, sql: str, params: dict | list[dict] | None = None) -> None:
    for attempt in range(6):
        try:
            session.execute(text(sql), params or {})
            session.commit()
            return
        except Exception as e:  # "database is locked" while a lane saves
            session.rollback()
            if "locked" not in str(e) or attempt == 5:
                raise
            time.sleep(5 * (attempt + 1))


def step(session: Session, dry_run: bool = False) -> dict:
    show, repoint = find(session)
    out = {"shown": len(show), "repointed": len(repoint)}
    if dry_run:
        out["sample"] = show[:10]
        return out
    for i in range(0, len(show), WRITE_BATCH):
        chunk = ",".join(map(str, show[i:i + WRITE_BATCH]))
        _write(session, f"UPDATE jobs SET is_repost = 0, repost_of_id = NULL WHERE id IN ({chunk})")
        _write(session, f"DELETE FROM job_events WHERE job_id IN ({chunk}) "
                        "AND kind IN ('duplicate', 'repost', 'resurfaced')")
    # 200 to a commit: the 45-day close of Workday's jobs (2026-12-31 on) brings back tens of thousands at once
    for i in range(0, len(repoint), WRITE_BATCH):
        _write(session, "UPDATE jobs SET repost_of_id = :k WHERE id = :c",
               [{"k": keep, "c": copy_id} for copy_id, keep in repoint[i:i + WRITE_BATCH]])
    if show:
        log.info("Brought back %d copies whose original closed (%d others repointed)", len(show), len(repoint))
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from app.db import SessionLocal

    with SessionLocal() as s:
        print(step(s, dry_run="--dry-run" in sys.argv))
