"""The portal's health monitor: checks every part that can break, keeps the result, and emails the admin.

Run every 15 minutes on the server by a systemd timer (deploy/freshjobs-health.timer):

    python -m app.health             # check, save health.json next to the database, email on changes
    python -m app.health --print     # check and print only (no email, nothing saved)
    python -m app.health --portal    # also run scripts/check_portal.py now (otherwise once a day)

It runs as its own process, so it still reports when the backend is down. The admin dashboard shows the last
result (GET /api/admin/health), and anyone with SSH can read health.json.

Each check is "ok", "warn" or "fail". The admin gets an email when a check fails, when a warning has lasted
WARN_GRACE_MINUTES (a single slow poll or a platform's brief outage shouldn't wake anyone), again every
REMIND_HOURS while it lasts, and once more when everything is back to normal.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import text

from app.config import settings

WARN_GRACE_MINUTES = 60
# A failure must still be there on the next run (15 min later): a deploy or reboot restarts the backend for up to
# ~13 minutes, and that is no reason to email.
FAIL_GRACE_MINUTES = 10
REMIND_HOURS = 12
PORTAL_CHECK_HOURS = 24  # how often check_portal.py runs (it signs in and sends ~40 GET requests)

# A worker writes a heartbeat every 30 s even mid-poll; minutes without one means it died or hangs.
HEARTBEAT_FAIL_MINUTES = 5
# How long since a lane's last finished poll is too long (minutes): fast polls every 5, slow and bulk take longer.
POLL_AGE = {"fast": (25, 60), "hr": (25, 60), "slow": (120, 360), "workday": (120, 360), "bulk": (180, 480)}  # (warn, fail)
PACED_LANES = {"bulk"}  # lanes whose platforms set the pace: passes always end at their deadline
NEW_JOBS_HOURS = 3  # no new job found in this long means the pollers find nothing
PLATFORM_MIN_BOARDS = 20  # a platform with at least this many boards...
PLATFORM_FAILING_SHARE = 0.4  # ...failing this share at once is a platform-wide problem (outage, block, API change)
BACKUP_MAX_HOURS = 30
WAL_WARN_BYTES = 2 * 1024**3
MEMORY_WARN_MB = 800


@dataclass
class Check:
    name: str
    level: str  # ok | warn | fail | skip
    detail: str
    data: dict = field(default_factory=dict)


def data_dir() -> Path:
    from app.matching import _models_dir

    return Path(_models_dir()).parent


def health_file() -> Path:
    return data_dir() / "health.json"


def _db_path() -> Path | None:
    url = settings.database_url
    if url.startswith("sqlite:///") and ":memory:" not in url:
        return Path(url.removeprefix("sqlite:///"))
    return None


def _age_minutes(iso: str | None, now: datetime) -> float | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (now - t).total_seconds() / 60


def _fmt_minutes(m: float) -> str:
    if m < 90:
        return f"{m:.0f} min"
    if m < 48 * 60:
        return f"{m / 60:.1f} h"
    return f"{m / 1440:.1f} days"


# ---- the checks -------------------------------------------------------------------------------------------------

def check_api() -> Check:
    url = settings.health_api_url.rstrip("/") + "/api/status"
    try:
        t = time.monotonic()
        r = httpx.get(url, timeout=30)
        took = time.monotonic() - t
    except httpx.HTTPError as e:
        return Check("backend", "fail", f"the backend doesn't answer at {url}: {type(e).__name__}")
    if r.status_code != 200:
        return Check("backend", "fail", f"/api/status answered HTTP {r.status_code}")
    level = "warn" if took > 10 else "ok"
    return Check("backend", level, f"answers in {took:.1f} s", {"seconds": round(took, 2)})


def check_site() -> list[Check]:
    """The public address: Caddy, HTTPS, the built frontend, and the certificate's expiry."""
    base = settings.public_url.rstrip("/")
    if not base.startswith("https://"):
        return [Check("public site", "skip", f"PUBLIC_URL is {base} (not a public HTTPS address)")]
    out = []
    try:
        r = httpx.get(base + "/", timeout=30, follow_redirects=True)
        ok = r.status_code == 200 and "<div id=\"root\"" in r.text
        out.append(Check("public site", "ok" if ok else "fail",
                         "the page loads" if ok else f"the home page answered HTTP {r.status_code}"))
        r = httpx.get(base + "/api/status", timeout=30)
        if r.status_code != 200:
            out.append(Check("public API", "fail", f"{base}/api/status answered HTTP {r.status_code}"))
    except httpx.HTTPError as e:
        out.append(Check("public site", "fail", f"{base} doesn't load: {type(e).__name__}: {str(e)[:120]}"))
        return out
    host = base.split("//", 1)[1].split("/", 1)[0]
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=15) as sock, ctx.wrap_socket(sock, server_hostname=host) as s:
            expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(s.getpeercert()["notAfter"]), timezone.utc)
        days = (expires - datetime.now(timezone.utc)).days
        level = "fail" if days < 5 else "warn" if days < 14 else "ok"
        out.append(Check("HTTPS certificate", level, f"expires in {days} days (Caddy renews it by itself)",
                         {"days": days}))
    except (OSError, ssl.SSLError, KeyError, ValueError) as e:
        out.append(Check("HTTPS certificate", "warn", f"couldn't read it: {type(e).__name__}"))
    return out


def check_lanes(now: datetime) -> list[Check]:
    from app.lanes import LANES, lane_status

    if not settings.scheduler_enabled:
        return [Check("polling", "skip", "SCHEDULER_ENABLED is false here (no polling on this copy)")]
    out = []
    for lane in (*LANES, "discovery"):
        s = lane_status(lane)
        beat = _age_minutes(s.get("heartbeat"), now)
        if beat is None or beat > HEARTBEAT_FAIL_MINUTES:
            out.append(Check(f"{lane} worker", "fail",
                             "no status file" if beat is None else f"no heartbeat for {_fmt_minutes(beat)}: "
                             "the worker died or hangs"))
            continue
        if lane == "discovery":
            out.append(Check("discovery worker", "ok", "alive"))
            continue
        last = s.get("last") or {}
        done = _age_minutes(last.get("finished_at"), now)
        warn, fail = POLL_AGE[lane]
        if done is None:
            started = _age_minutes(s.get("started_at"), now) or 0
            level = "fail" if started > fail else "warn" if started > warn else "ok"
            out.append(Check(f"{lane} polls", level, f"no poll finished since the worker started "
                             f"{_fmt_minutes(started)} ago"))
            continue
        level = "fail" if done > fail else "warn" if done > warn else "ok"
        sources = last.get("sources") or 0
        cut = last.get("cut_short") or 0
        errors = last.get("errors") or 0
        detail = (f"last poll finished {_fmt_minutes(done)} ago: {sources:,} boards, {errors:,} errors, "
                  f"{last.get('new_jobs', 0):,} new jobs")
        if cut:
            detail += f", {cut:,} cut short"
        # The bulk lane's platforms (Workable, JazzHR, YC) answer only at a set pace, so a pass always reaches its
        # 30-minute deadline with boards left for the next one; that is how it works, not a lane falling behind
        # (2026-12-19: Workable boards that list jobs were last checked 2.4 h ago on average, inside their 4 h
        # interval, while each pass cut 100-390). "platform freshness" watches whether those boards stay fresh.
        if level == "ok" and sources and cut / sources > 0.3 and lane not in PACED_LANES:
            level, detail = "warn", detail + " (the lane can't keep up)"
        if level == "ok" and sources >= 100 and errors / sources > 0.2:
            level, detail = "warn", detail + " (many boards failing)"
        out.append(Check(f"{lane} polls", level, detail, {k: last.get(k) for k in
                                                          ("sources", "errors", "new_jobs", "cut_short")}))
    # The backend restarts a stuck worker by itself (lanes._supervise). Once is repaired; again within 12 hours
    # means the same thing keeps getting stuck, which needs a person.
    from app.lanes import recent_restarts

    restarts = recent_restarts(now)
    if restarts:
        per_lane: dict[str, int] = {}
        for e in restarts:
            per_lane[e["lane"]] = per_lane.get(e["lane"], 0) + 1
        repeat = {lane: k for lane, k in per_lane.items() if k >= 2}
        last = restarts[-1]
        detail = (f"stuck workers restarted in 12 h: " + ", ".join(f"{lane} {k}x" for lane, k in per_lane.items())
                  + f" (last: {last['lane']}, {last['why']})")
        out.append(Check("self-repair", "warn" if repeat else "ok",
                         detail + (" - the same lane keeps getting stuck" if repeat else ""), {"restarts": restarts}))
    return out


def check_new_jobs(session, now: datetime) -> Check:
    if not settings.scheduler_enabled:
        return Check("new jobs", "skip", "no polling on this copy")
    since = (now - timedelta(hours=NEW_JOBS_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    n = session.execute(text("SELECT count(*) FROM jobs WHERE first_seen_at >= :s AND baseline = 0"),
                        {"s": since}).scalar() or 0
    day = session.execute(text("SELECT count(*) FROM jobs WHERE first_seen_at >= :s AND baseline = 0"),
                          {"s": (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")}).scalar() or 0
    level = "fail" if n == 0 else "ok"
    return Check("new jobs", level, f"{n:,} found in the last {NEW_JOBS_HOURS} h, {day:,} in 24 h",
                 {"last_3h": n, "last_24h": day})


def check_platforms(session) -> list[Check]:
    rows = session.execute(text(
        "SELECT ats, count(*), sum(CASE WHEN last_status LIKE 'error%' THEN 1 ELSE 0 END) "
        "FROM companies WHERE enabled = 1 GROUP BY ats")).all()
    total = sum(r[1] for r in rows)
    failing = sum(r[2] or 0 for r in rows)
    out = []
    bad = sorted(((ats, n, f or 0) for ats, n, f in rows
                  if n >= PLATFORM_MIN_BOARDS and (f or 0) / n >= PLATFORM_FAILING_SHARE),
                 key=lambda r: -r[2])
    if bad:
        out.append(Check("job platforms", "warn", "most boards failing on: " + ", ".join(
            f"{ats} ({f:,} of {n:,})" for ats, n, f in bad), {"platforms": [list(b) for b in bad]}))
    else:
        out.append(Check("job platforms", "ok", f"{failing:,} of {total:,} boards failing (none platform-wide)",
                         {"failing": failing, "boards": total}))
    return out


FRESHNESS_WARN_HOURS = 6  # a platform's typical board not checked successfully in this long
VOLUME_WEEKS = 4  # baseline: the same hours of the same weekday in the previous weeks
VOLUME_HOURS = 6


def check_platform_freshness(session, now: datetime) -> Check:
    """Per platform, how long ago its median board was last checked successfully (data observability's freshness):
    a platform whose boards all stopped answering, or a lane that skips them, shows here first."""
    rows = session.execute(text(
        "SELECT ats, last_ok_at FROM companies WHERE enabled = 1 AND last_ok_at IS NOT NULL")).all()
    ages: dict[str, list[float]] = {}
    for ats, ok in rows:
        if (age := _age_minutes(str(ok).replace(" ", "T"), now)) is not None:
            ages.setdefault(ats, []).append(age / 60)
    stale = []
    for ats, values in ages.items():
        values.sort()
        median = values[len(values) // 2]
        # Rate-limited and slow platforms check less often by design.
        limit = FRESHNESS_WARN_HOURS * (2 if ats in ("workable", "jazzhr", "yc", "jsearch", "adzuna") else 1)
        if len(values) >= 5 and median > limit:
            stale.append(f"{ats} ({median:.0f} h)")
    if stale:
        return Check("platform freshness", "warn", "boards not checked for hours on: " + ", ".join(stale),
                     {"platforms": [x.split(" (")[0] for x in stale]})
    return Check("platform freshness", "ok", f"every platform's boards checked within {FRESHNESS_WARN_HOURS} h")


def check_volume(session, now: datetime) -> Check:
    """New jobs in the last VOLUME_HOURS against the same hours on the same weekday of the previous weeks: a
    platform-wide outage or a broken adapter shows as a drop long before anyone misses the jobs."""
    def count(end: datetime) -> int:
        start = end - timedelta(hours=VOLUME_HOURS)
        return session.execute(text("SELECT count(*) FROM jobs WHERE first_seen_at >= :a AND first_seen_at < :b "
                                    "AND baseline = 0"), {"a": start.strftime("%Y-%m-%d %H:%M:%S"),
                                                          "b": end.strftime("%Y-%m-%d %H:%M:%S")}).scalar() or 0
    now_n = count(now)
    past = [count(now - timedelta(weeks=w)) for w in range(1, VOLUME_WEEKS + 1)]
    past = [p for p in past if p > 0]
    if len(past) < 2:
        return Check("new-job volume", "ok", f"{now_n:,} new jobs in {VOLUME_HOURS} h (not enough history to compare)")
    typical = sorted(past)[len(past) // 2]
    detail = f"{now_n:,} new jobs in the last {VOLUME_HOURS} h; usually {typical:,} at this hour on this weekday"
    level = "warn" if typical >= 100 and now_n < typical * 0.4 else "ok"
    return Check("new-job volume", level, detail + (" (a big drop)" if level == "warn" else ""),
                 {"now": now_n, "typical": typical})


def check_disk(now: datetime) -> list[Check]:
    out = []
    db = _db_path()
    if not db or not db.exists():
        return [Check("disk", "skip", "not a SQLite file database")]
    usage = shutil.disk_usage(db.parent)
    free_gb = usage.free / 1024**3
    db_gb = db.stat().st_size / 1024**3
    # The nightly backup writes an uncompressed copy first, then a gzip of about a quarter of it.
    need_gb = db_gb * 1.3 + 3
    level = "fail" if free_gb < 5 else "warn" if free_gb < need_gb else "ok"
    detail = f"{free_gb:.0f} GB free; the database is {db_gb:.1f} GB"
    if level != "ok":
        detail += f" (a nightly backup needs about {need_gb:.0f} GB free)"
    out.append(Check("disk", level, detail, {"free_gb": round(free_gb, 1), "db_gb": round(db_gb, 1)}))
    wal = db.with_name(db.name + "-wal")
    if wal.exists() and wal.stat().st_size > WAL_WARN_BYTES:
        out.append(Check("database log (WAL)", "warn", f"{wal.stat().st_size / 1024**3:.1f} GB: checkpoints "
                         "aren't keeping up, which slows every read"))
    backups = sorted((db.parent / "backups").glob("jobs-*.db.gz"), key=lambda p: p.stat().st_mtime)
    if (db.parent / "backups").exists():
        if not backups:
            out.append(Check("backups", "fail", "no backup found"))
        else:
            age_h = (now.timestamp() - backups[-1].stat().st_mtime) / 3600
            level = "fail" if age_h > BACKUP_MAX_HOURS else "ok"
            out.append(Check("backups", level, f"newest {backups[-1].name}, {age_h:.0f} h old "
                             f"({backups[-1].stat().st_size / 1024**3:.1f} GB); {len(backups)} kept"))
        out.append(check_offsite(db.parent, now))
        out.append(check_packages(db.parent, now))
    return out


def check_offsite(data, now: datetime) -> Check:
    """The nightly backup's copy in Cloud Storage (deploy/freshjobs-backup.sh writes backups/offsite.json). Until a
    bucket is set up it only says so: both copies above sit on the server's own disk."""
    if not (data / "backup-bucket").exists():
        return Check("off-site backup", "ok", "not set up yet: every backup is on the server's own disk")
    try:
        info = json.loads((data / "backups" / "offsite.json").read_text())
    except (OSError, ValueError):
        return Check("off-site backup", "warn", "set up, but no upload recorded yet (the nightly backup runs at 09:15 UTC)")
    age_h = (now.timestamp() - info.get("at", 0)) / 3600
    if not info.get("ok"):
        return Check("off-site backup", "warn", f"the last upload failed {age_h:.0f} h ago: {info.get('error', '')[:200]}")
    level = "warn" if age_h > BACKUP_MAX_HOURS else "ok"
    return Check("off-site backup", level, f"{info.get('file')} uploaded {age_h:.0f} h ago "
                 f"({info.get('bytes', 0) / 1024**3:.1f} GB in {info.get('seconds', 0)} s)")


AUDIT_MAX_DAYS = 9  # the audit runs every Monday


def check_packages(data, now: datetime) -> Check:
    """The weekly pip-audit of the backend's installed packages (deploy/freshjobs-audit.sh writes pip-audit.json)."""
    path = data / "pip-audit.json"
    err = data / "pip-audit.err"
    if err.exists():
        return Check("package audit", "warn", err.read_text()[:200].strip())
    if not path.exists():
        return Check("package audit", "ok", "not run yet (every Monday 08:00 UTC)")
    age_d = (now.timestamp() - path.stat().st_mtime) / 86400
    try:
        deps = json.loads(path.read_text()).get("dependencies", [])
    except (OSError, ValueError):
        return Check("package audit", "warn", "the last report didn't read")
    bad = [d for d in deps if d.get("vulns")]
    # A flaw with no fixed release yet can't be acted on, so it is noted without a warning (and without an email
    # every 12 hours: pillow's CVE-2026-137940, 2026-12-28 to 2027-01); it warns once a fix is published.
    fixable = [d for d in bad if any(v.get("fix_versions") for v in d["vulns"])]
    if bad and not fixable and age_d <= AUDIT_MAX_DAYS:
        names = "; ".join(f"{d['name']} {d.get('version', '')}: " + ", ".join(v.get("id", "?") for v in d["vulns"])
                          for d in bad[:8])
        return Check("package audit", "ok", f"{len(deps)} packages; known flaws with no fix released yet: {names}",
                     {"vulnerable": 0, "unfixed": len(bad)})
    if bad:
        names = "; ".join(
            f"{d['name']} {d.get('version', '')}: " + ", ".join(
                v.get("id", "?") + (f" (fixed in {', '.join(v['fix_versions'])})" if v.get("fix_versions") else "")
                for v in d["vulns"])
            for d in bad[:8])
        return Check("package audit", "warn", f"{len(bad)} installed packages have known vulnerabilities: {names}",
                     {"vulnerable": len(bad)})
    if age_d > AUDIT_MAX_DAYS:
        return Check("package audit", "warn", f"the last audit is {age_d:.0f} days old")
    return Check("package audit", "ok", f"{len(deps)} packages, no known vulnerabilities ({age_d:.0f} days ago)",
                 {"vulnerable": 0})


def check_memory() -> Check:
    try:
        info = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    except OSError:
        return Check("memory", "skip", "no /proc/meminfo here")
    avail = int(info["MemAvailable"].split()[0]) // 1024
    total = int(info["MemTotal"].split()[0]) // 1024
    level = "warn" if avail < MEMORY_WARN_MB else "ok"
    return Check("memory", level, f"{avail:,} MB of {total:,} MB available", {"available_mb": avail})


def check_email(session, now: datetime) -> Check:
    from app.notify.email import email_mode

    mode = email_mode()
    if mode != "on":
        level = "warn" if settings.public_url.startswith("https://") else "skip"
        return Check("email", level, f"email is {mode} (nothing reaches a real inbox)")
    since = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    rows = dict(session.execute(text(
        "SELECT kind, count(*) FROM activity WHERE kind IN ('email_sent', 'email_failed') AND at >= :s GROUP BY kind"),
        {"s": since}).all())
    sent, failed = rows.get("email_sent", 0), rows.get("email_failed", 0)
    limit = settings.email_daily_limit
    level = "ok"
    detail = f"{sent} sent and {failed} failed in 24 h"
    if failed >= 3 and failed > sent * 0.2:
        level = "warn"
        last = session.execute(text("SELECT detail FROM activity WHERE kind = 'email_failed' ORDER BY id DESC LIMIT 1")
                               ).scalar()
        detail += f"; last failure: {(last or '')[:160]}"
    if limit and sent >= limit * 0.8:
        level = "warn"
        detail += f" (the daily limit is {limit})"
    return Check("email", level, detail, {"sent": sent, "failed": failed})


_JUNK_TITLE = re.compile(r"&[a-z]{2,8};|&#\d+;|<[a-z/][^>]*>|\{\{|\bundefined\b|\bnull\b|^\W*$", re.I)


FEED_SAMPLE = 2000  # the newest visible jobs the content checks read
FLOOD_SHARE = 0.08  # one employer with more than this share of the newest jobs, mostly copies, is flooding the feed
FLOOD_DISTINCT_TITLES = 0.5  # "mostly copies": fewer different titles than half its jobs
FLOOD_MAX_SHARE = 0.3  # past this share it's a flood even with all different titles
FOREIGN_ALLOWED = 3  # jobs abroad in the US feed (the location rules missed a format)
DUPLICATES_ALLOWED = 5  # one posting shown twice (from two sources)
SLUG_NAME_SHARE = 0.15  # employers shown by a board's code name ("Tjx", "Acadiahealthcare")
BLAST_SAMPLE_COPIES = 5  # an employer with this many same-title jobs among the newest is checked for blasting
BLAST_FEED_MIN = 20  # copies of one employer's blasted postings among the newest US jobs that warn
CODE_NAME_MIN = 14  # a one-word board name this long that is just its slug ("Sanmaremployeeopenings") is a code name
COPY_BOARD_PAIRS = 3  # two boards under different employers sharing this many (title, place) among the newest jobs
REOPEN_HOURS = 24
REOPEN_TOTAL_WARN = 3000  # jobs reopened in REOPEN_HOURS (closed by a scan, then listed again): scans missing jobs
REOPEN_BOARD_WARN = 300  # ...or this many on one board


def _feed_sample(session) -> list:
    """The newest jobs the US feed shows, as people see them."""
    return session.execute(text(
        "SELECT j.id, j.title, j.url, j.location, j.remote, j.company_key, j.company_name, j.company_id, "
        "c.name, c.slug, c.ats, j.baseline, j.listing_flag, j.employer_kind FROM jobs j INDEXED BY ix_jobs_by_found_v2 JOIN companies c ON c.id = j.company_id "
        "WHERE j.closed_at IS NULL AND j.is_repost = 0 AND j.us_eligible = 1 AND j.it_role IS NOT 'other' "
        "ORDER BY j.first_seen_at DESC LIMIT :n"), {"n": FEED_SAMPLE}).all()


AI_LOW = 5  # requests left on the best model below which people's AI features (Ask, tailoring...) answer "busy"


def check_ai_quota(now: datetime) -> Check:
    """Groq's free daily requests (app/ai_budget.py): background jobs leave a reserve for people; warn when even
    the best model is nearly out, since Ask, resume tailoring and outreach drafts then fail."""
    from app import ai_budget

    if not settings.groq_api_key:
        return Check("AI quota", "skip", "no Groq key")
    st = ai_budget.status(now)
    if not st:
        return Check("AI quota", "ok", "no Groq call recorded yet")
    parts = [f"{m.split('/')[-1]} {v['left']}/{v['limit']} left (reserve {v['reserve']}; today "
             + (", ".join(f"{k} {n}" for k, n in v["today"].items()) or "none") + ")" for m, v in st.items()]
    best = max((v["left"] or 0) for v in st.values())
    level = "warn" if best < AI_LOW else "ok"
    return Check("AI quota", level, ("people's AI features are nearly out of free requests: " if level == "warn" else "")
                 + "; ".join(parts), st)


def check_feed_content(session) -> list[Check]:
    """What people actually see, read the way a person would: the newest jobs in the US feed.

    Code tests use made-up jobs and the portal check only proves the pages answer; these catch bad data:
    junk titles, places abroad in the US feed, one posting shown twice, one source flooding the feed, one
    employer's posting copied across many places (location blasting), and employers shown by a board's code name.
    """
    from app.pipeline.dedupe import same_posting
    from app.pipeline.filters import is_us_location
    from app.pipeline.harvest import name_from_slug
    from app.pipeline.normalize import fix_mojibake, normalize_title

    rows = _feed_sample(session)
    _MULTI_EMPLOYER = _multi_employer()
    if not rows:
        return [Check("feed content", "warn", "the US feed is empty")]
    n = len(rows)
    out = []

    junk = [(r.id, r.title) for r in rows if not r.title or _JUNK_TITLE.search(r.title) or fix_mojibake(r.title) != r.title
            or not (r.url or "").startswith("http")]
    out.append(Check("feed titles", "warn" if len(junk) > 5 else "ok",
                     f"{len(junk)} of the newest {n} jobs have junk titles or no link"
                     + (f", e.g. {junk[0][1]!r} (job {junk[0][0]})" if junk else ""), {"examples": junk[:10]}))

    abroad = [(r.id, r.location) for r in rows if r.location and not is_us_location(r.location, bool(r.remote))]
    out.append(Check("US-only feed", "warn" if len(abroad) > FOREIGN_ALLOWED else "ok",
                     f"{len(abroad)} of the newest {n} US jobs are abroad by today's rules"
                     + (f", e.g. {abroad[0][1]!r} (job {abroad[0][0]})" if abroad else ""), {"examples": abroad[:10]}))

    groups: dict[tuple, list] = {}
    for r in rows:
        if r.company_key:
            groups.setdefault((r.company_key, normalize_title(r.title or "")), []).append(r)
    dups = []
    for group in groups.values():
        for i, a in enumerate(group):
            if any(b.company_id != a.company_id and same_posting(a.url, a.location, b.url, b.location) for b in group[:i]):
                dups.append((a.id, a.title, a.company_name))
    out.append(Check("duplicates", "warn" if len(dups) > DUPLICATES_ALLOWED else "ok",
                     f"{len(dups)} of the newest {n} jobs are shown twice (from two sources)"
                     + (f", e.g. {dups[0][1]!r} at {dups[0][2]} (job {dups[0][0]})" if dups else ""),
                     {"examples": dups[:10]}))

    out.append(_copy_boards(rows, normalize_title))

    # Per employer: a single-employer board counts as itself, and a multi-employer source (JazzHR, Workable,
    # SimplifyJobs...) counts per employer it lists. Counting per source exempted those sources entirely and named
    # the flood after whichever employer came first: on 2026-11-17 JazzHR's daily batch (1,331 of the newest 2,000
    # jobs, thousands of employers) showed as "Mobomo, LLC has 67%", marked ok, while Mobomo had 2 jobs.
    # Only jobs found as new: a board's first scan lists everything it already had (Join Parachute, a plasma-center
    # chain added 2026-11-19: 492 jobs in 77 towns at once, all baseline), which isn't the employer flooding the feed.
    per_employer: dict[tuple, list] = {}
    for r in (r for r in rows if not getattr(r, "baseline", False)):
        key = (("employer", r.company_key or (r.company_name or "").lower()) if r.ats in _MULTI_EMPLOYER
               else ("board", r.company_id))
        per_employer.setdefault(key, []).append(r)
    if not per_employer:
        out.append(Check("one source flooding", "ok", f"none of the newest {n} jobs is new (first scans only)"))
    else:
        top_key, top_rows = max(per_employer.items(), key=lambda kv: len(kv[1]))
        top, first = len(top_rows), top_rows[0]
        top_name = first.company_name or first.name
        via = f" (via {first.name})" if top_key[0] == "employer" else ""
        # A flood is one employer's copies: AO Garcia Agency's 3,156 jobs were 156 roles blasted across towns
        # (2026-11-15). A big employer posting many different jobs isn't: Allied Universal's 303 new jobs in one
        # check had 290 titles (2026-11-18). Past FLOOD_MAX_SHARE it warns whatever the titles.
        titles = len({normalize_title(r.title or "") for r in top_rows})
        copies = titles / top < FLOOD_DISTINCT_TITLES
        flood = n >= 200 and (top / n > FLOOD_MAX_SHARE or (top / n > FLOOD_SHARE and copies))
        out.append(Check("one source flooding", "warn" if flood else "ok",
                         f"the busiest employer, {top_name}{via}, has {top} of the newest {n} jobs ({top / n:.0%}, "
                         f"{titles} different titles)",
                         {"source": first.company_id, "employer": top_name}))

    out.append(check_blasting(session, rows))
    out.append(check_salaries(session, rows))

    # Boards still named after their slug that source_names hasn't asked for a real name yet ("Viatris" may be the
    # real name: once asked, a board counts as named either way).
    # A long one-word name that is just the slug is a code name even after asking ("Sanmaremployeeopenings",
    # "Corporatecareers Aus" is two words and stays with the asked rule): the audit of 2026-12-13 found 33 such boards.
    asked = {k for (k,) in session.execute(text("SELECT company_key FROM probe_cache WHERE company_key LIKE 'name:%'"))}
    slug_named = [r for r in rows if r.ats not in _MULTI_EMPLOYER and r.company_name == r.name == name_from_slug(r.slug)
                  and (f"name:{r.company_id}" not in asked or _code_name(r.name))]
    share = len(slug_named) / n
    out.append(Check("employer names", "warn" if n >= 200 and share > SLUG_NAME_SHARE else "ok",
                     f"{len(slug_named)} of the newest {n} jobs show the employer by a board's code name ({share:.0%})"
                     + (f", e.g. {slug_named[0].name!r}" if slug_named else "")))
    return out


def _code_name(name: str) -> bool:
    return bool(name) and " " not in name.strip() and len(name) >= CODE_NAME_MIN and name[1:].islower()


def _copy_boards(rows, normalize_title) -> Check:
    """One employer's jobs tracked twice under different names (dedupe matches by employer name, so neither copy is
    hidden): two single-employer boards whose newest jobs share the same title in the same place again and again.
    The audit of 2026-12-13 found Goldman Sachs, Urban Outfitters, Extreme Networks and Allied Universal this way;
    the duplicates check (same employer only) couldn't see them."""
    multi = _multi_employer()
    by_posting: dict[tuple, set] = {}
    names: dict[int, str] = {}
    agency: dict[int, bool] = {}
    for r in rows:
        if r.ats in multi or not r.location:
            continue
        names[r.company_id] = r.company_name or r.name
        agency[r.company_id] = agency.get(r.company_id, True) and getattr(r, "employer_kind", None) in ("staffing", "consultancy")
        by_posting.setdefault((normalize_title(r.title or ""), r.location.strip().lower()), set()).add(
            (r.company_id, r.company_key))
    pairs: dict[tuple, int] = {}
    for boards in by_posting.values():
        boards = sorted(boards)
        for i, (a, ka) in enumerate(boards):
            for b, kb in boards[i + 1:]:
                # Two staffing agencies posting the same client's job is how agencies work, not one employer under
                # two names (Phoenix Business and Tekfortune on JobDiva, 2026-12-18); both are hidden by default.
                if ka != kb and not (agency.get(a) and agency.get(b)):
                    pairs[(a, b)] = pairs.get((a, b), 0) + 1
    copies = sorted(((n, a, b) for (a, b), n in pairs.items() if n >= COPY_BOARD_PAIRS), reverse=True)
    if not copies:
        return Check("copy boards", "ok", f"no two employers share {COPY_BOARD_PAIRS}+ of the same postings among "
                                          f"the newest {len(rows)} jobs")
    shown = [f"{names[a]} (board {a}) and {names[b]} (board {b}): {n}" for n, a, b in copies[:3]]
    return Check("copy boards", "warn", "boards that look like one employer under two names, same title and place: "
                 + "; ".join(shown), {"pairs": [[a, b, n] for n, a, b in copies[:10]]})


def _event_id_at(session, when: datetime) -> int:
    """The first job_events id at or after `when` (ids grow with time): a binary search by id, ~20 lookups."""
    lo = 1
    hi = session.execute(text("SELECT coalesce(max(id), 0) + 1 FROM job_events")).scalar()
    target = when.replace(tzinfo=None).isoformat(sep=" ")
    while lo < hi:
        mid = (lo + hi) // 2
        at = session.execute(text("SELECT at FROM job_events WHERE id >= :i ORDER BY id LIMIT 1"), {"i": mid}).scalar()
        if at is None or str(at) >= target:
            hi = mid
        else:
            lo = mid + 1
    return lo


def check_reopens(session, now: datetime) -> Check:
    """Jobs a scan closed and a later scan listed again. A few are normal (a job re-posted); thousands mean scans
    that miss jobs: a listing cap read in no fixed order (Allied Universal's iCIMS portal, 5,424 in a day) or
    full scans that stop early (Wipro's SuccessFactors site, 2,663), found by hand on 2026-12-13 (136,750 reopens
    in 11 days). The reopens are counted index-only (ix_job_events_kind_job); only they are joined to boards."""
    start = _event_id_at(session, now - timedelta(hours=REOPEN_HOURS))
    rows = session.execute(text(
        "SELECT c.id, c.name, c.ats, count(*) FROM job_events e INDEXED BY ix_job_events_kind_job "
        "JOIN jobs j ON j.id = e.job_id JOIN companies c ON c.id = j.company_id "
        "WHERE e.kind = 'reopened' AND e.id >= :start GROUP BY c.id ORDER BY 4 DESC"), {"start": start}).all()
    total = sum(r[3] for r in rows)
    top = [f"{r[1]} ({r[2]}, board {r[0]}): {r[3]:,}" for r in rows[:3]]
    bad = total >= REOPEN_TOTAL_WARN or (rows and rows[0][3] >= REOPEN_BOARD_WARN)
    return Check("reopened jobs", "warn" if bad else "ok",
                 f"{total:,} jobs reopened in {REOPEN_HOURS} h" + (", most on " + "; ".join(top) if top else "")
                 + (" (scans missing jobs: closed, then listed again)" if bad else ""),
                 {"total": total, "boards": [[r[0], r[1], r[3]] for r in rows[:10]]})


COPY_STEP_MAX_HOURS = 48


def check_copy_board_step(session, now: datetime) -> Check:
    """The nightly search for boards tracked twice (pipeline/copy_boards): its last summary, and a warning when it
    hasn't run for two nights (the hourly upkeep stopped, or the step keeps failing)."""
    from app.models import ProbeCache
    from app.pipeline.copy_boards import LAST

    row = session.get(ProbeCache, LAST)
    if row is None:
        return Check("same-board copies", "skip", "the nightly search hasn't run yet")
    hours = (now - row.probed_at).total_seconds() / 3600
    late = hours > COPY_STEP_MAX_HOURS
    return Check("same-board copies", "warn" if late else "ok",
                 (f"the nightly search last ran {hours:.0f} h ago: " if late else "last night: ") + (row.found or ""),
                 {"hours": round(hours, 1)})


def check_nightly_ai_boards(session, now: datetime) -> Check:
    """The nightly store-board and AI staffing reviews (pipeline/store_boards, staffing_review): last summaries."""
    from app.models import ProbeCache
    from app.pipeline.staffing_review import LAST

    parts = []
    staffing = session.get(ProbeCache, LAST)
    if staffing is not None:
        parts.append(f"staffing review {(now - staffing.probed_at).total_seconds() / 3600:.0f} h ago: {staffing.found}")
    stores = session.execute(text("SELECT found FROM probe_cache WHERE company_key >= 'stores-run:' "
                                  "AND company_key < 'stores-run;' ORDER BY company_key DESC LIMIT 1")).scalar()
    if stores:
        parts.append(f"store boards: {stores}")
    if not parts:
        return Check("board AI reviews", "skip", "not run yet")
    return Check("board AI reviews", "ok", "; ".join(parts))


FEED_AUDIT_MAX_HOURS = 48  # the nightly AI feed audit not run for two nights: the upkeep or Groq stopped it


def check_feed_audit(session, now: datetime) -> Check:
    """The nightly AI read of the newest feed jobs (pipeline/feed_audit): warns when more than its WARN_SHARE were
    plainly not IT or not in the US, naming them, so the rule that let them in gets fixed within a day."""
    import json as _json
    from app.models import ProbeCache
    from app.pipeline.feed_audit import LAST, WARN_SHARE

    row = session.get(ProbeCache, LAST)
    if row is None:
        return Check("feed audit (AI)", "skip", "not run yet")
    hours = (now - row.probed_at).total_seconds() / 3600
    try:
        r = _json.loads(row.found or "{}")
    except ValueError:
        return Check("feed audit (AI)", "skip", "no readable summary")
    read, flagged = r.get("read", 0), r.get("flagged", 0)
    detail = f"{hours:.0f} h ago: {flagged} of the newest {read} feed jobs look not IT ({r.get('not_it', 0)}) or " \
             f"not in the US ({r.get('not_us', 0)})"
    if read and flagged / read > WARN_SHARE:
        ex = "; ".join(f"{e['why']}: {e['title']} | {e['company']} | {e['location']} (job {e['id']})"
                       for e in r.get("examples", [])[:6])
        return Check("feed audit (AI)", "warn", f"{detail}, e.g. {ex}", r)
    if hours > FEED_AUDIT_MAX_HOURS:
        return Check("feed audit (AI)", "warn", f"the nightly feed audit last ran {hours:.0f} h ago", r)
    return Check("feed audit (AI)", "ok", detail, r)


def check_board_review(session, now: datetime) -> Check:
    """New boards checked by rule after their first scan (pipeline/board_review): what it last switched off."""
    from app.models import ProbeCache
    from app.pipeline.board_review import LAST

    row = session.get(ProbeCache, LAST)
    if row is None:
        return Check("new-board review", "skip", "no new board reviewed yet")
    hours = (now - row.probed_at).total_seconds() / 3600
    return Check("new-board review", "ok", f"{hours:.0f} h ago: {row.found or ''}", {"hours": round(hours, 1)})


def check_blasting(session, rows) -> Check:
    """Location blasting among the newest US jobs: one employer's posting copied word for word across many places
    (pipeline/blasting, by description hash; the flooding check above goes by titles and share). AO Garcia Agency
    (2026-11-15) and Syms Strategic Group (2026-12-03) were found by hand. Employers with BLAST_SAMPLE_COPIES
    same-title jobs in the sample are checked over all their open jobs (index-only, then those copies' descriptions);
    one with BLAST_FEED_MIN copies in the sample warns. The upkeep flags the copies ("Same ad in many cities");
    poller.BLOCKED_EMPLOYERS blocks an employer for good."""
    from collections import Counter, defaultdict

    from app.pipeline import blasting

    n = len(rows)
    titles: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        if r.company_key:
            titles[r.company_key][blasting.title_key(r.title or "")] += 1
    keys = sorted(k for k, c in titles.items() if max(c.values()) >= BLAST_SAMPLE_COPIES)
    blasts = blasting.find_blasts(session, keys) if keys else []
    copies = {j: b for b in blasts for j in b.job_ids}
    # Copies already flagged "blast" carry the amber "Same ad in many cities" badge and More can hide them: the
    # rule did its job, so they don't warn every 12 hours (Geeks On Site, 2026-12-14). Only unflagged copies do.
    badged = Counter(r.company_key for r in rows if r.id in copies and r.listing_flag == "blast")
    in_feed = Counter(r.company_key for r in rows if r.id in copies and r.listing_flag != "blast")
    if not in_feed:
        note = (f"; {sum(badged.values())} badged copies of {len(badged)} employer(s) (\"Same ad in many cities\")"
                if badged else "")
        return Check("location blasting", "ok", f"no employer lists one posting in many places among the newest {n} jobs{note}")
    key, k = in_feed.most_common(1)[0]
    mine = [b for b in blasts if b.company_key == key]
    big = max(mine, key=lambda b: len(b.job_ids))
    name = big.company_name or key
    return Check("location blasting", "warn" if k >= BLAST_FEED_MIN else "ok",
                 f"{name} lists the same posting in many places: {k} of the newest {n} US jobs are copies "
                 f"({len(mine)} postings, e.g. {big.title!r} {len(big.job_ids)} times in {big.places} places; "
                 f"{big.reason})", {"employer": name, "company_key": key, "copies_in_feed": k,
                                     "postings": len(mine), "copies": sum(len(b.job_ids) for b in mine)})


SALARY_MIN_WITH_PAY = 100  # jobs with pay text in the sample before the overall share means anything
SALARY_BAD_SHARE = 0.05  # of the jobs with pay text, this share implausible warns
SALARY_PLATFORM_MIN = 20  # a platform with this many jobs with pay text in the sample...
SALARY_PLATFORM_BAD_SHARE = 0.5  # ...and this share of them implausible: that platform's text is read wrong


def check_salaries(session, rows) -> Check:
    """Salary sanity over the newest US jobs. Jobs carry no structured salary (no adapter saves one), so this reads
    the pay written in their descriptions (pipeline/pay: "$120,000 - $150,000 per year", "$45/hr"), normalized to a
    year, and counts what can't be right: low above high, an hourly figure the size of a salary or the reverse, a
    year's pay under $10k or over $2M. Employers' own typos ("$141,000-$208,00") are a steady ~0.5%; a platform whose
    pay is mostly implausible means its descriptions are converted wrong (numbers merged or cut when HTML is turned
    into text), which garbles what people read."""
    from app.pipeline.pay import pay_problem

    ids = [r.id for r in rows]
    ats = {r.id: r.ats for r in rows}
    descriptions: dict[int, str] = {}
    for i in range(0, len(ids), 500):  # by id, in batches: only the sample's own rows
        batch = ids[i:i + 500]
        marks = ",".join(f":i{k}" for k in range(len(batch)))
        descriptions.update(session.execute(text(f"SELECT job_id, description FROM job_texts WHERE job_id IN ({marks})"),
                                            {f"i{k}": v for k, v in enumerate(batch)}).all())
    with_pay: dict[str, int] = {}
    bad: dict[str, list] = {}
    for jid in ids:
        found, problem = pay_problem(descriptions.get(jid))
        if not found:
            continue
        with_pay[ats[jid]] = with_pay.get(ats[jid], 0) + 1
        if problem:
            bad.setdefault(ats[jid], []).append((jid, found[0].text.strip(), problem))
    n_pay, n_bad = sum(with_pay.values()), sum(len(v) for v in bad.values())
    examples = [e for v in bad.values() for e in v][:10]
    platforms = sorted(((p, len(v), with_pay[p]) for p, v in bad.items()
                        if with_pay[p] >= SALARY_PLATFORM_MIN and len(v) / with_pay[p] >= SALARY_PLATFORM_BAD_SHARE),
                       key=lambda t: -t[1])
    detail = (f"{n_pay} of the newest {len(rows)} US jobs state pay in the description (no structured salary is "
              f"saved); {n_bad} of them implausible")
    if examples:
        detail += f", e.g. {examples[0][1]!r} ({examples[0][2]}, job {examples[0][0]})"
    level = "ok"
    if platforms:
        level = "warn"
        detail += "; mostly implausible on: " + ", ".join(f"{p} ({b} of {w})" for p, b, w in platforms)
    elif n_pay >= SALARY_MIN_WITH_PAY and n_bad / n_pay > SALARY_BAD_SHARE:
        level = "warn"
        detail += f" ({n_bad / n_pay:.0%}; worst: " + ", ".join(
            f"{p} {len(v)}" for p, v in sorted(bad.items(), key=lambda kv: -len(kv[1]))[:3]) + ")"
    return Check("salary sanity", level, detail, {"with_pay": n_pay, "implausible": n_bad, "examples": examples,
                                                  "platforms": [list(p) for p in platforms]})


DRIFT_RECENT_HOURS = 24  # new jobs found in this long...
DRIFT_BASELINE_DAYS = 7  # ...against the same platform's new jobs in the days before
DRIFT_SAMPLE = 6000  # at most this many jobs read per window (evenly spread over its ids)
DRIFT_MIN_JOBS = 40  # a platform needs this many new jobs in both windows
DRIFT_MIN_BASELINE = 0.6  # a field this platform usually fills on this share of its new jobs...
DRIFT_DROP = 0.5  # ...now filled on under this fraction of that share: its adapter stopped reading it
# What each derived field means for a job. A non-IT job's description is dropped on purpose once read
# (poller.drop_description_if_not_it: described 1 -> NULL), so a job came with one unless described is 0.
DRIFT_FIELDS = {"described": "a description", "place": "a parsed place", "posted": "the source's posting date",
                "it_role": "an IT-role label", "pay": "stated pay"}  # pay: Ashby/Greenhouse/Lever fields, or text


CATCH_UP_DAYS = 1


def _drift_window(session, start: datetime, end: datetime) -> dict[str, dict[str, int]]:
    """Per platform: how many jobs, and how many of them have each of DRIFT_FIELDS, over open new jobs (not a board's first
    scan, not labelled non-IT) found between start and end. Ids come index-only from ix_jobs_by_found_v2; then at most DRIFT_SAMPLE rows,
    evenly spread, are read by id in batches, and their places index-only from ix_job_locations_job_place."""
    ids = [i for (i,) in session.execute(text(
        "SELECT id FROM jobs INDEXED BY ix_jobs_by_found_v2 WHERE closed_at IS NULL AND is_repost = 0 "
        "AND first_seen_at >= :a AND first_seen_at < :b AND it_role IS NOT 'other'"),  # it_role is in the index
        {"a": start.strftime("%Y-%m-%d %H:%M:%S"), "b": end.strftime("%Y-%m-%d %H:%M:%S")})]
    if len(ids) > DRIFT_SAMPLE:
        step = len(ids) / DRIFT_SAMPLE
        ids = [ids[int(k * step)] for k in range(DRIFT_SAMPLE)]
    out: dict[str, dict[str, list[int]]] = {}
    for i in range(0, len(ids), 500):
        batch = ids[i:i + 500]
        marks = ",".join(f":i{k}" for k in range(len(batch)))
        params = {f"i{k}": v for k, v in enumerate(batch)}
        rows = session.execute(text(
            "SELECT j.id, c.ats, j.described, j.posted_at, j.it_role, j.baseline, j.pay_year, "
            "julianday(j.first_seen_at) - julianday(j.listed_earliest) FROM jobs j "
            f"JOIN companies c ON c.id = j.company_id WHERE j.id IN ({marks})"), params).all()
        placed = {i for (i,) in session.execute(text(
            f"SELECT DISTINCT job_id FROM job_locations INDEXED BY ix_job_locations_job_place WHERE job_id IN ({marks})"),
            params)}
        for jid, ats, described, posted, role, baseline, pay, gap_days in rows:
            # Non-IT jobs are hidden from the feed and keep no description on purpose; one employer's burst of
            # them (Starbucks' 1,119 store jobs at once, read 300 descriptions a fetch) is not an adapter breaking.
            # Nor is a board catching up after days without a good check (Koch's and NVA's Avature search pages,
            # fixed 2026-12-13, saved 1,113 undated jobs the next day): found after a gap of over a day.
            if baseline or role == "other" or (gap_days is not None and gap_days > CATCH_UP_DAYS):
                continue
            f = out.setdefault(ats, {k: 0 for k in ("jobs", *DRIFT_FIELDS)})
            f["jobs"] += 1
            f["described"] += described is None or bool(described)
            f["place"] += jid in placed
            f["posted"] += posted is not None
            f["it_role"] += role is not None
            f["pay"] += pay is not None
    return out


def check_derived_drift(session, now: datetime) -> Check:
    """Per-platform drift of derived fields: for each platform, the share of its new jobs in the last
    DRIFT_RECENT_HOURS that have a description, a parsed place, the source's posting date and an IT-role label,
    against its own share in the DRIFT_BASELINE_DAYS before. A sharp drop on one platform means its adapter quietly
    stopped reading a field (the ATS changed its JSON): jobs still arrive, so the volume and failure checks stay
    green, but they show with no text, no place or no date."""
    recent = _drift_window(session, now - timedelta(hours=DRIFT_RECENT_HOURS), now)
    start = now - timedelta(hours=DRIFT_RECENT_HOURS)
    before = _drift_window(session, start - timedelta(days=DRIFT_BASELINE_DAYS), start)
    drops, compared = [], 0
    for ats, now_f in sorted(recent.items()):
        was_f = before.get(ats)
        if not was_f or now_f["jobs"] < DRIFT_MIN_JOBS or was_f["jobs"] < DRIFT_MIN_JOBS:
            continue
        compared += 1
        of = now_f["jobs"]
        for name in DRIFT_FIELDS:
            share, usual = now_f[name] / of, was_f[name] / was_f["jobs"]
            if usual >= DRIFT_MIN_BASELINE and share < usual * DRIFT_DROP:
                drops.append({"platform": ats, "field": name, "now": round(share, 3), "usual": round(usual, 3),
                              "jobs": of})
    if drops:
        return Check("derived fields", "warn", "new jobs suddenly missing a field: " + "; ".join(
            f"{d['platform']} {DRIFT_FIELDS[d['field']]} on {d['now']:.0%} of {d['jobs']} (usually {d['usual']:.0%})"
            for d in drops), {"drops": drops, "platforms": sorted({d["platform"] for d in drops})})
    return Check("derived fields", "ok", f"{compared} platforms with enough new jobs fill description, place, posting "
                 f"date and IT label as in the last {DRIFT_BASELINE_DAYS} days", {"compared": compared})


def _multi_employer() -> set[str]:
    """Sources listing many employers: their jobs are spread across employers, not one source's flood."""
    from app.sources import ADAPTERS

    return {k for k, a in ADAPTERS.items() if getattr(a, "aggregator", False)} | {"yc"}


def check_log_errors() -> Check:
    if not shutil.which("journalctl"):
        return Check("backend errors", "skip", "no journalctl here")
    try:
        out = subprocess.run(["journalctl", "-u", "freshjobs-backend", "--since", "-20min", "--no-pager", "-o", "cat"],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return Check("backend errors", "skip", f"couldn't read the log: {e}")
    lines = out.splitlines()
    tracebacks = sum(1 for line in lines if line.startswith("Traceback"))
    errors = [line for line in lines if " ERROR " in line or " CRITICAL " in line]
    server_errors = [line for line in lines if re.search(r'" 5\d\d ', line)]
    if not (tracebacks or errors or server_errors):
        return Check("backend errors", "ok", "no errors in the last 20 minutes")
    sample = (errors or server_errors or [""])[0][:200]
    return Check("backend errors", "warn", f"last 20 min: {tracebacks} tracebacks, {len(errors)} errors, "
                 f"{len(server_errors)} HTTP 5xx answers. {sample}",
                 {"tracebacks": tracebacks, "errors": len(errors), "http_5xx": len(server_errors)})


def check_portal(previous: dict, now: datetime, force: bool) -> Check | None:
    """scripts/check_portal.py against the public site: every screen's API, sorts, filters and searches."""
    last = previous.get("portal") or {}
    # Daily while it passes; every run while it fails, so a fixed problem clears within 15 minutes.
    if not force and last.get("level") == "ok" and (_age_minutes(last.get("at"), now) or 1e9) < PORTAL_CHECK_HOURS * 60:
        return Check("portal check", last.get("level", "ok"), last.get("detail", ""), {"at": last.get("at")})
    if not settings.public_url.startswith("https://") and not force:
        return None
    script = Path(__file__).resolve().parent.parent / "scripts" / "check_portal.py"
    base = settings.public_url.rstrip("/") if settings.public_url.startswith("https://") else settings.health_api_url
    cmd = [sys.executable, str(script), "--base", base]
    if settings.public_url.startswith("https://"):
        cmd += ["--frontend", base]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
        out = p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        out = "timed out after 20 minutes"
    summary = next((line for line in reversed(out.splitlines()) if "checks:" in line), out.strip()[-200:])
    failed = [line.strip() for line in out.splitlines() if line.startswith(("FAIL", "fail "))]
    m = re.search(r"(\d+) failed", summary)
    n_failed = int(m.group(1)) if m else (len(failed) or 1)
    level = "fail" if n_failed else "ok"
    detail = summary + ("; " + "; ".join(failed[:3]) if failed else "")
    return Check("portal check", level, detail[:400], {"at": now.isoformat()})


# ---- running, saving and alerting ---------------------------------------------------------------------------------

SPEED_P95_WARN = 3.0  # seconds: 95 of 100 API requests should answer faster than this
SPEED_MIN_REQUESTS = 50  # fewer than this in the window is too few to judge


def check_speed(now: datetime) -> Check:
    """How fast people's pages answered: the API's own request times over the last 24 hours (app/api_timings.py).
    Slowdowns used to be found only when the user noticed them (2026-12-16: first lists of 8-19 s after restarts)."""
    try:
        t = json.loads((data_dir() / "api_timings.json").read_text())
    except (OSError, ValueError):
        return Check("page speed", "skip", "no request times recorded yet")
    since = datetime.fromtimestamp(t.get("since", now.timestamp()), timezone.utc)
    hours = max(0.0, (now - since).total_seconds() / 3600)
    worst = "; slowest: " + ", ".join(f"{s['seconds']}s {s['request'][:90]}" for s in t.get("slowest", [])[:3]) \
        if t.get("slow") else ""
    detail = (f"{t.get('count', 0):,} requests in the last {hours:.0f} h: half under {t.get('p50', 0)} s, 95% under "
              f"{t.get('p95', 0)} s, {t.get('slow', 0)} over 3 s{worst}")
    level = "warn" if t.get("count", 0) >= SPEED_MIN_REQUESTS and t.get("p95", 0) > SPEED_P95_WARN else "ok"
    return Check("page speed", level, detail[:600], {"p95": t.get("p95"), "slow": t.get("slow")})


def run_checks(previous: dict | None = None, force_portal: bool = False) -> list[Check]:
    from app.db import SessionLocal

    previous = previous or {}
    now = datetime.now(timezone.utc)
    checks: list[Check] = [check_api(), *check_site()]
    checks += check_lanes(now)
    try:
        with SessionLocal() as session:
            checks.append(check_new_jobs(session, now))
            checks += check_platforms(session)
            checks.append(check_platform_freshness(session, now))
            checks.append(check_volume(session, now))
            checks.append(check_email(session, now))
            checks += check_feed_content(session)
            checks.append(check_derived_drift(session, now))
            checks.append(check_reopens(session, now))
            checks.append(check_copy_board_step(session, now))
            checks.append(check_board_review(session, now))
            checks.append(check_nightly_ai_boards(session, now))
            checks.append(check_feed_audit(session, now))
    except Exception as e:  # the database itself: locked for minutes, damaged, missing
        checks.append(Check("database", "fail", f"{type(e).__name__}: {str(e)[:200]}"))
    checks += check_disk(now)
    checks.append(check_memory())
    checks.append(check_ai_quota(now))
    checks.append(check_speed(now))
    checks.append(check_log_errors())
    portal = check_portal(previous, now, force_portal)
    if portal:
        checks.append(portal)
    return _one_alert_per_incident([c for c in checks if c.level != "skip"])


def _one_alert_per_incident(checks: list[Check]) -> list[Check]:
    """An employer flooding the feed with copies of a posting warns once, as "location blasting". A platform-wide
    outage (Workday's block, 2026-11-16 on) also shows as stale boards on that platform and as a
    slow lane that can't keep up. Those follow from the "job platforms" warning, which stays the one alert: before,
    all three emailed every 12 hours for the same outage. Another platform going stale, or a lane falling behind
    with no platform-wide outage in its lane, still warns."""
    from app.sources import ADAPTERS

    # An employer blasting one posting across towns is usually also the busiest employer: one warning, not two.
    blast = next((c for c in checks if c.name == "location blasting" and c.level == "warn"), None)
    for c in checks:
        if blast and c.name == "one source flooding" and c.level == "warn" and \
                c.data.get("employer") == blast.data.get("employer"):
            c.level, c.detail = "ok", c.detail + " (part of the location blasting warning)"
    outage = next((c for c in checks if c.name == "job platforms" and c.level == "warn"), None)
    if outage is None:
        return checks
    failing = {p[0] for p in outage.data.get("platforms", [])}
    lanes_hit = {getattr(ADAPTERS.get(ats), "lane", "fast") for ats in failing}
    for c in checks:
        if c.level != "warn":
            continue
        # A platform refusing most requests also saves new jobs without details (Workday's 429s on detail pages).
        if c.name in ("platform freshness", "derived fields") and set(c.data.get("platforms", [])) <= failing:
            c.level, c.detail = "ok", c.detail + " (part of the job platforms outage)"
        elif c.name.endswith(" polls") and c.name.split()[0] in lanes_hit and c.detail.endswith("(the lane can't keep up)"):
            c.level, c.detail = "ok", c.detail + " (part of the job platforms outage)"
    return checks


def _problems(checks: list[Check], since: dict, now: datetime) -> list[Check]:
    """Checks worth an email now: failures once they've lasted FAIL_GRACE_MINUTES, warnings WARN_GRACE_MINUTES."""
    out = []
    for c in checks:
        age = _age_minutes(since.get(c.name), now) or 0
        if c.level == "fail" and age >= FAIL_GRACE_MINUTES:
            out.append(c)
        elif c.level == "warn" and (_age_minutes(since.get(c.name), now) or 0) >= WARN_GRACE_MINUTES:
            out.append(c)
    return out


def _email(subject: str, lines: list[str], footer: str) -> bool:
    from app.notify.email import _layout, send_email

    to = settings.admin_email
    if not to:
        return False
    body = "".join(f"<p style=\"margin:0 0 10px\">{line}</p>" for line in lines)
    html = _layout(subject, subject, body + f"<p style=\"margin:16px 0 0;color:#666\">{footer}</p>")
    sent, _ = send_email(to, subject, "\n".join(lines) + "\n\n" + footer, html)
    return sent


def _line(c: Check) -> str:
    return f"{'FAIL' if c.level == 'fail' else 'Warning'}: {c.name}: {c.detail}"


def run(force_portal: bool = False, send: bool = True, save: bool = True) -> dict:
    path = health_file()
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = {}
    now = datetime.now(timezone.utc)
    checks = run_checks(previous, force_portal)
    # When each check first left "ok", so warnings get their grace period.
    since = {c.name: (previous.get("since", {}).get(c.name) or now.isoformat()) for c in checks if c.level != "ok"}
    problems = _problems(checks, since, now)
    alert = previous.get("alert") or {}
    emailed = set(alert.get("names", []))
    names = {c.name for c in problems}
    last_email = _age_minutes(alert.get("at"), now)
    if send and problems and (names - emailed or last_email is None or last_email >= REMIND_HOURS * 60):
        n = len(problems)
        subject = f"FreshJobs: {n} problem{'s' if n > 1 else ''} ({', '.join(c.name for c in problems[:3])})"
        footer = (f"Checked {now:%Y-%m-%d %H:%M} UTC. You'll get a reminder every {REMIND_HOURS} h while this "
                  "lasts and an email when it's fixed. The Admin tab shows every check.")
        if _email(subject, [_line(c) for c in problems], footer):
            alert = {"at": now.isoformat(), "names": sorted(names)}
    elif send and not problems and emailed:
        if _email("FreshJobs: back to normal", ["Every check passes again: " + ", ".join(sorted(emailed)) + "."],
                  f"Checked {now:%Y-%m-%d %H:%M} UTC."):
            alert = {}
    elif problems:
        alert = {**alert, "names": sorted(names & emailed | set(alert.get("names", [])) & names)} if alert else alert
    portal = next((c for c in checks if c.name == "portal check"), None)
    result = {
        "checked_at": now.isoformat(),
        "level": "fail" if any(c.level == "fail" for c in checks) else
                 "warn" if any(c.level == "warn" for c in checks) else "ok",
        "checks": [asdict(c) for c in checks],
        "since": since,
        "alert": alert,
        "portal": ({"at": portal.data.get("at"), "level": portal.level, "detail": portal.detail}
                   if portal else previous.get("portal")),
    }
    if save:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, indent=1, default=str))
        os.replace(tmp, path)
    return result


def last_result() -> dict:
    """health.json for the admin dashboard, with `stale` when the monitor hasn't run for a while."""
    try:
        data = json.loads(health_file().read_text())
    except (OSError, ValueError):
        return {"checked_at": None, "level": "unknown", "checks": [], "stale": True}
    age = _age_minutes(data.get("checked_at"), datetime.now(timezone.utc))
    data["stale"] = age is None or age > 45
    return data


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--print", action="store_true", help="check and print only: no email, nothing saved")
    ap.add_argument("--portal", action="store_true", help="run scripts/check_portal.py now")
    args = ap.parse_args()
    result = run(force_portal=args.portal, send=not args.print, save=not args.print)
    for c in result["checks"]:
        print(f"{c['level']:5} {c['name']:22} {c['detail']}")
    print(f"\noverall: {result['level']}")


if __name__ == "__main__":
    main()
