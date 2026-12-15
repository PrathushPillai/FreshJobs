"""Re-check recent open jobs against the repeat rules, for jobs saved before a rule was added (2026-12-12:
`dedupe.title_key`, a copy's own wrapping on another source, the job-id part of a link). The live check
(`dedupe.find_original`) only runs as a job arrives, so jobs saved earlier keep their old verdict until a pass like
this one.

Each open, not-yet-repeat job first seen in the last --days is checked as the poller would have checked it when it
was saved: with `now` = its first_seen_at, against jobs saved before it (lower id) and not in its own poll, and
"still open" meaning open at that time (a same-board job in another city that closed later was a separate opening
then, and stays one). A match is marked like process_company marks it: is_repost, repost_of_id and a "duplicate"
(the original is open on another source) or "repost" event; an aggregator's open copy of a board's job is the one
marked instead (the feed keeps the direct link).

Reads are index-only where they can be (ix_jobs_by_found_v2, ix_jobs_company_titles); a job's full row is read only
when its title has an earlier candidate. Dry run by default: counts by kind and employer, and examples.

    PYTHONPATH=. .venv/bin/python scripts/recheck_repeats.py --days 14 [--it-only] [--examples 40] [--apply]
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.config import settings
from app.db import SessionLocal
from app.models import Job, JobEvent
from app.pipeline.dedupe import _title_parts, find_original


class _NotBefore:
    """find_original's same_poll_ids: jobs saved after this one (a higher id) or in its own poll."""

    def __init__(self, job_id: int, poll_ids: set[int]):
        self.job_id, self.poll_ids = job_id, poll_ids

    def __contains__(self, other_id) -> bool:
        return other_id >= self.job_id or other_id in self.poll_ids


def _dt(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _is_aggregator(company) -> bool:
    from app.sources import ADAPTERS

    return bool(company) and getattr(ADAPTERS.get(company.ats), "aggregator", False)


def recheck(session, days: int = 14, it_only: bool = False, now: datetime | None = None) -> list[dict]:
    """The matches among open, not-yet-repeat jobs first seen in the last `days`: dicts with job, original,
    kind ("duplicate", "repost", or "flip": the original is an aggregator's copy, marked instead)."""
    now = now or datetime.now(timezone.utc)
    window = timedelta(days=settings.repost_window_days)
    since = (now - timedelta(days=days)).replace(tzinfo=None)
    it = " AND it_role IS NOT 'other'" if it_only else ""
    targets = {r[0] for r in session.execute(text(
        "SELECT id FROM jobs INDEXED BY ix_jobs_by_found_v2 WHERE closed_at IS NULL AND is_repost = 0 "
        f"AND first_seen_at >= :since{it}"), {"since": since.isoformat(" ")})}
    if not targets:
        return []
    # Every job an employer saved in the window before the oldest target, from the covering index alone.
    rows_by_key: dict[str, list] = defaultdict(list)
    for job_id, key, first_seen, closed_at, board_id, title in session.execute(text(
            "SELECT id, company_key, first_seen_at, closed_at, company_id, title FROM jobs INDEXED BY ix_jobs_company_titles "
            "WHERE company_key >= '' AND first_seen_at >= :lo"), {"lo": (since - window - timedelta(days=1)).isoformat(" ")}):
        rows_by_key[key].append((job_id, _dt(first_seen), _dt(closed_at), board_id, title or ""))

    found = []
    for key, rows in rows_by_key.items():
        mine = [r for r in rows if r[0] in targets]
        if not mine:
            continue
        keys = {r[0]: _title_parts(r[4]) for r in rows}
        saved_together: dict[tuple, set] = defaultdict(set)  # one poll: (board, first_seen_at)
        on_board: dict[int, set] = defaultdict(set)
        for r in rows:
            saved_together[(r[3], r[1])].add(r[0])
            on_board[r[3]].add(r[0])
        groups: dict[tuple, list] = defaultdict(list)
        for r in mine:
            groups[(r[3], r[1])].append(r)
        for (board_id, saved_at), polled in groups.items():
            poll_ids = saved_together[(board_id, saved_at)]
            cutoff = saved_at - window
            by_title: dict[str, list] = defaultdict(list)
            for job_id, first_seen, closed_at, cand_board, _ in rows:
                if first_seen >= cutoff and (closed_at is None or closed_at >= cutoff):
                    k, code = keys[job_id]
                    by_title[k].append((job_id, cand_board, closed_at is None or closed_at > saved_at, code))
            for job_id, *_ in polled:
                earlier = [c for c in by_title.get(keys[job_id][0], ()) if c[0] < job_id and c[0] not in poll_ids]
                if not earlier:
                    continue  # nothing to compare with: the row (and its description) is never read
                job = session.get(Job, job_id)
                # A board's first scan dates its jobs by their posted dates, so its poll is every earlier job on the
                # board (there were none before it).
                same_poll = on_board[board_id] if job.baseline else poll_ids
                original = find_original(
                    session, key, job.title, job.location or "", job.description or "", saved_at.replace(tzinfo=timezone.utc),
                    settings.repost_window_days, _NotBefore(job_id, same_poll), board_id, {key: by_title},
                    url=job.url or "", aggregator=_is_aggregator(job.company))
                if original is None:
                    continue
                open_elsewhere = original.closed_at is None and original.company_id != board_id
                if open_elsewhere and not _is_aggregator(job.company) and _is_aggregator(original.company):
                    kind = "flip"
                else:
                    kind = "duplicate" if open_elsewhere else "repost"
                found.append({"job": job, "original": original, "kind": kind})
    return found


def apply(session, found: list[dict], now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    for i, m in enumerate(found, 1):
        job, original = m["job"], m["original"]
        if m["kind"] == "flip":
            original.is_repost, original.repost_of_id = True, job.id
            session.add(JobEvent(job_id=original.id, kind="duplicate", at=now,
                                 detail=f"also listed on {job.company.name}'s own board (job {job.id}; re-check)"))
            continue
        job.is_repost, job.repost_of_id = True, original.id
        detail = (f"also listed via {original.company.name} (job {original.id}; re-check)" if m["kind"] == "duplicate"
                  else f"repost of job {original.id} (re-check)")
        session.add(JobEvent(job_id=job.id, kind=m["kind"], at=now, detail=detail))
        if i % 500 == 0:
            session.commit()
    session.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=14, help="jobs first seen in this many days (default 14)")
    ap.add_argument("--it-only", action="store_true", help="only jobs not labelled clearly non-IT")
    ap.add_argument("--examples", type=int, default=40)
    ap.add_argument("--apply", action="store_true", help="mark the matches (default: a dry run)")
    args = ap.parse_args()
    with SessionLocal() as session:
        with session.no_autoflush:
            found = recheck(session, args.days, args.it_only)
        print(f"{len(found):,} open jobs first seen in {args.days} days match an earlier job:",
              dict(Counter(m["kind"] for m in found)))
        print("by employer:", Counter(m["job"].company_key for m in found).most_common(15))
        for m in found[:args.examples]:
            j, o = m["job"], m["original"]
            print(f"  {m['kind']:9s} {j.id} {j.title!r} ({j.location[:40]}, {j.company.ats}) -> "
                  f"{o.id} {o.title!r} ({o.location[:40]}, {o.company.ats}, {'open' if o.closed_at is None else 'closed'})")
        if args.apply:
            apply(session, found)
            print(f"marked {len(found):,}")


if __name__ == "__main__":
    main()
