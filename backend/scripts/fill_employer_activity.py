"""Fill employer_activity (hiring momentum, app/employer_signals.py) for the last 5 weeks from the jobs saved
before it was counted live (2026-12-10). One index-only pass over ix_jobs_company_titles.

A job counts as new IT hiring on the day it was found when its title isn't clearly non-IT (tech_roles.classify).
First scans (baseline) aren't new hiring, and the index doesn't say which jobs were baseline, so a source whose
oldest job id falls inside the window (a board added in those 5 weeks) is left out whole. Days before today only:
today's count is the live one.

    python scripts/fill_employer_activity.py [--dry-run]
"""

import argparse
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import bindparam, text  # noqa: E402

from app.db import SessionLocal, init_db  # noqa: E402
from app.models import Job  # noqa: E402
from app.pipeline.tech_roles import classify  # noqa: E402

WEEKS = 5


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.dry_run:
        init_db()
    today = datetime.now(timezone.utc).date()
    since = datetime.combine(today - timedelta(days=7 * WEEKS), datetime.min.time(), tzinfo=timezone.utc)
    with SessionLocal() as s:
        # The first job id found in the window: a source with no job before it was added during the window.
        first_id = s.scalar(text("SELECT min(id) FROM jobs INDEXED BY ix_jobs_first_seen_at WHERE first_seen_at >= :t")
                            .bindparams(bindparam("t", type_=Job.first_seen_at.type)), {"t": since})
        print("first job id in the window:", first_id)
        oldest: dict[int, int] = {}
        counts: dict[tuple, int] = defaultdict(int)
        stmt = text("SELECT rowid, company_key, first_seen_at, company_id, title FROM jobs INDEXED BY ix_jobs_company_titles "
                    "WHERE company_key IS NOT NULL").columns(Job.id, Job.company_key, Job.first_seen_at, Job.company_id, Job.title)
        rows = 0
        recent = []
        for jid, key, seen, cid, title in s.execute(stmt):
            rows += 1
            if cid is not None and (cid not in oldest or jid < oldest[cid]):
                oldest[cid] = jid
            if seen and seen >= since and seen.date() < today and key:
                recent.append((jid, key, seen.date(), cid, title))
        for jid, key, day, cid, title in recent:
            if first_id is not None and oldest.get(cid, 0) >= first_id:
                continue  # a board added during the window: its first scan isn't new hiring
            if classify(title or "") == "other":
                continue
            counts[(key, day)] += 1
        print(f"{rows} index rows, {len(recent)} found in the window, {len(counts)} employer-days, "
              f"{sum(counts.values())} new IT jobs")
        if args.dry_run:
            top = sorted(counts.items(), key=lambda kv: -kv[1])[:10]
            print(top)
            return
        items = [{"k": k, "d": d, "n": n} for (k, d), n in counts.items()]
        for i in range(0, len(items), 5000):
            s.execute(text("INSERT OR REPLACE INTO employer_activity (company_key, day, new_it) VALUES (:k, :d, :n)"),
                      items[i:i + 5000])
            s.commit()
        print("saved")


if __name__ == "__main__":
    main()
