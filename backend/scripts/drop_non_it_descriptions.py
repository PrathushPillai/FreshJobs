"""Drop the saved descriptions of jobs that are clearly not IT, once (2026-12-07, the user's decision).

Non-IT jobs (it_role "other", pipeline/tech_roles) were ~78% of the jobs and their descriptions ~9 GB of the
database. Their rows stay (title, employer, places, dates and every flag already derived from the description), so
"Show non-IT jobs too" still lists them, and opening one fetches its description again on demand. A job in someone's
For you (role_match) or in someone's tracker keeps its description. described = NULL marks "dropped on purpose", so
enrichment never fetches it again (poller.drop_description_if_not_it does the same for new jobs).

The candidates' ids come index-only from ix_jobs_by_found_v2 (it holds it_role and role_match); each batch of
BATCH ids is one short UPDATE, retried on "database is locked", so it's safe beside the running backend. The file
doesn't shrink: the freed pages are reused by new jobs (VACUUM would shrink it, with the site down). Progress is
saved (drop_non_it_descriptions.json next to the database), so --resume continues a cut-off run.

    PYTHONPATH=. nice -n 15 .venv/bin/python scripts/drop_non_it_descriptions.py [--dry-run] [--resume]
"""

import argparse
import json
import time
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.matching import _models_dir

BATCH = 500
PAUSE = 0.2  # seconds between batches: the lanes' saves get the write lock in between
PROGRESS = Path(_models_dir()).parent / "drop_non_it_descriptions.json"


def candidates(session) -> list[int]:
    """Ids of non-IT jobs in nobody's For you or tracker, in id order. Index-only on SQLite."""
    hint = "INDEXED BY ix_jobs_by_found_v2 " if session.get_bind().dialect.name == "sqlite" else ""
    ids = session.execute(text(
        f"SELECT id FROM jobs {hint}WHERE it_role = 'other' AND role_match IS NOT 1")).scalars().all()
    tracked = set(session.execute(text("SELECT job_id FROM applications WHERE job_id IS NOT NULL")).scalars())
    return sorted(i for i in ids if i not in tracked)


def drop(session, ids: list[int]) -> int:
    """Blank the descriptions of these jobs that still have one; returns how many changed."""
    hit = [i for (i,) in session.execute(text(
        f"SELECT id FROM jobs WHERE described = 1 AND it_role = 'other' "
        f"AND role_match IS NOT 1 AND id IN ({','.join(map(str, ids))})"))]
    if hit:
        marks = ",".join(map(str, hit))
        session.execute(text(f"DELETE FROM job_texts WHERE job_id IN ({marks})"))
        session.execute(text(f"UPDATE jobs SET described = NULL WHERE id IN ({marks})"))
    return len(hit)


def _write(ids: list[int]) -> int:
    for attempt in range(10):
        try:
            with SessionLocal() as s:
                n = drop(s, ids)
                s.commit()
                return n
        except OperationalError as e:
            if "locked" not in str(e) or attempt == 9:
                raise
            time.sleep(5 * (attempt + 1))
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="count the candidates, change nothing")
    ap.add_argument("--resume", action="store_true", help="continue after the last id saved in the progress file")
    args = ap.parse_args()
    started = time.time()
    with SessionLocal() as s:
        ids = candidates(s)
    print(f"{len(ids):,} non-IT jobs outside every For you and tracker ({time.time() - started:.0f} s)", flush=True)
    if args.dry_run:
        return
    done = {"last_id": 0, "dropped": 0}
    if args.resume and PROGRESS.exists():
        done = json.loads(PROGRESS.read_text())
    ids = [i for i in ids if i > done["last_id"]]
    for k in range(0, len(ids), BATCH):
        chunk = ids[k:k + BATCH]
        done["dropped"] += _write(chunk)
        done["last_id"] = chunk[-1]
        PROGRESS.write_text(json.dumps(done))
        if (k // BATCH) % 200 == 0:
            print(f"{k + len(chunk):,} of {len(ids):,} read, {done['dropped']:,} descriptions dropped "
                  f"({(time.time() - started) / 60:.0f} min)", flush=True)
        time.sleep(PAUSE)
    print(f"done: {done['dropped']:,} descriptions dropped in {(time.time() - started) / 60:.0f} min", flush=True)


if __name__ == "__main__":
    main()
