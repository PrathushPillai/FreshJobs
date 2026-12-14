"""Tracker follow-up dates and the morning reminder email (pipeline/reminders.py)."""
from datetime import date, datetime, timedelta, timezone

from fastapi.testclient import TestClient

from tests.conftest import sign_up

from app.main import app, follow_up_after
from app.models import Application, User, UserPrefs
from app.pipeline import reminders
from app.prefs import get_prefs


def test_follow_up_is_a_week_after_applying_and_ends_with_the_application():
    now = datetime(2026, 12, 14, 18, tzinfo=timezone.utc)
    assert follow_up_after("applied", None, now) == date(2026, 12, 21)
    assert follow_up_after("interviewing", date(2026, 12, 30), now) == date(2026, 12, 30)  # kept
    for ended in ("saved", "rejected", "ghosted", "offer", "withdrawn"):
        assert follow_up_after(ended, date(2026, 12, 30), now) is None


def test_tracker_api_sets_and_moves_the_follow_up(session):
    with TestClient(app) as c:
        sign_up(c)
        a = c.post("/api/applications", json={"company": "Acme", "title": "Data Engineer"}).json()
        assert a["follow_up_on"] is not None
        snoozed = (date.fromisoformat(a["follow_up_on"]) + timedelta(days=7)).isoformat()
        assert c.patch(f"/api/applications/{a['id']}", json={"follow_up_on": snoozed}).json()["follow_up_on"] == snoozed
        assert c.patch(f"/api/applications/{a['id']}", json={"status": "rejected"}).json()["follow_up_on"] is None
        saved = c.post("/api/applications", json={"company": "Beta", "title": "Analyst", "status": "saved"}).json()
        assert saved["follow_up_on"] is None
        assert c.put("/api/alerts/settings", json={"tracker_reminders": False}).json()["tracker_reminders"] is False


def _user_with_apps(session):
    user = User(email="r@example.com", password_hash="x", unsubscribe_token="tok-r",
                email_verified_at=datetime.now(timezone.utc))
    session.add(user)
    session.flush()
    get_prefs(session, user.id)
    today = date(2026, 12, 21)
    session.add_all([
        Application(user_id=user.id, company="Acme", title="Data Engineer", status="applied",
                    applied_at=datetime(2026, 12, 14, tzinfo=timezone.utc), follow_up_on=today),
        Application(user_id=user.id, company="Beta", title="Analyst", status="applied", follow_up_on=today + timedelta(days=3)),
        Application(user_id=user.id, company="Gamma", title="SWE", status="rejected", follow_up_on=today),
    ])
    session.commit()
    return user, today


def test_reminder_goes_once_per_follow_up_date(session, monkeypatch):
    user, today = _user_with_apps(session)
    sent = []
    monkeypatch.setattr("app.notify.email.smtp_configured", lambda: True)
    monkeypatch.setattr("app.notify.email.send_follow_up_reminder",
                        lambda u, apps, total, day: sent.append([a.company for a in apps]) or True)
    morning = datetime(2026, 12, 21, 15, tzinfo=timezone.utc)  # 10 AM Eastern
    assert reminders.deliver_reminders(morning.replace(hour=12)) == 0  # 7 AM Eastern: too early
    assert reminders.deliver_reminders(morning) == 1 and sent == [["Acme"]]  # only the active one that's due
    assert reminders.deliver_reminders(morning + timedelta(hours=2)) == 0  # once a day
    assert reminders.deliver_reminders(morning + timedelta(days=1)) == 0  # Acme was reminded for that date
    assert reminders.deliver_reminders(morning + timedelta(days=3)) == 1 and sent[-1] == ["Beta"]
    session.expire_all()
    acme = session.query(Application).filter_by(company="Acme").one()
    reminders.snooze(acme, today + timedelta(days=3))
    session.commit()
    assert reminders.deliver_reminders(morning + timedelta(days=10)) == 1 and sent[-1] == ["Acme"]  # snoozed: again


def test_reminders_can_be_switched_off_from_the_email(session, monkeypatch):
    user, _ = _user_with_apps(session)
    monkeypatch.setattr("app.notify.email.smtp_configured", lambda: True)
    sent = []
    monkeypatch.setattr("app.notify.email.send_follow_up_reminder", lambda *a: sent.append(1) or True)
    with TestClient(app) as c:
        page = c.get("/api/alerts/unsubscribe", params={"token": "tok-r", "what": "reminders"})
        assert "Stop follow-up reminders?" in page.text
        assert c.post("/api/alerts/unsubscribe", params={"token": "tok-r", "what": "reminders", "confirm": 1}).status_code == 200
    session.expire_all()
    prefs = session.query(UserPrefs).filter_by(user_id=user.id).one()
    assert prefs.tracker_reminders is False and prefs.email_alerts is False  # alerts untouched (off by default)
    assert reminders.deliver_reminders(datetime(2026, 12, 21, 15, tzinfo=timezone.utc)) == 0 and not sent


def test_reminder_email_lists_the_applications(session):
    from app.notify.email import build_follow_up_reminder

    user, today = _user_with_apps(session)
    apps = reminders.due(session, user.id, today)
    subject, text, html = build_follow_up_reminder(user, apps, len(apps), today)
    assert subject == "Time to follow up: 1 application"
    assert "Data Engineer at Acme (applied 7 days ago, applied)" in text
    assert "what=reminders" in text and "Stop follow-up reminders" in html
