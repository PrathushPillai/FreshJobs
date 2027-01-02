"""Follow an employer, or alerts for a saved search (2027-01-02, the user's yes to "Follow an employer" and "Alerts for
a saved search").

A `Watch` is either
- an employer (kind "employer", matched by company_key, so every source of that employer counts): every new open IT
  job it posts in the US, whatever the title, or
- a saved Feed search (kind "search"): `query` is the Feed's own /api/jobs query string, replayed through
  `main.list_jobs` sorted by newest found, so a saved search follows exactly the Feed's rules and indexes.

`deliver_watches()` runs after every fast poll (next to the role alerts and phone notifications). Per user, at most
once every `GAP_MINUTES` and `DAILY_CAP` times a day, the new jobs of all their watches (found after each watch's
watermark, not repeats, not removed by them) go out as one email (watches with email on, confirmed address) and one
phone notification (watches with push on, a subscribed phone, outside quiet nights). Each watch's watermark moves to
the newest job it sent, so a job is sent once per watch. Jobs found before a watch was made are never sent.
"""

from __future__ import annotations

import inspect
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db import SessionLocal
from app.models import Activity, HiddenEmployer, HiddenJob, Job, PushSubscription, User, UserPrefs, Watch

log = logging.getLogger(__name__)

MAX_WATCHES = 30  # per user
GAP_MINUTES = 30  # at most one watch email / notification per user this often
DAILY_CAP = 12  # watch deliveries per user a day (Eastern)
MAX_JOBS = 40  # looked at per watch per delivery
# Query parameters a saved search may not set: paging and the page's own extras.
_IGNORED = {"limit", "offset", "fresh_counts", "since_hours", "sort", "company_id"}


def _aware(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def search_args(query: str) -> dict:
    """The saved query string as `main.list_jobs` keyword arguments: only known parameters, each of its own type
    (lists stay lists); anything else is dropped."""
    from app import main

    raw = parse_qs(query or "", keep_blank_values=False)
    out: dict = {}
    for name, p in inspect.signature(main.list_jobs).parameters.items():
        if name in ("session", "user") or name in _IGNORED or name not in raw:
            continue
        values = raw[name]
        ann = str(p.annotation)
        try:
            if "list" in ann:
                out[name] = [v[:200] for v in values[:50]]
            elif "bool" in ann:
                out[name] = values[-1].lower() in ("true", "1", "yes")
            elif "int" in ann:
                out[name] = int(float(values[-1]))
            elif "float" in ann:
                out[name] = float(values[-1])
            else:
                out[name] = values[-1][:200]
        except ValueError:
            continue
    return out


def _defaults() -> dict:
    from app import main

    args = {}
    for name, p in inspect.signature(main.list_jobs).parameters.items():
        if name in ("session", "user") or p.default is inspect.Parameter.empty:
            continue
        d = p.default
        args[name] = d.default if hasattr(d, "default") else d
    return args


def _search_jobs(session: Session, user: User, watch: Watch, since: datetime) -> list[Job]:
    from app import main

    args = _defaults()
    args.update(search_args(watch.query or ""))
    hours = max(0.1, (datetime.now(timezone.utc) - since).total_seconds() / 3600 + 0.05)
    args.update(sort="newest", since_hours=hours, limit=MAX_JOBS, offset=0, fresh_counts=False, status="open")
    items = main.list_jobs(session=session, user=user, **args)["items"]
    ids = [i["id"] if isinstance(i, dict) else i.id for i in items]
    if not ids:
        return []
    jobs = session.scalars(select(Job).where(Job.id.in_(ids)).options(selectinload(Job.company))).all()
    return [j for j in jobs if _aware(j.first_seen_at) > since]


def _employer_jobs(session: Session, user: User, watch: Watch, since: datetime) -> list[Job]:
    jobs = session.scalars(
        select(Job).where(Job.company_key == watch.company_key, Job.first_seen_at > since, Job.closed_at.is_(None),
                          Job.is_repost.is_(False), Job.baseline.is_(False), Job.us_eligible.is_(True),
                          Job.it_role.is_distinct_from("other"))
        .order_by(Job.first_seen_at.desc()).limit(MAX_JOBS).options(selectinload(Job.company))).all()
    removed = set(session.scalars(select(HiddenJob.job_id).where(HiddenJob.user_id == user.id)))
    return [j for j in jobs if j.id not in removed]


def new_jobs(session: Session, user: User, watch: Watch, now: datetime) -> list[Job]:
    since = _aware(watch.watermark) or _aware(watch.created_at) or now
    if watch.kind == "employer":
        if session.get(HiddenEmployer, (user.id, watch.company_key or "")) is not None:
            return []
        jobs = _employer_jobs(session, user, watch, since)
    else:
        jobs = _search_jobs(session, user, watch, since)
    return sorted(jobs, key=lambda j: _aware(j.first_seen_at), reverse=True)


def _sent_today(session: Session, user_id: int, now: datetime) -> int:
    from app.pipeline.alerts import EASTERN

    start = now.astimezone(EASTERN).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return session.scalar(select(func.count()).select_from(Activity).where(
        Activity.user_id == user_id, Activity.kind == "watch_sent", Activity.at >= start)) or 0


def deliver_watches(now: datetime | None = None, send=None, send_email=None) -> int:
    """Send every user's due watch alerts; returns how many users were told. Never fails the poll it follows."""
    try:
        return _deliver(now or datetime.now(timezone.utc), send, send_email)
    except Exception:
        log.exception("watch alerts failed")
        return 0


def _deliver(now: datetime, send, send_email) -> int:
    from app.activity import record
    from app.notify.email import send_watch_alert, smtp_configured
    from app.pipeline import push

    told = 0
    with SessionLocal() as session:
        user_ids = list(session.scalars(select(Watch.user_id).where((Watch.email.is_(True)) | (Watch.push.is_(True)))
                                        .distinct()))
        for uid in user_ids:
            user = session.get(User, uid)
            if user is None or user.disabled:
                continue
            watches = list(session.scalars(select(Watch).where(Watch.user_id == uid).order_by(Watch.id)))
            last = max((_aware(w.last_sent_at) for w in watches if w.last_sent_at), default=None)
            if last is not None and now - last < timedelta(minutes=GAP_MINUTES):
                continue
            if _sent_today(session, uid, now) >= DAILY_CAP:
                continue
            prefs = session.scalar(select(UserPrefs).where(UserPrefs.user_id == uid))
            can_email = smtp_configured() and user.email_verified_at is not None
            has_phone = session.scalar(select(PushSubscription.id).where(PushSubscription.user_id == uid).limit(1))
            can_push = bool(has_phone) and not (prefs is not None and push.is_quiet(prefs, now))
            found: list[tuple[Watch, list[Job]]] = []
            for w in watches:
                if not ((w.email and can_email) or (w.push and can_push)):
                    continue
                jobs = new_jobs(session, user, w, now)
                if jobs:
                    found.append((w, jobs))
            if not found:
                continue
            emailed = pushed = False
            by_email = [(w, js) for w, js in found if w.email and can_email]
            if by_email:
                emailed = (send_email or send_watch_alert)(user, by_email)
            by_push = [(w, js) for w, js in found if w.push and can_push]
            if by_push:
                pushed = _push(session, uid, by_push, now, send) > 0
            delivered = {id(w) for w, _ in (by_email if emailed else [])} | {id(w) for w, _ in (by_push if pushed else [])}
            for w, jobs in found:
                if id(w) in delivered:
                    w.watermark = max(_aware(j.first_seen_at) for j in jobs)
                    w.last_sent_at = now
                    w.sent_count = (w.sent_count or 0) + 1
            if delivered:
                told += 1
                names = ", ".join(w.name for w, _ in found)[:300]
                record("watch_sent", uid, f"{sum(len(js) for _, js in found)} jobs: {names}"
                       + (" (email)" if emailed else "") + (" (phone)" if pushed else ""))
            session.commit()
    if told:
        log.info("Sent watch alerts to %d users", told)
    return told


def _push(session: Session, uid: int, found: list[tuple[Watch, list[Job]]], now: datetime, send) -> int:
    from app.pipeline import push

    jobs = [j for _, js in found for j in js]
    if len(found) == 1:
        w, js = found[0]
        if len(js) == 1:
            title, body, url, posts = push.note_for(js)
            title = f"{w.name}: {js[0].title}"[:200] if w.kind == "search" else f"New at {js[0].company_name}: {js[0].title}"[:200]
        else:
            title, body, url, posts = f"{len(js)} new jobs: {w.name}"[:200], "; ".join(
                f"{j.title}" + ("" if w.kind == "employer" else f" at {j.company_name}") for j in js[:3])[:500], "/", None
    else:
        title = f"{len(jobs)} new jobs from what you follow"[:200]
        body = "; ".join(f"{w.name}: {len(js)}" for w, js in found[:4])[:500]
        url, posts = "/", None
    return push.send_to_user(session, uid, title, body, url, now, send=send, posts_url=posts)
