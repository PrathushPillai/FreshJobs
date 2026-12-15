"""Follow-up reminders for tracked applications (2026-12-14, the user's request).

Applying is the start: most hires follow a nudge to the recruiter about a week later. Each application that becomes
active (applied, assessment, interviewing) gets a follow-up date FOLLOW_UP_DAYS out (`main.follow_up_after`); the
user can move it ("Snooze a week") or clear it in the Tracker, and it's cleared once the application ends.

Once a morning (after REMIND_HOUR Eastern), a user whose follow-ups are due gets one email listing them, each
application once per follow-up date (`Application.reminded_on`), so a snoozed one comes back a week later and an
ignored one doesn't repeat every day. Postings that closed meanwhile are marked. On unless the user switches it off
(Tracker, or the email's own link: `/api/alerts/unsubscribe?what=reminders`); needs a confirmed email.
Called after each fast poll, like the job alerts.
"""

import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import selectinload

from app.db import SessionLocal
from app.models import Application, User, UserPrefs
from app.pipeline.alerts import EASTERN

log = logging.getLogger(__name__)

FOLLOW_UP_DAYS = 7
ACTIVE_STATUSES = ("applied", "assessment", "interviewing")
REMIND_HOUR = 9  # Eastern
MAX_LISTED = 15


def due(session, user_id: int, today: date) -> list[Application]:
    """The user's active applications (and saved jobs they reached out about) whose follow-up date has come and that weren't reminded about for it."""
    apps = session.scalars(
        select(Application).where(Application.user_id == user_id,
                                  or_(Application.status.in_(ACTIVE_STATUSES),
                                      and_(Application.status == "saved", Application.reached_out_on.is_not(None))),
                                  Application.follow_up_on.is_not(None), Application.follow_up_on <= today)
        .options(selectinload(Application.job)).order_by(Application.follow_up_on))
    return [a for a in apps if a.reminded_on is None or a.reminded_on < a.follow_up_on]


def deliver_reminders(now: datetime | None = None) -> int:
    """Send each due user's reminder email; returns how many went out."""
    from app.notify.email import send_follow_up_reminder, smtp_configured

    if not smtp_configured():
        return 0
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(EASTERN)
    if local.hour < REMIND_HOUR:
        return 0
    today = local.date()
    sent = 0
    with SessionLocal() as session:
        rows = session.execute(
            select(User, UserPrefs).join(UserPrefs, UserPrefs.user_id == User.id)
            .where(UserPrefs.tracker_reminders.is_not(False), User.email_verified_at.is_not(None),
                   User.disabled.is_(False))).all()
        for user, prefs in rows:
            if prefs.reminders_sent_on == today:
                continue
            apps = due(session, user.id, today)
            if not apps:
                continue
            from app.activity import record

            if send_follow_up_reminder(user, apps[:MAX_LISTED], len(apps), today):
                for a in apps:
                    a.reminded_on = a.follow_up_on
                prefs.reminders_sent_on = today
                record("reminder_sent", user.id, f"{len(apps)} applications due a follow-up")
                sent += 1
            session.commit()
    if sent:
        log.info("Sent %d follow-up reminder emails", sent)
    return sent


def snooze(a: Application, today: date, days: int = FOLLOW_UP_DAYS) -> None:
    a.follow_up_on = max(today, a.follow_up_on or today) + timedelta(days=days)
