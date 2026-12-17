"""How fast the API answers, for the health check's "page speed" line (2026-12-16).

The slow-request log (main._log_slow) needs someone to read the journal; slowdowns were found only when the user
noticed them. The API keeps each request's time for 24 hours (in memory; a restart starts afresh) and writes a
summary to `api_timings.json` next to the database at most once a minute: count, median, 95th percentile, how many
took over SLOW_SECONDS, and the slowest few (path and query, no user). /api/status is left out: every open tab asks
for it every 30 s and it would drown the rest.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path

WINDOW_SECONDS = 24 * 3600
MAX_KEPT = 100_000
SLOW_SECONDS = 3.0
WRITE_EVERY = 60
_lock = threading.Lock()
_times: deque = deque(maxlen=MAX_KEPT)  # (at, seconds, method, path, query)
_started = time.time()
_written = 0.0


def _path() -> Path | None:
    from app.config import settings

    if ":memory:" in settings.database_url or not settings.database_url.startswith("sqlite:///"):
        return None
    from app.matching import _models_dir

    return Path(_models_dir()).parent / "api_timings.json"


def record(method: str, path: str, query: str, seconds: float) -> None:
    if not path.startswith("/api/") or path == "/api/status":
        return
    now = time.time()
    with _lock:
        _times.append((now, seconds, method, path, query[:300]))
    if now - _written > WRITE_EVERY:
        threading.Thread(target=write, daemon=True).start()


def summary(now: float | None = None) -> dict:
    now = now or time.time()
    with _lock:
        while _times and _times[0][0] < now - WINDOW_SECONDS:
            _times.popleft()
        rows = list(_times)
    secs = sorted(r[1] for r in rows)

    def pct(p: float) -> float:
        return round(secs[min(len(secs) - 1, int(p * len(secs)))], 2) if secs else 0.0

    slowest = sorted(rows, key=lambda r: -r[1])[:5]
    return {"at": now, "since": max(_started, now - WINDOW_SECONDS), "count": len(secs), "p50": pct(0.5),
            "p95": pct(0.95), "max": round(secs[-1], 2) if secs else 0.0,
            "slow": sum(1 for s in secs if s > SLOW_SECONDS),
            "slowest": [{"seconds": round(r[1], 1), "at": r[0], "request": f"{r[2]} {r[3]}?{r[4]}"[:200]}
                        for r in slowest]}


def write() -> None:
    global _written
    _written = time.time()
    p = _path()
    if p is None:
        return
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(summary()))
        os.replace(tmp, p)
    except OSError:
        pass
