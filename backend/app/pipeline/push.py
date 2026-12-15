"""Phone notifications: new jobs for a user, pushed within minutes (2026-12-15, the user: "jobs can be applied or
checked within the reach of a phone when we are out").

`deliver_push()` runs after every fast poll (5 minutes). A user gets a notification when:
- a phone or browser of theirs subscribed (PushSubscription) and they didn't switch notifications off;
- it isn't their quiet night (11 PM-7 AM Eastern, on by default; the night's jobs come together at 7);
- they're under PUSH_DAILY_CAP notifications today;
- there are new jobs for them: the same selection as the alert emails (alerts.jobs_for: open, not repeats or
  baseline, US, their own roles, their sponsorship, seniority, pay and match settings), found after their own
  push watermark, which starts when they subscribe (no backlog).

The push itself is empty (app/webpush.py); the note it announces is saved as a PushNote, and the phone's service
worker fetches it from /api/push/latest. One note covers every new job since the last one.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, select

from app import webpush
from app.config import settings
from app.db import SessionLocal
from app.models import Job, PushNote, PushSubscription, User, UserPrefs
from app.pipeline.alerts import EASTERN, jobs_for

log = logging.getLogger(__name__)
PUSH_DAILY_CAP = 30
QUIET_FROM, QUIET_UNTIL = 23, 7  # Eastern hours
GONE = (404, 410)  # the browser dropped the subscription (app uninstalled, permission withdrawn)
NOTE_DAYS = 7  # notes are kept this long


def is_quiet(prefs: UserPrefs, now: datetime) -> bool:
    hour = now.astimezone(EASTERN).hour
    return bool(prefs.push_quiet_nights) and (hour >= QUIET_FROM or hour < QUIET_UNTIL)


def under_cap(prefs: UserPrefs, now: datetime) -> bool:
    today = now.astimezone(EASTERN).date()
    return (prefs.push_sent_today if prefs.push_sent_on == today else 0) < PUSH_DAILY_CAP


def _place(job: Job) -> str:
    places = [p for p in (job.places or []) if p.city]
    if places:
        p = places[0]
        return f"{p.city}, {p.state}" if p.state else p.city
    return "Remote" if job.remote else (job.location or "").split(";")[0][:40]


def note_for(jobs: list[Job]) -> tuple[str, str, str, str | None]:
    """(title, body, url, posts_url) of the notification for these new jobs, newest first. A one-job note also
    carries the LinkedIn search for people posting about it (past 24 hours: the job is minutes old)."""
    from app.recruiters import hiring_posts_url

    if len(jobs) == 1:
        j = jobs[0]
        body = " · ".join(x for x in (j.company_name, _place(j)) if x)
        posts = hiring_posts_url(j.company_name or "", j.title, j.first_seen_at)
        return f"New job: {j.title}"[:200], body[:500], f"/?job={j.id}", posts[:800]
    shown = [f"{j.title} at {j.company_name}" for j in jobs[:3]]
    more = len(jobs) - len(shown)
    body = "; ".join(shown) + (f"; and {more} more" if more else "")
    return f"{len(jobs)} new jobs for you"[:200], body[:500], "/", None


def send_to_user(session, user_id: int, title: str, body: str, url: str, now: datetime,
                 client: httpx.Client | None = None, send=None, posts_url: str | None = None) -> int:
    """Save the note and wake every subscription of the user; returns how many accepted it. Subscriptions the
    push service calls gone are deleted."""
    send = send or webpush.send
    session.execute(delete(PushNote).where(PushNote.user_id == user_id,
                                           PushNote.created_at < now - timedelta(days=NOTE_DAYS)))
    session.add(PushNote(user_id=user_id, title=title, body=body, url=url, posts_url=posts_url, created_at=now))
    session.flush()
    accepted = 0
    subject = settings.public_url if settings.public_url.startswith("https://") else "https://freshjobs.local"
    for sub in session.scalars(select(PushSubscription).where(PushSubscription.user_id == user_id)).all():
        status = send(sub.endpoint, subject=subject, client=client)
        if status in GONE:
            session.delete(sub)
        elif 200 <= status < 300:
            sub.last_ok_at = now
            accepted += 1
        else:
            log.warning("push for user %s answered %s", user_id, status)
    return accepted


def deliver_push(now: datetime | None = None, send=None) -> int:
    """Notify every user with new jobs; returns how many users were notified. Never fails the poll it follows."""
    try:
        return _deliver(now, send)
    except Exception:
        log.exception("phone notifications failed")
        return 0


def _deliver(now: datetime | None, send) -> int:
    from app.main import _match_brief
    from app.pipeline.scoring import ensure_scores

    now = now or datetime.now(timezone.utc)
    notified = 0
    with SessionLocal() as session, httpx.Client(timeout=15) as client:
        rows = session.execute(
            select(User, UserPrefs).join(UserPrefs, UserPrefs.user_id == User.id)
            .where(UserPrefs.push_alerts.is_(True), User.disabled.is_(False),
                   User.id.in_(select(PushSubscription.user_id)))).all()
        for user, prefs in rows:
            if is_quiet(prefs, now) or not under_cap(prefs, now):
                continue
            jobs = jobs_for(session, user, prefs, now, since=prefs.push_watermark or now)
            if prefs.alert_min_score and jobs:
                scores = {i: _match_brief(m) for i, m in ensure_scores(session, [j.id for j in jobs], user.id).items()}
                jobs = [j for j in jobs if (scores.get(j.id) or {}).get("score", -1) >= prefs.alert_min_score]
            if not jobs:
                continue
            title, body, url, posts = note_for(jobs)
            if send_to_user(session, user.id, title, body, url, now, client=client, send=send, posts_url=posts):
                today = now.astimezone(EASTERN).date()
                prefs.push_sent_today = (prefs.push_sent_today if prefs.push_sent_on == today else 0) + 1
                prefs.push_sent_on = today
                prefs.push_watermark = max(j.first_seen_at for j in jobs)
                notified += 1
            session.commit()
    if notified:
        log.info("Sent phone notifications to %d users", notified)
    return notified
