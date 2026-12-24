"""Each person's first page, read ahead so it opens warm.

The page itself loads in a tenth of a second, but its first list of jobs reads the 13 GB database: right after a
restart, or once polls and long jobs have pushed its pages out of memory, that first list took 8-19 s (the user,
2026-12-16) while the same request warm takes 0.2 s. The Feed keeps its filters in the browser, so the server
remembers the last first-page queries each person asked for (`remember`, from the response-cache middleware;
query strings only, `warm_pages.json` next to the database) and replays them after startup and after each fast
poll (`warm`), signed in as that person for the moment through a session that is deleted right after.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

log = logging.getLogger(__name__)

PER_USER = 2  # For you and All jobs each keep their own filters
ACTIVE_DAYS = 14  # people who haven't opened the Feed for this long aren't warmed
_lock = threading.Lock()
_memory: dict = {}
_known: dict[str, str] = {}  # cookie hash -> last query seen (spares a database read per page)
_warming = threading.Lock()
_replaying: set[str] = set()  # cookie hashes of this module's own replays: they mustn't count as a visit


def _path() -> Path | None:
    from app.config import settings

    if ":memory:" in settings.database_url or not settings.database_url.startswith("sqlite:///"):
        return None
    from app.matching import _models_dir

    return Path(_models_dir()).parent / "warm_pages.json"


def _load() -> dict:
    p = _path()
    if p is None:
        return _memory
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    p = _path()
    if p is None:
        return
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


REPLAY_HEADER = "X-FreshJobs-Warm"  # marks a replay: not counted in the slow-request log or the speed line


def first_page(query: str) -> bool:
    """A Feed list's first page (no offset, or 0), not a later page, a count or a prefetch of the next."""
    params = dict(parse_qsl(query))
    # A one-job count or a script's probe is not a page anyone opens: the portal check's "_check=", and any parameter
    # starting with "_" (2026-12-19: profiling runs' "_prof=" and "_w=" were remembered as two people's first pages,
    # so the warm-up replayed test searches instead of theirs). The site's own requests never use one.
    if any(k.startswith("_") for k in params) or not params.get("limit", "50").isdigit() or int(params.get("limit", "50")) < 10:
        return False
    return params.get("offset", "0") in ("", "0")


def changed(cookie: str, query: str) -> bool:
    """Worth a `remember` call: a person's first page not already noted (checked in memory, no database read)."""
    if not cookie or not first_page(query):
        return False
    key = hashlib.sha256(cookie.encode()).hexdigest()
    return key not in _replaying and _known.get(key) != query


def remember(cookie: str, query: str) -> None:
    """Note that this login asked for this first page."""
    if not changed(cookie, query):
        return
    key = hashlib.sha256(cookie.encode()).hexdigest()
    from app.auth import _sha
    from app.db import SessionLocal
    from app.models import AuthSession

    with SessionLocal() as s:
        row = s.get(AuthSession, _sha(cookie))
        if row is None or row.view_as_user_id is not None:  # the admin viewing as someone is not that someone
            return
        user_id = str(row.user_id)
    _known[key] = query
    with _lock:
        state = _load()
        mine = [q for q in state.get(user_id, {}).get("queries", []) if q != query]
        state[user_id] = {"queries": ([query] + mine)[:PER_USER], "at": time.time()}
        _save(state)


_proc: subprocess.Popen | None = None
_proc_lock = threading.Lock()


def warm_in_background(delay: float = 0) -> None:
    """Run warm() in its own low-priority process. The replays only warm the disk cache, which every process shares,
    and run inside the API they took Python's GIL from the event loop: the stall watch logged the whole site frozen
    4-10 s five times on 2026-12-24, each time while a replay (and the role counts) ran after a fast poll."""
    global _proc
    with _proc_lock:
        if _proc is not None and _proc.poll() is None:
            return  # the last one is still warming
        cmd = [sys.executable, "-m", "app.warm_pages"] + (["--delay", str(delay)] if delay else [])
        extra = {"preexec_fn": lambda: os.nice(10)} if os.name != "nt" else {}
        try:
            _proc = subprocess.Popen(cmd, cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.DEVNULL,
                                     **extra)
        except OSError:
            log.warning("Could not start the first-page warm-up", exc_info=True)


def warm(app=None) -> dict:
    """Replay every recently active person's remembered first pages. One run at a time; never raises."""
    if not _warming.acquire(blocking=False):
        return {"skipped": "already warming"}
    try:
        return _warm(app)
    except Exception:  # warming is a nicety: it must never break startup or a poll
        log.warning("Warming first pages failed", exc_info=True)
        return {"error": True}
    finally:
        _warming.release()


def _warm(app) -> dict:
    from fastapi.testclient import TestClient

    from app.auth import COOKIE, _sha
    from app.db import SessionLocal
    from app.models import AuthSession, User

    if app is None:
        from app.main import app
    state = _load()
    cutoff = time.time() - ACTIVE_DAYS * 86400
    done, took = 0, 0.0
    client = TestClient(app)
    for user_id, entry in state.items():
        if entry.get("at", 0) < cutoff:
            continue
        token = secrets.token_urlsafe(32)
        hashed = hashlib.sha256(token.encode()).hexdigest()
        _replaying.add(hashed)
        with SessionLocal() as s:
            user = s.get(User, int(user_id))
            if user is None or user.disabled:
                continue
            s.add(AuthSession(token_hash=_sha(token), user_id=user.id,
                              expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
            s.commit()
        try:
            for query in entry.get("queries", []):
                start = time.monotonic()
                client.get(f"/api/jobs?{query}", headers={"Cookie": f"{COOKIE}={token}", REPLAY_HEADER: "1"})
                took += time.monotonic() - start
                done += 1
        finally:
            with SessionLocal() as s:
                row = s.get(AuthSession, _sha(token))
                if row is not None:
                    s.delete(row)
                    s.commit()
            _replaying.discard(hashed)
    return {"pages": done, "seconds": round(took, 1)}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Replay recently active people's first pages (warms the disk cache).")
    parser.add_argument("--delay", type=float, default=0, help="seconds to wait first")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    time.sleep(args.delay)
    log.info("first pages warmed: %s", warm())
