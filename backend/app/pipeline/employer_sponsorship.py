"""How often each employer's postings rule out sponsorship, for jobs we can't read (2026-12-22, the user's yes).

Workday refuses us, so many of its jobs carry only a ~40-character stub and the sponsorship rules have nothing to
read: Centene's data analyst jobs with a description all say "Sponsorship ... not available", the undescribed ones
showed no badge. So once a night, per employer (company_key), the IT jobs first seen in the last HISTORY_DAYS that
have a description are counted, with those that rule sponsorship out (Job.no_sponsor). Employers with
MIN_DESCRIBED+ such postings of which MIN_SHARE+ rule it out are kept in `employer_sponsor_stats`; their jobs with no
description show "Rules out sponsorship in N% of its postings" (main._page_signals). A badge only: nothing hidden,
no filter, the job's own flags untouched.

Index-only (three walks, ~40 s on the server): ids, no_sponsor and it_role from ix_jobs_id_feed, described from
ix_jobs_company_sync, company_key from ix_jobs_company_titles. Once a night in RUN_HOURS_UTC (marker probe_cache
"empsponsor:<date>", summary "empsponsor:last"). CLI: python -m app.pipeline.employer_sponsorship [--dry-run]
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.db import is_sqlite
from app.models import EmployerSponsorStat, ProbeCache

log = logging.getLogger(__name__)

HISTORY_DAYS = 180
MIN_DESCRIBED = 10
MIN_SHARE = 0.5
RUN_HOURS_UTC = range(5, 11)
IT_ROLES = ("tech", "edge", "kept")


def _hint(index: str) -> str:
    return f" INDEXED BY {index}" if is_sqlite else ""


def counts(session: Session, now: datetime | None = None) -> dict[str, list[int]]:
    """{company_key: [described, rules_out]} over IT jobs first seen in HISTORY_DAYS."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    feed = {i: bool(ns) for i, ns in session.execute(text(
        f"SELECT id, no_sponsor FROM jobs{_hint('ix_jobs_id_feed')} WHERE first_seen_at >= :cutoff "
        "AND it_role IN ('tech', 'edge', 'kept')"), {"cutoff": cutoff})}
    described = {i for (i,) in session.execute(text(
        f"SELECT id FROM jobs{_hint('ix_jobs_company_sync')} WHERE described = 1")) if i in feed}
    out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for key, i in session.execute(text(f"SELECT company_key, id FROM jobs{_hint('ix_jobs_company_titles')}")):
        if key and i in described:
            s = out[key]
            s[0] += 1
            s[1] += feed[i]
    return dict(out)


def kept(stats: dict[str, list[int]]) -> dict[str, tuple[int, int]]:
    return {k: (d, n) for k, (d, n) in stats.items() if d >= MIN_DESCRIBED and n / d >= MIN_SHARE}


def refresh(session: Session, now: datetime | None = None) -> dict:
    rows = kept(counts(session, now))
    session.execute(delete(EmployerSponsorStat))
    session.add_all(EmployerSponsorStat(company_key=k, described=d, rules_out=n) for k, (d, n) in rows.items())
    session.commit()
    _cache.clear()
    return {"employers": len(rows)}


def step(session: Session, now: datetime | None = None, force: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    marker = f"empsponsor:{now.date().isoformat()}"
    if not force and (now.hour not in RUN_HOURS_UTC or session.get(ProbeCache, marker)):
        return {"skipped": True}
    started = time.monotonic()
    out = refresh(session, now)
    out["seconds"] = round(time.monotonic() - started, 1)
    for key in (marker, "empsponsor:last"):
        session.merge(ProbeCache(company_key=key, probed_at=now, found=json.dumps(out)[:200]))
    session.commit()
    return out


# ---------- serving ----------

CACHE_SECONDS = 3600
_cache: dict = {}
_lock = threading.Lock()


def _table(session: Session) -> dict[str, tuple[int, int]]:
    with _lock:
        if _cache.get("at") and time.monotonic() - _cache["at"] < CACHE_SECONDS:
            return _cache["rows"]
    rows = {k: (d, n) for k, d, n in session.execute(select(
        EmployerSponsorStat.company_key, EmployerSponsorStat.described, EmployerSponsorStat.rules_out))}
    with _lock:
        _cache.update(rows=rows, at=time.monotonic())
    return rows


def signal(session: Session, job) -> dict | None:
    """For a job with no description of its own and no flag: how often its employer's postings rule sponsorship out."""
    if job.no_sponsor or job.described or not job.company_key:
        return None
    row = _table(session).get(job.company_key)
    if not row:
        return None
    described, rules_out = row
    return {"rules_out": rules_out, "described": described, "share": round(rules_out / described, 2)}


if __name__ == "__main__":
    from app.db import SessionLocal

    with SessionLocal() as s:
        if "--dry-run" in sys.argv:
            rows = kept(counts(s))
            print(f"{len(rows)} employers")
            for k, (d, n) in sorted(rows.items(), key=lambda x: -x[1][0])[:40]:
                print(f"{k}: {n}/{d} ({n / d:.0%})")
        else:
            print(step(s, force=True))
