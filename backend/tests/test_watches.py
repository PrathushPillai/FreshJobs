"""Following employers and saved searches (app/watch_api.py, pipeline/watches.py). Nothing real is sent: email and
push are fakes."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_up
from tests.test_poller import nj

from app.main import app
from app.models import Company, Job, PushSubscription, User, Watch
from app.notify import email as email_mod
from app.pipeline import watches
from app.pipeline.poller import process_company
from app.prefs import get_prefs

FCM = "https://fcm.googleapis.com/fcm/send/abc123"


@pytest.fixture
def smtp_on(monkeypatch):
    monkeypatch.setattr(email_mod, "smtp_configured", lambda: True)


def _board(session, name, slug, prefs, then):
    b = Company(name=name, ats="greenhouse", slug=slug)
    session.add(b)
    session.flush()
    process_company(session, b, [], prefs, then)  # baseline: existing jobs never alert
    return b


def _user(session, email="w@example.com"):
    u = User(email=email, password_hash="x", unsubscribe_token=f"tok-{email}",
             email_verified_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    session.add(u)
    session.flush()
    return u


def test_following_an_employer_and_saving_a_search_through_the_api(session):
    prefs = get_prefs(session)
    now = datetime.now(timezone.utc)
    acme = _board(session, "Acme", "acme", prefs, now - timedelta(hours=3))
    process_company(session, acme, [nj("1", "Data Engineer", "Austin, TX", "Python and SQL pipelines.")],
                    prefs, now - timedelta(hours=1))
    session.commit()
    job = session.query(Job).filter_by(external_id="1").one()
    with TestClient(app) as c:
        assert c.get("/api/watches").status_code == 401
        sign_up(c)
        assert c.get(f"/api/jobs/{job.id}/follow").json()["watch_id"] is None
        w = c.post("/api/watches", json={"kind": "employer", "job_id": job.id}).json()
        assert w["kind"] == "employer" and w["name"] == "Acme" and w["email"] and w["push"]
        assert c.post("/api/watches", json={"kind": "employer", "job_id": job.id}).json()["id"] == w["id"]  # once
        assert c.get(f"/api/jobs/{job.id}/follow").json()["watch_id"] == w["id"]
        assert c.post("/api/watches", json={"kind": "search", "query": "limit=50&offset=0"}).status_code == 400
        s = c.post("/api/watches", json={"kind": "search", "name": "Data engineer in Texas",
                                         "query": "q=data+engineer&states=TX&limit=50&offset=0&sort=match"}).json()
        assert s["query"] == "q=data+engineer&states=TX"  # paging and sort dropped
        assert c.patch(f"/api/watches/{s['id']}", json={"email": False}).json()["email"] is False
        assert [x["id"] for x in c.get("/api/watches").json()] == [s["id"], w["id"]]
        assert c.delete(f"/api/watches/{w['id']}").json() == {"ok": True}
        assert c.delete(f"/api/watches/{w['id']}").status_code == 404
    with TestClient(app) as other:
        sign_up(other, email="other@example.com")
        assert other.patch(f"/api/watches/{s['id']}", json={"push": False}).status_code == 404  # not theirs


def test_a_followed_employer_sends_each_new_it_job_once_by_email_and_phone(session, smtp_on):
    now = datetime.now(timezone.utc)
    prefs = get_prefs(session)
    acme = _board(session, "Acme", "acme", prefs, now - timedelta(hours=3))
    user = _user(session)
    session.add(PushSubscription(user_id=user.id, endpoint=FCM))
    session.add(Watch(user_id=user.id, kind="employer", company_key=acme.jobs[0].company_key if acme.jobs else "acme",
                      name="Acme", created_at=now - timedelta(hours=2), watermark=now - timedelta(hours=2)))
    session.commit()
    # any title counts (not just the user's roles), but not clearly non-IT jobs
    process_company(session, acme, [nj("1", "Firmware Engineer", "Austin, TX", "C and embedded Linux."),
                                    nj("2", "Cashier", "Austin, TX", "Ring up customers at the store.")],
                    prefs, now - timedelta(minutes=10))
    session.commit()
    key = session.query(Job).filter_by(external_id="1").one().company_key
    session.query(Watch).update({"company_key": key})
    session.commit()
    mails, pushes = [], []
    fake_mail = lambda u, found: mails.append([(w.name, [j.title for j in js]) for w, js in found]) or True  # noqa: E731
    fake_push = lambda endpoint, **kw: pushes.append(endpoint) or 201  # noqa: E731
    assert watches.deliver_watches(now, send=fake_push, send_email=fake_mail) == 1
    assert mails == [[("Acme", ["Firmware Engineer"])]] and pushes == [FCM]
    assert watches.deliver_watches(now + timedelta(hours=1), send=fake_push, send_email=fake_mail) == 0  # sent once
    process_company(session, acme, [nj("1", "Firmware Engineer", "Austin, TX", "C and embedded Linux."),
                                    nj("3", "Data Analyst", "Dallas, TX", "SQL and dashboards.")],
                    prefs, now + timedelta(minutes=5))
    session.commit()
    # a second new job within the gap waits, then goes out
    assert watches.deliver_watches(now + timedelta(minutes=10), send=fake_push, send_email=fake_mail) == 0
    assert watches.deliver_watches(now + timedelta(minutes=45), send=fake_push, send_email=fake_mail) == 1
    assert mails[-1] == [("Acme", ["Data Analyst"])]


def test_a_saved_search_replays_the_feeds_own_filters(session, smtp_on):
    now = datetime.now(timezone.utc)
    prefs = get_prefs(session)
    acme = _board(session, "Acme", "acme", prefs, now - timedelta(hours=3))
    user = _user(session)
    session.add(Watch(user_id=user.id, kind="search", name="Data engineer in Texas", push=False,
                      query="q=data+engineer&states=TX&countries=United+States", created_at=now - timedelta(hours=2),
                      watermark=now - timedelta(hours=2)))
    session.commit()
    process_company(session, acme, [nj("1", "Data Engineer", "Austin, TX", "Python and SQL pipelines."),
                                    nj("2", "Data Engineer", "Denver, CO", "Python and SQL pipelines."),
                                    nj("3", "Frontend Engineer", "Austin, TX", "React.")],
                    prefs, now - timedelta(minutes=10))
    session.commit()
    mails = []
    fake_mail = lambda u, found: mails.append([[j.location for j in js] for _, js in found]) or True  # noqa: E731
    assert watches.deliver_watches(now, send_email=fake_mail) == 1
    assert mails == [[["Austin, TX"]]]  # Texas only, the searched role only
    subject, text, html = email_mod.build_watch_alert(user, [(session.query(Watch).one(),
                                                              [session.query(Job).filter_by(external_id="1").one()])], now)
    assert subject.startswith("Data engineer in Texas: Data Engineer") and "what=watches" in text


def test_the_email_link_switches_watch_emails_off(session):
    user = _user(session)
    session.add(Watch(user_id=user.id, kind="search", name="x", query="q=x"))
    session.commit()
    with TestClient(app) as c:
        page = c.get(f"/api/alerts/unsubscribe?token={user.unsubscribe_token}&what=watches")
        assert page.status_code == 200 and "what=watches" in page.text
        assert session.query(Watch).one().email is True  # the page alone changes nothing
        assert c.post(f"/api/alerts/unsubscribe?token={user.unsubscribe_token}&what=watches").json() == {"ok": True}
    session.expire_all()
    assert session.query(Watch).one().email is False


def test_employers_applied_to_twice_are_suggested_for_following(session):
    prefs = get_prefs(session)
    now = datetime.now(timezone.utc)
    acme = _board(session, "Acme", "acme", prefs, now - timedelta(hours=3))
    beta = _board(session, "Beta", "beta", prefs, now - timedelta(hours=3))
    process_company(session, acme, [nj("1", "Data Engineer", "Austin, TX", "Python and SQL."),
                                    nj("2", "Data Analyst", "Austin, TX", "SQL and Tableau."),
                                    nj("3", "ML Engineer", "Austin, TX", "PyTorch.")], prefs, now - timedelta(hours=1))
    process_company(session, beta, [nj("9", "Data Engineer", "Dallas, TX", "Python and SQL.")], prefs,
                    now - timedelta(hours=1))
    session.commit()
    ids = {j.external_id: j.id for j in session.query(Job)}
    with TestClient(app) as c:
        sign_up(c)
        assert c.get("/api/watches/suggestions").json() == []
        for ext, status in (("1", "applied"), ("2", "interviewing"), ("3", "saved"), ("9", "applied")):
            assert c.post("/api/applications", json={"job_id": ids[ext], "status": status}).status_code == 201
        sug = c.get("/api/watches/suggestions").json()
        assert [(s["name"], s["applied"]) for s in sug] == [("Acme", 2)]  # a saved job isn't an application
        assert c.get(f"/api/jobs/{ids['3']}/follow").json()["applied_here"] == 2
        c.post("/api/watches", json={"kind": "employer", "job_id": sug[0]["job_id"]})
        assert c.get("/api/watches/suggestions").json() == []  # followed now
