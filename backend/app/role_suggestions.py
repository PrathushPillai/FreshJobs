"""Role-suggestion counts ("Your roles" bar) for every user's role list, counted in their own low-priority process.

The same move as app/place_counts (2026-12-25): background work in the API process shares Python's GIL with every
request, and the stall watch caught the site frozen while the location counts ran there. The suggestions were the
last recount still in an API thread (~40 counts per role list after every fast poll), so on the server
`python -m app.role_suggestions` (nice 10, one at a time) counts every user's own role list and writes
`role_suggestions.json` next to the database ({"<role|role>": [{role, open_jobs}, ...]}); the API reads the file when
it is newer than what it has. A role list not in the file yet (just changed) is still counted in the API once.
Tests and an in-memory database count in the API (`path()` is None).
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


def key_of(roles) -> str:
    return "|".join(sorted({r.strip().lower() for r in roles if r and r.strip()}))


def path() -> Path | None:
    from app.config import settings

    if ":memory:" in settings.database_url or not settings.database_url.startswith("sqlite:///"):
        return None
    from app.matching import _models_dir

    return Path(_models_dir()).parent / "role_suggestions.json"


def role_lists(session) -> list[tuple[str, ...]]:
    from sqlalchemy import select

    from app.models import UserPrefs

    lists = {tuple(k.split("|")) for k in (key_of(p or []) for p in session.scalars(select(UserPrefs.include_keywords))) if k}
    return sorted(lists, key=len)


def load(where: Path) -> tuple[float, dict] | None:
    try:
        return where.stat().st_mtime, json.loads(where.read_text(encoding="utf-8"))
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
            return True
        extra = {"preexec_fn": lambda: os.nice(10)} if os.name != "nt" else {}
        try:
            _proc = subprocess.Popen([sys.executable, "-m", "app.role_suggestions"],
                                     cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.DEVNULL, **extra)
        except OSError:
            log.warning("Could not start the role-suggestion count", exc_info=True)
            return False
    return True


def main() -> None:
    from app.db import SessionLocal
    from app.main import _compute_suggestions

    where = path()
    if where is None:
        print("no database file to write next to")
        return
    out = {}
    with SessionLocal() as s:
        for roles in role_lists(s):
            out[key_of(roles)] = _compute_suggestions(s, set(roles))
    tmp = where.with_suffix(".tmp")
    tmp.write_text(json.dumps(out), encoding="utf-8")
    os.replace(tmp, where)
    print(f"{len(out)} role lists saved to {where.name}")


if __name__ == "__main__":
    main()
