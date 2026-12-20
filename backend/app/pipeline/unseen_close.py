"""Close jobs no source has listed for a long time (2026-12-19, the user's go-ahead).

Workday has refused us since 2026-11-16, so its boards never finish a check and their ~1M open jobs (152,759 of them
IT) stayed open for good: failed fetches close nothing. Typical postings close within about a month, so after
UNSEEN_DAYS (45) without any source listing a job it is closed, with a "closed" event saying why. A board that still
lists the job reopens it at its next good check (a "reopened" event), so nothing is lost if Workday comes back; a
working complete board closes missing jobs after two scans anyway, so this only touches jobs nobody can see.

Once a night in RUN_HOURS_UTC (marker probe_cache "unseenclose:<date>", summary "unseenclose:last"), at most
MAX_PER_RUN jobs, BATCH a transaction with a short pause between. Ids index-only through ix_jobs_company_sync.
CLI: python -m app.pipeline.unseen_close [--dry-run] [--force]
"""
from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.db import is_sqlite
from app.models import Company, Job, JobEvent, ProbeCache

log = logging.getLogger(__name__)

UNSEEN_DAYS = 45
RUN_HOURS_UTC = range(7, 11)  # 2-6 AM Eastern
MAX_PER_RUN = 200_000
BATCH = 500
PAUSE_SECONDS = 0.5
DETAIL = f"no source listed it for {UNSEEN_DAYS} days"


def due_ids(session: Session, now: datetime) -> list[int]:
    """Open jobs of enabled sources not listed for UNSEEN_DAYS (switched-off sources close theirs after stale_days)."""
    cutoff = (now - timedelta(days=UNSEEN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    sources = list(session.scalars(select(Company.id).where(Company.enabled.is_(True))))
    ids: list[int] = []
    for i in range(0, len(sources), 500):
        chunk = sources[i:i + 500]
        if is_sqlite:
            ids += session.scalars(text(
                f"SELECT id FROM jobs INDEXED BY ix_jobs_company_sync WHERE company_id IN ({','.join(map(str, chunk))}) "
                "AND closed_at IS NULL AND last_seen_at < :cutoff"), {"cutoff": cutoff})
        else:
            ids += session.scalars(select(Job.id).where(
                Job.company_id.in_(chunk), Job.closed_at.is_(None),
                Job.last_seen_at < now - timedelta(days=UNSEEN_DAYS)))
    return sorted(ids, reverse=True)


def close(session: Session, ids: list[int], now: datetime) -> int:
    done = 0
    for i in range(0, len(ids), BATCH):
        chunk = ids[i:i + BATCH]
        session.execute(update(Job).where(Job.id.in_(chunk), Job.closed_at.is_(None)).values(closed_at=now)
                        .execution_options(synchronize_session=False))
        session.add_all(JobEvent(job_id=j, kind="closed", at=now, detail=DETAIL) for j in chunk)
        session.commit()
        done += len(chunk)
        if PAUSE_SECONDS and i + BATCH < len(ids):
            time.sleep(PAUSE_SECONDS)
    return done


def step(session: Session, now: datetime | None = None, dry_run: bool = False, force: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    marker = f"unseenclose:{now.date().isoformat()}"
    if not force and not dry_run:
        if now.hour not in RUN_HOURS_UTC or session.get(ProbeCache, marker):
            return {"skipped": True}
    ids = due_ids(session, now)
    out = {"due": len(ids), "closed": 0}
    if not dry_run:
        out["closed"] = close(session, ids[:MAX_PER_RUN], now)
        for key in (marker, "unseenclose:last"):
            session.merge(ProbeCache(company_key=key, probed_at=now, found=json.dumps(out)[:200]))
        session.commit()
        log.info("Closed %d jobs no source listed for %d days (%d due)", out["closed"], UNSEEN_DAYS, out["due"])
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from app.db import SessionLocal

    with SessionLocal() as s:
        print(step(s, dry_run="--dry-run" in sys.argv, force="--force" in sys.argv))
