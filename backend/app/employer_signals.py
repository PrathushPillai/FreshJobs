"""What we know about an employer from our own history and the DOL data (2026-12-10, the user's picks 2, 5 and 6):

- **Likely cap-exempt** (`cap_exempt`): universities, colleges, academic medical schools and nonprofit research
  institutes can file H-1Bs all year, outside the lottery. Decided from the employer's name and, when it filed H-1Bs,
  its DOL industry code (NAICS 6113, colleges and universities). Shown as "likely": the law looks at the employer's
  nonprofit status and university affiliation, which no public file records.
- **Hiring momentum** (`momentum`): new IT jobs found this week against the employer's usual week. Counted as jobs
  are saved (`record_new_jobs`, table employer_activity), because counting them from the jobs table means reading
  a month of job rows.
- **Is this job still real?** (`freshness`): how long the job has been open, how often the employer listed the same
  title in the last 6 months, and how long the employer's jobs usually stay open before they close. Ghost jobs are
  job seekers' top complaint in 2026 surveys; this history is ours alone.
"""

from __future__ import annotations

import re
import statistics
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import bindparam, select, text
from sqlalchemy.orm import Session

from app.models import EmployerActivity, H1BSponsor, Job

# ---------- cap-exempt ----------

# company_key is the employer's name lowercased with every non-letter removed ("universityofmichigan"), so the
# rules are substrings.
_CAP_EXEMPT = re.compile(
    r"university|college|polytechnic|instituteoftechnology|schoolofmedicine|medicalschool|"
    r"researchinstitute|researchfoundation|broadinstitute|howardhughesmedical|fredhutch|salkinstitute|"
    r"scrippsresearch|jacksonlaboratory|whiteheadinstitute|mayoclinic|stjude"
)
# Names that carry the words but aren't institutions of higher education or nonprofit research bodies.
_NOT_CAP_EXEMPT = re.compile(
    r"creditunion|collegeboard|collegehunks|collegepro|collegeave|collegiate|universityofphoenix|universitybank|"
    r"universalis|universityhonda|universityford|universitytoyota|universityhyundai|universitynissan|bookstore|"
    r"collegeapartments|collegefootball|universitysubaru|universitykia|"
    # company training programs, K-12 schools, shops, hotels, housing, nannies and associations (found on the
    # server's 286 matches, 2026-12-10)
    r"capitaluniversity|algouniversity|ventureuniversity|collegeprep|earlycollege|barnesnoble|^bncollege|"
    r"campcollege|collegecontact|collegenannies|collegepark|collegerecruitment|collegetrack|hamptoninn|"
    r"housingcompany|hostproperties|universityorthopedics|universitypartners|^associationof|^americancollegeof|"
    r"toyotaresearch|(?:llc|inc|corp)$"
)
# Exact keys the industry-code rule must skip: an H-1B filer coded as a college whose name is shared with a
# company (Citadel the hedge fund vs The Citadel), or a name too generic to match on.
_NOT_BY_NAICS = {"citadel", "international", "coursera", "commonwealthofmassachusetts", "newschool", "wgu"}
# DOL industry codes of colleges, universities and professional schools.
UNIVERSITY_NAICS = ("6113",)


def cap_exempt_by_name(key: str) -> bool:
    return bool(key) and bool(_CAP_EXEMPT.search(key)) and not _NOT_CAP_EXEMPT.search(key)


_naics_keys: dict = {"at": 0.0, "keys": frozenset()}
_lock = threading.Lock()


def _university_keys(session: Session) -> frozenset:
    """company_key forms of the H-1B filers whose industry code is a college or university, cached for a day."""
    if time.monotonic() - _naics_keys["at"] < 86_400 and _naics_keys["at"]:
        return _naics_keys["keys"]
    with _lock:
        rows = session.execute(select(H1BSponsor.name_key, H1BSponsor.naics)).all()
        keys = frozenset("".join(k.split()) for k, n in rows if (n or "").startswith(UNIVERSITY_NAICS))
        _naics_keys.update(at=time.monotonic(), keys=keys)
    return keys


def cap_exempt(session: Session, key: str) -> bool:
    """The employer (a company_key) is likely cap-exempt."""
    return cap_exempt_by_name(key) or (bool(key) and key in _university_keys(session) and key not in _NOT_BY_NAICS
                                       and not _NOT_CAP_EXEMPT.search(key))


_filter_keys: dict = {"at": 0.0, "keys": frozenset()}


def cap_exempt_keys(session: Session) -> frozenset:
    """Every likely cap-exempt company_key that has jobs, for the filter. One pass over the company_key index
    (index-only, ~10 s on the server), so it is built at startup and kept fresh by `keep_cap_exempt_keys_fresh`;
    a request waits only if nothing was built yet, and an hour-old list is served while it is rebuilt."""
    if _filter_keys["at"]:
        if time.monotonic() - _filter_keys["at"] >= 3600 and _refreshing.acquire(blocking=False):
            threading.Thread(target=_rebuild_in_background, daemon=True).start()
        return _filter_keys["keys"]
    return _build_cap_exempt_keys(session)


_refreshing = threading.Lock()


def _rebuild_in_background() -> None:
    try:
        from app.db import SessionLocal

        with SessionLocal() as s:
            _build_cap_exempt_keys(s)
    except Exception:  # noqa: BLE001 - the old list stays; the next request tries again
        pass
    finally:
        _refreshing.release()


def keep_cap_exempt_keys_fresh(every_seconds: int = 3000) -> None:
    """Build the cap-exempt list at startup and rebuild it before it is an hour old (a thread in main.lifespan)."""
    from app.db import SessionLocal

    while True:
        try:
            with SessionLocal() as s:
                _build_cap_exempt_keys(s)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every_seconds)


def _build_cap_exempt_keys(session: Session) -> frozenset:
    uni = _university_keys(session)
    hint = "INDEXED BY ix_jobs_company_key " if session.get_bind().dialect.name == "sqlite" else ""
    keys = set()
    for (key,) in session.execute(text(f"SELECT DISTINCT company_key FROM jobs {hint}WHERE company_key IS NOT NULL")):
        if key and (cap_exempt_by_name(key) or (key in uni and key not in _NOT_BY_NAICS
                                                 and not _NOT_CAP_EXEMPT.search(key))):
            keys.add(key)
    _filter_keys.update(at=time.monotonic(), keys=frozenset(keys))
    return _filter_keys["keys"]
    uni = _university_keys(session)
    hint = "INDEXED BY ix_jobs_company_key " if session.get_bind().dialect.name == "sqlite" else ""
    keys = set()
    for (key,) in session.execute(text(f"SELECT DISTINCT company_key FROM jobs {hint}WHERE company_key IS NOT NULL")):
        if key and (cap_exempt_by_name(key) or (key in uni and key not in _NOT_BY_NAICS
                                                 and not _NOT_CAP_EXEMPT.search(key))):
            keys.add(key)
    _filter_keys.update(at=time.monotonic(), keys=frozenset(keys))
    return _filter_keys["keys"]


# ---------- hiring momentum ----------

MOMENTUM_WEEKS = 4  # the usual week: the average of the 4 weeks before this one
MOMENTUM_MIN = 5  # at least this many new IT jobs this week to show a surge
MOMENTUM_FACTOR = 2.0  # ... and at least twice the usual week
# One employer-day counts at most this many: more in a day is a bulk load (a board added, or a blocked board caught
# up), not hiring. The backfill's biggest days were exactly that (Qualcomm 1,037 and Accenture ~1,000 a day).
DAY_CAP = 100


def record_new_jobs(session: Session, jobs: list[Job], today: date | None = None) -> None:
    """Count newly found IT jobs per employer and day (the save step calls this for each source). First scans
    (baseline) and repeats don't count: they're not new hiring."""
    today = today or datetime.now(timezone.utc).date()
    counts: dict[str, int] = defaultdict(int)
    for j in jobs:
        if j.baseline or j.is_repost or j.it_role == "other" or not j.company_key:
            continue
        counts[j.company_key] += 1
    if not counts:
        return
    dialect = session.get_bind().dialect.name
    for key, n in counts.items():
        if dialect in ("sqlite", "postgresql"):
            session.execute(text(
                "INSERT INTO employer_activity (company_key, day, new_it) VALUES (:k, :d, :n) "
                "ON CONFLICT (company_key, day) DO UPDATE SET new_it = employer_activity.new_it + :n"),
                {"k": key, "d": today, "n": n})
        else:  # pragma: no cover
            row = session.get(EmployerActivity, (key, today))
            if row:
                row.new_it += n
            else:
                session.add(EmployerActivity(company_key=key, day=today, new_it=n))


def momentum(session: Session, keys: list[str], today: date | None = None) -> dict[str, dict]:
    """{company_key: {"week": new IT jobs in the last 7 days, "usual": average of the 4 weeks before, "surge": bool}}
    for the employers that found any IT job in those 5 weeks."""
    keys = [k for k in set(keys) if k]
    if not keys:
        return {}
    today = today or datetime.now(timezone.utc).date()
    week_start = today - timedelta(days=6)
    since = week_start - timedelta(days=7 * MOMENTUM_WEEKS)
    week: dict[str, int] = defaultdict(int)
    before: dict[str, int] = defaultdict(int)
    for key, day, n in session.execute(select(EmployerActivity.company_key, EmployerActivity.day, EmployerActivity.new_it)
                                       .where(EmployerActivity.company_key.in_(keys), EmployerActivity.day >= since)):
        (week if day >= week_start else before)[key] += min(n, DAY_CAP)
    out = {}
    for key in set(week) | set(before):
        usual = round(before[key] / MOMENTUM_WEEKS, 1)
        out[key] = {"week": week[key], "usual": usual,
                    "surge": week[key] >= MOMENTUM_MIN and week[key] >= MOMENTUM_FACTOR * max(usual, 1)}
    return out


# ---------- is the job still real? ----------

HISTORY_DAYS = 180
STALE_OPEN_DAYS = 60  # open this long, and at least STALE_FACTOR x the employer's usual time to close
STALE_FACTOR = 3
RELISTED_MANY = 3  # the same title listed this many times in HISTORY_DAYS (this one included)
MIN_CLOSED = 5  # closed jobs needed before the employer's usual time-to-close means anything

_close_cache: dict[str, tuple[float, float | None, int]] = {}


def _days_to_close(session: Session, key: str) -> tuple[float | None, int]:
    """Median days the employer's jobs found in the last HISTORY_DAYS stayed open before closing, and how many
    closed. Index-only (ix_jobs_company_titles: company_key, first_seen_at, closed_at); cached for 6 hours."""
    hit = _close_cache.get(key)
    if hit and time.monotonic() - hit[0] < 6 * 3600:
        return hit[1], hit[2]
    since = datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)
    hint = "INDEXED BY ix_jobs_company_titles " if session.get_bind().dialect.name == "sqlite" else ""
    stmt = text(f"SELECT first_seen_at, closed_at FROM jobs {hint}WHERE company_key = :k AND first_seen_at >= :since "
                "AND closed_at IS NOT NULL LIMIT 5000").bindparams(
        bindparam("since", type_=Job.first_seen_at.type)).columns(Job.first_seen_at, Job.closed_at)
    days = [(c - f).total_seconds() / 86400 for f, c in session.execute(stmt, {"k": key, "since": since}) if f and c and c >= f]
    result = (round(statistics.median(days), 1) if len(days) >= MIN_CLOSED else None, len(days))
    _close_cache[key] = (time.monotonic(), *result)
    if len(_close_cache) > 20_000:
        _close_cache.clear()
    return result


def _times_listed(session: Session, key: str, title: str) -> int:
    """How many jobs with this exact title the employer listed in the last HISTORY_DAYS (index-only)."""
    since = datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)
    hint = "INDEXED BY ix_jobs_company_titles " if session.get_bind().dialect.name == "sqlite" else ""
    stmt = text(f"SELECT count(*) FROM jobs {hint}WHERE company_key = :k AND first_seen_at >= :since "
                "AND title = :t").bindparams(bindparam("since", type_=Job.first_seen_at.type))
    return session.scalar(stmt, {"k": key, "since": since, "t": title}) or 0


def freshness(session: Session, job: Job, now: datetime | None = None, detail: bool = True) -> dict:
    """{"verdict": "active" | "stale" | "unknown", "reasons": [...], "open_days", "usual_close_days",
    "times_listed"} for a job. "stale" needs evidence from our own history, never a guess from age alone: open
    STALE_OPEN_DAYS+ and STALE_FACTOR x longer than the employer's jobs usually stay open, or the same title
    listed RELISTED_MANY+ times in 6 months while this one has been open 30+ days."""
    now = now or datetime.now(timezone.utc)
    start = job.listed_at or job.first_seen_at
    open_days = max(0, (now - start).days) if start else None
    key = job.company_key or ""
    usual, closed = _days_to_close(session, key) if key else (None, 0)
    listed = _times_listed(session, key, job.title) if key and job.title else 0
    reasons, stale = [], False
    if open_days is not None:
        reasons.append(f"open {open_days} day{'s' if open_days != 1 else ''}")
    if usual is not None:
        reasons.append(f"this employer's jobs usually close in about {usual:.0f} days")
        if open_days is not None and open_days >= STALE_OPEN_DAYS and open_days >= STALE_FACTOR * max(usual, 1):
            stale = True
    if listed >= RELISTED_MANY:
        reasons.append(f"the same title was listed {listed} times in 6 months")
        if open_days is not None and open_days >= 30:
            stale = True
    if job.closed_at:
        verdict = "closed"
    elif stale:
        verdict = "stale"
    elif open_days is not None and (open_days <= 14 or (usual is not None and open_days <= 2 * max(usual, 7))):
        verdict = "active"
    else:
        verdict = "unknown"
    return {"verdict": verdict, "reasons": reasons, "open_days": open_days, "usual_close_days": usual,
            "closed_sample": closed, "times_listed": listed}
