"""Location picker counts (country, state, city, open IT jobs), counted in their own low-priority process.

Counted inside the API, the grouped pass turned ~50-160k rows into Python objects in a background thread, which held
Python's GIL and set off full garbage collections: the stall watch's dumps of 2026-12-24 and 2026-12-25 caught the
whole site frozen 4-6 s each time while `_place_counts` fetched its rows after a fast poll. So on the server the
count runs as `python -m app.place_counts` (nice 10, one at a time) and writes `place_counts.json` next to the
database; the API only reads that file when it is newer than its snapshot. Tests and an in-memory database keep
counting in the API process (`path()` is None).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

log = logging.getLogger(__name__)


def path() -> Path | None:
    from app.config import settings

    if ":memory:" in settings.database_url or not settings.database_url.startswith("sqlite:///"):
        return None
    from app.matching import _models_dir

    return Path(_models_dir()).parent / "place_counts.json"


def compute(session) -> list[tuple]:
    from sqlalchemy import func, select

    from app.models import Job, JobLocation

    return [tuple(r) for r in session.execute(
        select(JobLocation.country, JobLocation.state, JobLocation.city, func.count())
        .join(Job, Job.id == JobLocation.job_id)
        # IT only, as the feed shows (2026-12-11): non-IT jobs made the counts look bigger
        .where(Job.closed_at.is_(None), Job.is_repost.is_(False), Job.it_role.is_distinct_from("other"))
        .group_by(JobLocation.country, JobLocation.state, JobLocation.city)
    ).all()]


def save(rows: list[tuple], where: Path) -> None:
    tmp = where.with_suffix(".tmp")
    tmp.write_text(json.dumps([list(r) for r in rows]), encoding="utf-8")
    os.replace(tmp, where)


def load(where: Path) -> tuple[float, list[tuple]] | None:
    """(file time, rows) or None when there is no readable file."""
    try:
        mtime = where.stat().st_mtime
        return mtime, [tuple(r) for r in json.loads(where.read_text(encoding="utf-8"))]
    except (OSError, ValueError):
        return None


_proc: subprocess.Popen | None = None
_proc_lock = threading.Lock()


def refresh_in_background() -> bool:
    """Start the count in its own process (one at a time). False when there is no file to write (tests)."""
    global _proc
    if path() is None:
        return False
    with _proc_lock:
        if _proc is not None and _proc.poll() is None:
            return True  # the last count is still running
        extra = {"preexec_fn": lambda: os.nice(10)} if os.name != "nt" else {}
        try:
            _proc = subprocess.Popen([sys.executable, "-m", "app.place_counts"],
                                     cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.DEVNULL, **extra)
        except OSError:
            log.warning("Could not start the location count", exc_info=True)
            return False
    return True


def main() -> None:
    from app.db import SessionLocal

    where = path()
    if where is None:
        print("no database file to write next to")
        return
    with SessionLocal() as s:
        rows = compute(s)
    save(rows, where)
    print(f"{len(rows)} places saved to {where.name}")


if __name__ == "__main__":
    main()
