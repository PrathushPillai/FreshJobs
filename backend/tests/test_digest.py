"""The Sunday digest email (pipeline/digest.py): the week's new jobs for the user's roles minus tracked ones, what they
follow, their tracker; once a week, only on Sunday morning Eastern, off by the email's own link. Nothing real is sent."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import app
from app.models import Application, Company, Job, User, UserPrefs, Watch
from app.notify import email as email_mod
from app.pipeline import digest
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from tests.test_poller import nj

SUNDAY = datetime(2027, 1, 3, 16, 0, tzinfo=timezone.utc)  # 11 AM Eastern


def _setup(session):
    prefs = get_prefs(session)
    prefs.include_keywords = ["data engineer"]
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    process_company(session, acme, [], prefs, SUNDAY - timedelta(days=10))  # baseline
    process_company(session, acme, [nj("1", "Data Engineer", "Austin, TX", "Python and SQL pipelines."),
                                    nj("2", "Senior Data Engineer II", "Austin, TX", "Spark and SQL."),
                                    nj("3", "Accountant", "Austin, TX", "Ledgers.")], prefs, SUNDAY - timedelta(days=2))
    user = User(email="d@example.com", password_hash="x", unsubscribe_token="tok-d",
                email_verified_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    session.add(user)
    session.flush()
    mine = get_prefs(session, user.id)
    mine.include_keywords = ["data engineer"]
    mine.exclude_senior = False
    session.commit()
    return user, mine, acme


def test_the_digest_lists_the_weeks_jobs_what_you_follow_and_your_tracker(session):
    user, prefs, acme = _setup(session)
    ids = {j.external_id: j.id for j in session.query(Job)}
    session.add(Application(user_id=user.id, job_id=ids["2"], company="Acme", title="Senior Data Engineer II",
                            status="interviewing", applied_at=SUNDAY - timedelta(days=3)))
    session.add(Watch(user_id=user.id, kind="employer", company_key=session.get(Job, ids["1"]).company_key,
                      name="Acme", created_at=SUNDAY - timedelta(days=9), watermark=SUNDAY - timedelta(days=9)))
    session.commit()
    c = digest.contents(session, user, prefs, SUNDAY)
    assert [j.external_id for j, _ in c["jobs"]] == ["1"]  # the tracked job and the non-IT one left out
    assert c["watches"] == [("Acme", "employer", 2)]
    assert c["tracker"] == {"active": 1, "interviewing": 1, "applied_this_week": 1, "follow_ups_due": 0}
    subject, text, html = email_mod.build_weekly_digest(user, c, SUNDAY)
    assert "Data Engineer" in subject and "What you follow" in html and "what=digest" in text

    sent = []
    assert digest.deliver_digests(SUNDAY, send=lambda u, c: sent.append(u.id) or True) == 1
    assert digest.deliver_digests(SUNDAY + timedelta(hours=1), send=lambda u, c: sent.append(u.id) or True) == 0
    assert sent == [user.id]  # once a week


def test_the_digest_waits_for_sunday_morning_and_skips_an_empty_week(session):
    user, prefs, _ = _setup(session)
    sent = []
    send = lambda u, c: sent.append(u.id) or True  # noqa: E731
    assert digest.deliver_digests(SUNDAY - timedelta(days=1), send=send) == 0  # Saturday
    assert digest.deliver_digests(SUNDAY.replace(hour=13), send=send) == 0  # 8 AM Eastern: too early
    prefs.include_keywords = ["nurse"]  # nothing for their roles, no tracker, nothing followed
    session.commit()
    assert digest.deliver_digests(SUNDAY, send=send) == 0 and sent == []
    session.refresh(prefs)
    assert prefs.digest_sent_on is not None  # looked at this week: not again today


def test_the_digests_own_link_switches_only_the_digest_off(session):
    user, prefs, _ = _setup(session)
    with TestClient(app) as c:
        page = c.get("/api/alerts/unsubscribe", params={"token": "tok-d", "what": "digest"})
        assert "Stop the weekly digest?" in page.text
        session.refresh(prefs)
        assert prefs.weekly_digest is not False  # the link's page changes nothing
        assert c.post("/api/alerts/unsubscribe", params={"token": "tok-d", "what": "digest"}).json() == {"ok": True}
    session.expire_all()
    assert session.get(UserPrefs, prefs.id).weekly_digest is False
    assert digest.deliver_digests(SUNDAY, send=lambda u, c: True) == 0
