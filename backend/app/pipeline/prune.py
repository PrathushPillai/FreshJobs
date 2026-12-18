"""Nightly: delete non-IT jobs that closed long ago, so the database doesn't grow back (the user's OK, 2026-12-16).

A job with it_role "other" is hidden from everyone, and once it has been closed for KEEP_CLOSED_DAYS it is no
use to anyone: repost detection looks back settings.repost_window_days (60), the same span, so a repost of it
is still recognised while it is kept. Jobs a person touched stay: in anyone's tracker, tailored resume, Apply
today pick, outreach draft or removed list. Their rows elsewhere go too (events, places, vectors, match scores,
visa reads, the unseen list; the FTS trigger keeps jobs_fts in step). An open job that pointed at one as its
repost original keeps the id; the job panel shows no original for a missing one.

Runs in the hourly upkeep, once a night in RUN_HOURS_UTC, in batches of BATCH that each commit and then pause,
so polls and the site get the write lock between them, and stops after MAX_SECONDS (the rest waits a night).
On 2026-12-12 a one-off run deleted 578,059 such jobs; the file then shrank only after a VACUUM (freed pages are
reused by new jobs, which is what keeps it from growing).

CLI: python -m app.pipeline.prune [--dry-run] [--max-seconds N]
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Job, ProbeCache

log = logging.getLogger(__name__)

KEEP_CLOSED_DAYS = max(60, settings.repost_window_days)
RUN_HOURS_UTC = range(8, 11)  # 3-6 AM Eastern, after the other nightly steps
BATCH = 500  # ~2.5 s of write lock each on the server (2,000 took 10 s, 2026-12-16)
PAUSE_SECONDS = 1.0
MAX_SECONDS = 1200  # a typical night (20-45k jobs) takes 2-5 min
CHILDREN = ("job_texts", "job_events", "job_locations", "job_vectors", "user_job_matches", "job_matches", "visa_reads", "unseen_jobs")
KEPT_BY = ("applications", "resume_tailorings", "apply_picks", "outreach_drafts", "hidden_jobs")


def _tables(session: Session) -> set[str]:
    return {r[0] for r in session.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))}


def candidates(session: Session, now: datetime) -> list[int]:
    """Ids of non-IT jobs closed before the cutoff that nobody touched. Index-only: a range of ix_jobs_by_sponsor,
    whose first column is closed_at and which carries it_role."""
    cutoff = now - timedelta(days=KEEP_CLOSED_DAYS)
    have = _tables(session)
    keep = set()
    for t in KEPT_BY:
        if t in have:
            keep |= {r[0] for r in session.execute(text(f"SELECT job_id FROM {t} WHERE job_id IS NOT NULL"))}
    hint = "INDEXED BY ix_jobs_by_sponsor" if "ix_jobs_by_sponsor" in {
        r[0] for r in session.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))} else ""
    stmt = text(f"SELECT id FROM jobs {hint} WHERE closed_at IS NOT NULL AND closed_at < :cut AND it_role = 'other'")
    # bound through the column's own type, so the cutoff is stored-format text like closed_at
    rows = session.execute(stmt.bindparams(bindparam("cut", type_=Job.__table__.c.closed_at.type)), {"cut": cutoff})
    return [r[0] for r in rows if r[0] not in keep]


def delete_jobs(session: Session, ids: list[int], *, max_seconds: float = MAX_SECONDS,
                pause: float = PAUSE_SECONDS, sleep=time.sleep) -> int:
    """Delete these jobs and their rows elsewhere, BATCH at a time (each its own transaction). Returns how many."""
    have = _tables(session)
    children = [t for t in CHILDREN if t in have]
    start, done = time.monotonic(), 0
    for i in range(0, len(ids), BATCH):
        if time.monotonic() - start > max_seconds:
            break
        chunk = ids[i:i + BATCH]
        marks = ",".join(str(int(x)) for x in chunk)
        for t in children:
            session.execute(text(f"DELETE FROM {t} WHERE job_id IN ({marks})"))
        session.execute(text(f"DELETE FROM jobs WHERE id IN ({marks})"))
        session.commit()
        done += len(chunk)
        if pause:
            sleep(pause)  # let the polls and the site write
    return done


def step(session: Session, now: datetime | None = None, dry_run: bool = False, force: bool = False,
         max_seconds: float = MAX_SECONDS) -> dict | str:
    now = now or datetime.now(timezone.utc)
    marker = f"prune:{now.date().isoformat()}"
    if not dry_run and not force:
        if now.hour not in RUN_HOURS_UTC:
            return "not the hour"
        if session.get(ProbeCache, marker):
            return "done today"
    t = time.monotonic()
    ids = candidates(session, now)
    found_in = round(time.monotonic() - t, 1)
    if dry_run:
        return {"would_delete": len(ids), "seconds": found_in, "keep_closed_days": KEEP_CLOSED_DAYS}
    deleted = delete_jobs(session, ids, max_seconds=max_seconds)
    out = {"deleted": deleted, "left_for_tomorrow": len(ids) - deleted, "seconds": round(time.monotonic() - t, 1)}
    session.merge(ProbeCache(company_key=marker, probed_at=now, found=json.dumps(out)[:200]))
    session.merge(ProbeCache(company_key="prune:last", probed_at=now, found=json.dumps(out)[:200]))
    session.commit()
    log.info("pruned closed non-IT jobs: %s", out)
    return out


def main() -> None:
    import argparse

    from app.db import SessionLocal

    ap = argparse.ArgumentParser(description="Delete non-IT jobs closed long ago.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-seconds", type=float, default=MAX_SECONDS)
    a = ap.parse_args()
    with SessionLocal() as s:
        print(json.dumps(step(s, dry_run=a.dry_run, force=True, max_seconds=a.max_seconds), indent=1))


if __name__ == "__main__":
    main()
