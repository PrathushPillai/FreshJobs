"""The weekly digest email (2027-01-02, the user's pick: lighter than instant alerts).

One email on Sunday morning (DIGEST_WEEKDAY after DIGEST_HOUR Eastern) per user with a confirmed email, on unless they
switch it off (My profile, or the email's own link `/api/alerts/unsubscribe?what=digest`):
  - the week's best new jobs for their roles (the same jobs their alerts would send: their roles, sponsorship and
    seniority settings, removed jobs and employers left out), best resume match first, without jobs already in their
    tracker; newest first when they have no resume;
  - how many new IT jobs each employer and saved search they follow had this week;
  - their tracker: applications in progress, interviews, follow-ups due.
Nothing is sent when all three are empty. Called after each fast poll, like the alerts and reminders; each user once
a week (UserPrefs.digest_sent_on).
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Application, User, UserPrefs, Watch
from app.pipeline.alerts import EASTERN, jobs_for

log = logging.getLogger(__name__)

DIGEST_WEEKDAY = 6  # Sunday (Monday is 0)
DIGEST_HOUR = 10  # Eastern
WEEK = timedelta(days=7)
TOP_JOBS = 8
CANDIDATES = 300  # the week's jobs looked at for the best matches


def due_today(prefs: UserPrefs, now: datetime) -> bool:
    local = now.astimezone(EASTERN)
    if local.weekday() != DIGEST_WEEKDAY or local.hour < DIGEST_HOUR:
        return False
    return prefs.digest_sent_on is None or (local.date() - prefs.digest_sent_on).days >= 6


def contents(session, user: User, prefs: UserPrefs, now: datetime) -> dict:
    """What the week's digest would say: {"jobs": [(job, match brief)], "watches": [(name, kind, n)], "tracker": {...}}."""
    from app.main import _match_brief
    from app.pipeline import watches as watch_mod
    from app.pipeline.reminders import ACTIVE_STATUSES, due
    from app.pipeline.scoring import stored_scores

    since = now - WEEK
    tracked = set(session.scalars(select(Application.job_id).where(Application.user_id == user.id,
                                                                   Application.job_id.is_not(None))))
    jobs = [j for j in jobs_for(session, user, prefs, now, since=since, limit=CANDIDATES) if j.id not in tracked]
    scores = {i: _match_brief(m) for i, m in stored_scores(session, [j.id for j in jobs], user.id).items()}
    if scores:
        jobs.sort(key=lambda j: (-(scores.get(j.id) or {}).get("score", -1), -j.first_seen_at.timestamp()))
        if prefs.alert_min_score:
            jobs = [j for j in jobs if (scores.get(j.id) or {}).get("score", -1) >= prefs.alert_min_score]
    top = [(j, scores.get(j.id)) for j in jobs[:TOP_JOBS]]

    followed = []
    for w in session.scalars(select(Watch).where(Watch.user_id == user.id).order_by(Watch.id)):
        try:
            n = len(watch_mod._employer_jobs(session, user, w, since) if w.kind == "employer"
                    else watch_mod._search_jobs(session, user, w, since))
        except Exception:
            log.warning("Digest: watch %s failed", w.id, exc_info=True)
            continue
        if n:
            followed.append((w.name, w.kind, n))

    apps = session.scalars(select(Application).where(Application.user_id == user.id)).all()
    today = now.astimezone(EASTERN).date()
    tracker = {
        "active": sum(1 for a in apps if a.status in ACTIVE_STATUSES),
        "interviewing": sum(1 for a in apps if a.status == "interviewing"),
        "applied_this_week": sum(1 for a in apps if a.applied_at and a.applied_at >= since),
        "follow_ups_due": len(due(session, user.id, today)),
    }
    return {"jobs": top, "watches": followed, "tracker": tracker, "new_total": len(jobs)}


def is_empty(c: dict) -> bool:
    return not c["jobs"] and not c["watches"] and not c["tracker"]["active"]


def deliver_digests(now: datetime | None = None, send=None) -> int:
    """Send the week's digest to every user it's due for; returns how many went out."""
    from app.activity import record
    from app.notify.email import send_weekly_digest, smtp_configured

    now = now or datetime.now(timezone.utc)
    if send is None:
        if not smtp_configured():
            return 0
        send = send_weekly_digest
    if now.astimezone(EASTERN).weekday() != DIGEST_WEEKDAY:
        return 0
    sent = 0
    with SessionLocal() as session:
        rows = session.execute(
            select(User, UserPrefs).join(UserPrefs, UserPrefs.user_id == User.id)
            .where(UserPrefs.weekly_digest.is_not(False), User.email_verified_at.is_not(None),
                   User.disabled.is_(False))).all()
        for user, prefs in rows:
            if not due_today(prefs, now):
                continue
            try:
                c = contents(session, user, prefs, now)
            except Exception:
                log.warning("Digest for user %s failed", user.id, exc_info=True)
                continue
            prefs.digest_sent_on = now.astimezone(EASTERN).date()  # once a week, sent or empty
            if not is_empty(c):
                if send(user, c):
                    record("digest_sent", user.id, f"{len(c['jobs'])} jobs, {len(c['watches'])} followed")
                    sent += 1
                else:
                    record("digest_failed", user.id, "the email didn't send")
            session.commit()
    if sent:
        log.info("Sent %d weekly digest emails", sent)
    return sent
