"""One ledger of Groq's free quota, shared by every caller and process, so background jobs never use up what people
need for the features they click.

Groq's free plan allows each model `limit` requests a day (100, measured 2026-12-16 from its own headers), refilled
gradually: the `x-ratelimit-reset-requests` header is the time until the bucket is full again, about one request
every 14 minutes. Every Groq response carries `x-ratelimit-remaining-requests`, so after each call `note()` saves
what Groq says is left, and `remaining()` adds what has refilled since.

User-facing features (Ask FreshJobs, resume fixes and tailoring, outreach drafts, Apply today) call freely.
Background jobs (the visa reader, the nightly AI title review and staffing review) ask `background_ok()` before
each request and stop for the run while fewer than `RESERVE_SHARE` of a model's daily requests are left. On
2026-12-16 the visa reader (up to 40 requests an hour on 120b) and the staffing review (up to 100 a night on 20b)
had left 2 and 0 requests for people.

The ledger is `ai_quota.json` next to the database (rewritten whole via os.replace; processes racing on it only
make the estimate a request or two off). An in-memory database (tests) keeps it in memory.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_LIMIT = 100  # requests a day per model on Groq's free plan
DAY_SECONDS = 86400
RESERVE_SHARE = 0.4  # background jobs leave this share of a model's daily requests to people
KEEP_DAYS = 8  # usage counts per kind kept this many days

_lock = threading.Lock()
_memory: dict = {}


def _path() -> Path | None:
    from app.config import settings

    if ":memory:" in settings.database_url or not settings.database_url.startswith("sqlite:///"):
        return None
    from app.matching import _models_dir

    return Path(_models_dir()).parent / "ai_quota.json"


def _load() -> dict:
    p = _path()
    if p is None:
        return _memory
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    p = _path()
    if p is None:
        if state is not _memory:
            _memory.clear()
            _memory.update(state)
        return
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(state), encoding="utf-8")
        for _ in range(5):  # Windows refuses the replace while another process has the file open
            try:
                os.replace(tmp, p)
                return
            except PermissionError:
                threading.Event().wait(0.05)
    except OSError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


def duration(text: str | None) -> float | None:
    """Groq's reset times: "23h31m12s", "14m24s", "697ms", "2.5s"."""
    if not text:
        return None
    total, found = 0.0, False
    for value, unit in re.findall(r"([\d.]+)(ms|h|m|s)", text):
        found = True
        total += float(value) * {"h": 3600, "m": 60, "s": 1, "ms": 0.001}[unit]
    return total if found else None


def note(model: str, resp, kind: str = "", now: datetime | None = None) -> None:
    """Record a Groq response: what its headers say is left, and one request used by `kind`."""
    now = now or datetime.now(timezone.utc)
    headers = getattr(resp, "headers", None) or {}
    try:
        remaining = int(headers.get("x-ratelimit-remaining-requests"))
    except (TypeError, ValueError):
        remaining = None
    try:
        limit = int(headers.get("x-ratelimit-limit-requests"))
    except (TypeError, ValueError):
        limit = None
    status = getattr(resp, "status_code", 200)
    with _lock:
        state = _load()
        m = state.setdefault("models", {}).setdefault(model, {})
        if limit:
            m["limit"] = limit
        if remaining is not None:
            m["remaining"], m["at"] = remaining, now.isoformat()
        elif status == 429 and "requests per day" in (getattr(resp, "text", "") or "").lower():
            m["remaining"], m["at"] = 0, now.isoformat()
        elif "remaining" in m:  # no header: count the request ourselves
            m["remaining"], m["at"] = max(0, _estimate(m, now) - 1), now.isoformat()
        day = now.strftime("%Y-%m-%d")
        used = state.setdefault("used", {}).setdefault(day, {})
        key = f"{model}|{kind or 'other'}"
        used[key] = used.get(key, 0) + 1
        for old in sorted(state["used"])[:-KEEP_DAYS]:
            state["used"].pop(old, None)
        _save(state)


def _estimate(m: dict, now: datetime) -> int:
    limit = m.get("limit") or DEFAULT_LIMIT
    try:
        elapsed = (now - datetime.fromisoformat(m["at"])).total_seconds()
    except (KeyError, ValueError, TypeError):
        return limit
    return min(limit, int(m.get("remaining", limit) + max(0.0, elapsed) * limit / DAY_SECONDS))


def remaining(model: str, now: datetime | None = None) -> int | None:
    """Requests left for this model now (Groq's last count plus what has refilled since); None when never seen."""
    m = _load().get("models", {}).get(model)
    if not m or "remaining" not in m:
        return None
    return _estimate(m, now or datetime.now(timezone.utc))


def reserve(model: str) -> int:
    limit = (_load().get("models", {}).get(model) or {}).get("limit") or DEFAULT_LIMIT
    return math.ceil(limit * RESERVE_SHARE)


def background_ok(model: str, need: int = 1, now: datetime | None = None) -> bool:
    """May a background job spend `need` requests of this model without eating into people's reserve?"""
    left = remaining(model, now)
    return left is None or left - need >= reserve(model)


def status(now: datetime | None = None) -> dict:
    """Per model: limit, left now, the reserve, and requests per kind today (for the health check and admin)."""
    now = now or datetime.now(timezone.utc)
    state = _load()
    today = state.get("used", {}).get(now.strftime("%Y-%m-%d"), {})
    out = {}
    for model, m in state.get("models", {}).items():
        out[model] = {"limit": m.get("limit") or DEFAULT_LIMIT, "left": remaining(model, now),
                      "reserve": reserve(model),
                      "today": {k.split("|", 1)[1]: v for k, v in sorted(today.items()) if k.startswith(model + "|")}}
    return out
