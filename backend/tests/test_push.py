"""Phone notifications: VAPID signing (app/webpush.py), subscriptions (app/push_api.py) and sending
(pipeline/push.py). No test calls a real push service: sending is replaced by a fake."""
import json
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_up
from tests.test_poller import nj

from app import webpush
from app.main import app
from app.models import Company, PushNote, PushSubscription, User
from app.pipeline import push
from app.pipeline.poller import process_company
from app.prefs import get_prefs

FCM = "https://fcm.googleapis.com/fcm/send/abc123"


@pytest.fixture(autouse=True)
def fixed_key(monkeypatch):
    """A key made in memory: the tests never write vapid.json."""
    d = secrets.randbelow(webpush.N - 1) + 1
    monkeypatch.setattr(webpush, "_KEY", {"d": d, "public": webpush.b64url(webpush.public_bytes(d))})


def test_vapid_jwt_is_a_valid_es256_signature_for_the_push_service():
    key = webpush.keys()
    jwt = webpush.vapid_jwt(key["d"], FCM, "https://freshjobs.example", now=1_000_000)
    head, claims, sig = jwt.split(".")
    assert json.loads(webpush.b64url_decode(head)) == {"typ": "JWT", "alg": "ES256"}
    body = json.loads(webpush.b64url_decode(claims))
    assert body["aud"] == "https://fcm.googleapis.com" and body["exp"] == 1_000_000 + 12 * 3600
    public = webpush.b64url_decode(key["public"])
    assert len(public) == 65 and public[0] == 4
    assert webpush.verify(public, f"{head}.{claims}".encode(), webpush.b64url_decode(sig))
    assert not webpush.verify(public, f"{head}.{claims}x".encode(), webpush.b64url_decode(sig))


def test_only_browser_push_services_can_be_subscribed(session):
    with TestClient(app) as c:
        sign_up(c)
        assert c.post("/api/push/subscribe", json={"endpoint": "https://evil.example/x"}).status_code == 400
        assert c.post("/api/push/subscribe", json={"endpoint": "http://fcm.googleapis.com/x"}).status_code == 400
        r = c.post("/api/push/subscribe", json={"endpoint": FCM, "keys": {"p256dh": "k", "auth": "a"},
                                                "device": "Android phone"})
        assert r.status_code == 200 and r.json()["push_alerts"] is True
        assert [d["device"] for d in r.json()["devices"]] == ["Android phone"]
        import hashlib  # the page compares this hash with its own subscription: is *this* browser one of them?
        assert r.json()["devices"][0]["endpoint_key"] == hashlib.sha256(FCM.encode()).hexdigest()[:16]
        assert c.get("/api/push/key").json()["public_key"] == webpush.keys()["public"]
        assert c.post("/api/push/unsubscribe", json={"endpoint": FCM}).json()["devices"] == []


def _subscribed_user_with_new_job(session, now):
    user = User(email="p@example.com", password_hash="x", unsubscribe_token="tok-p")
    session.add(user)
    session.flush()
    prefs = get_prefs(session, user.id)
    prefs.include_keywords, prefs.exclude_keywords = ["data engineer"], []
    prefs.push_alerts, prefs.push_watermark = True, now - timedelta(minutes=30)
    session.add(PushSubscription(user_id=user.id, endpoint=FCM))
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    process_company(session, acme, [], prefs, now - timedelta(hours=2))  # baseline poll
    process_company(session, acme, [nj("1", "Data Engineer", "Austin, TX", "Build pipelines in Python and SQL.")],
                    prefs, now - timedelta(minutes=5))
    session.commit()
    return user


def test_a_new_job_is_pushed_once_and_the_phone_reads_what_to_show(session):
    now = datetime(2026, 12, 15, 17, tzinfo=timezone.utc)  # noon Eastern
    user = _subscribed_user_with_new_job(session, now)
    sent = []
    fake = lambda endpoint, **kw: sent.append(endpoint) or 201  # noqa: E731
    assert push.deliver_push(now, send=fake) == 1 and sent == [FCM]
    note = session.query(PushNote).filter_by(user_id=user.id).one()
    assert note.title == "New job: Data Engineer" and "Acme" in note.body and note.url.startswith("/?job=")
    assert push.deliver_push(now + timedelta(minutes=5), send=fake) == 0  # nothing new: no second push
    assert len(sent) == 1


def test_quiet_nights_hold_pushes_until_morning(session):
    night = datetime(2026, 12, 15, 5, tzinfo=timezone.utc)  # midnight Eastern
    _subscribed_user_with_new_job(session, night)
    sent = []
    fake = lambda endpoint, **kw: sent.append(endpoint) or 201  # noqa: E731
    assert push.deliver_push(night, send=fake) == 0 and sent == []
    assert push.deliver_push(night.replace(hour=12), send=fake) == 1  # 7 AM Eastern


def test_a_subscription_the_push_service_calls_gone_is_removed(session):
    now = datetime(2026, 12, 15, 17, tzinfo=timezone.utc)
    user = _subscribed_user_with_new_job(session, now)
    assert push.deliver_push(now, send=lambda endpoint, **kw: 410) == 0
    assert session.query(PushSubscription).filter_by(user_id=user.id).count() == 0


def test_latest_note_is_what_the_service_worker_shows(session):
    with TestClient(app) as c:
        sign_up(c)
        generic = c.get("/api/push/latest").json()
        assert generic["url"] == "/" and generic["title"]
        uid = session.query(User).one().id
        session.add(PushNote(user_id=uid, title="2 new jobs for you", body="A at B; C at D", url="/"))
        session.commit()
        assert c.get("/api/push/latest").json()["title"] == "2 new jobs for you"


def test_several_new_jobs_make_one_summary_note():
    class J:
        def __init__(self, i):
            self.id, self.title, self.company_name, self.places, self.remote, self.location = i, f"Role {i}", "Co", [], True, ""
    title, body, url, posts = push.note_for([J(i) for i in range(5)])
    assert title == "5 new jobs for you" and body.endswith("and 2 more") and url == "/" and posts is None


def test_a_one_job_note_carries_the_past_day_hiring_posts_search(session):
    from datetime import datetime, timezone

    class J:
        id, title, company_name, places, remote, location = 7, "Senior Data Engineer", "Acme, Inc.", [], True, ""
        first_seen_at = datetime.now(timezone.utc)
    title, body, url, posts = push.note_for([J()])
    assert url == "/?job=7" and "linkedin.com/search/results/content" in posts and "past-24h" in posts
    assert "Acme" in posts and "Inc" not in posts
    with TestClient(app) as c:
        sign_up(c)
        uid = session.query(User).one().id
        session.add(PushNote(user_id=uid, title=title, body=body, url=url, posts_url=posts))
        session.commit()
        assert c.get("/api/push/latest").json()["posts_url"] == posts


def test_hiring_posts_window_follows_the_jobs_age():
    from datetime import datetime, timedelta, timezone

    from app.recruiters import post_window

    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    assert post_window(now - timedelta(hours=5), now) == "past-24h"
    assert post_window(now - timedelta(days=4), now) == "past-week"
    assert post_window(now - timedelta(days=30), now) == "past-month"
    assert post_window(None, now) == "past-month"
