"""Open IT jobs their board hasn't listed for UNSEEN_DAYS days (table unseen_jobs), refreshed hourly by the upkeep.

2026-12-15: 162,345 of 525,644 open IT jobs (31%) were Workday jobs not seen for 14+ days, since Workday's Cloudflare
refuses us: many have closed, and they filled Best match's older group. Best match lists them after every job we've
seen recently (main.list_jobs); they still carry the "May be closed" badge and nothing is hidden.

Both reads are index-only: open job ids with their last_seen_at from ix_jobs_company_sync (whose entries carry the
rowid), IT ones from ix_jobs_id_feed. Only the difference with the saved table is written.
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

UNSEEN_DAYS = 14
_BATCH = 500


def unseen_ids(session: Session, now: datetime) -> set[int]:
    cut = (now - timedelta(days=UNSEEN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    it = {r[0] for r in session.execute(text(
        "SELECT id FROM jobs INDEXED BY ix_jobs_id_feed WHERE closed_at IS NULL AND is_repost = 0 "
        "AND it_role IS NOT 'other'"))}
    return {r[0] for r in session.execute(text(
        "SELECT rowid FROM jobs INDEXED BY ix_jobs_company_sync WHERE closed_at IS NULL "
        "AND last_seen_at IS NOT NULL AND last_seen_at < :cut"), {"cut": cut}) if r[0] in it}


def refresh(session: Session, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    want = unseen_ids(session, now)
    have = {r[0] for r in session.execute(text("SELECT job_id FROM unseen_jobs"))}
    add, drop = sorted(want - have), sorted(have - want)
    for i in range(0, len(add), _BATCH):
        session.execute(text("INSERT OR IGNORE INTO unseen_jobs (job_id) VALUES " +
                             ",".join(f"({int(j)})" for j in add[i:i + _BATCH])))
    for i in range(0, len(drop), _BATCH):
        session.execute(text("DELETE FROM unseen_jobs WHERE job_id IN (%s)" % ",".join(map(str, drop[i:i + _BATCH]))))
    session.commit()
    out = {"unseen": len(want), "added": len(add), "removed": len(drop)}
    log.info("unseen jobs: %s", out)
    return out
