"""Removing jobs from your own feed (like LinkedIn's "Not interested"): one job, or every job of an employer from
every source; undo; the restore list; and removed jobs never reach alerts or Apply today."""

from datetime import timedelta

from fastapi.testclient import TestClient

from tests.conftest import sign_up
from tests.test_api import client, nj, titles  # noqa: F401  (client is a fixture)

from app.main import app
from app.models import Activity, ApplyPick, Company, User
from app.pipeline import alerts
from app.pipeline.poller import process_company
from app.prefs import get_prefs


def _id(client, q):  # noqa: F811
    return client.get("/api/jobs", params={"q": q, "related": False, "hide_no_sponsor": False}).json()["items"][0]["id"]


def test_remove_one_job_then_undo(client):  # noqa: F811
    jid = _id(client, "mainframe")
    got = client.post(f"/api/jobs/{jid}/hide", json={"reason": "not_a_fit"}).json()
    assert got["reason"] == "not_a_fit" and not got["employer"]
    assert titles(client.get("/api/jobs", params={"q": "mainframe"})) == []
    assert titles(client.get("/api/jobs", params={"q": "mainframe", "sort": "posted"})) == []
    assert titles(client.get("/api/jobs", params={"q": "mainframe", "hide_removed": False})) == ["Mainframe Programmer"]
    assert client.get(f"/api/jobs/{jid}").json()["removed"] == {"reason": "not_a_fit", "employer": False}
    listed = client.get("/api/hidden").json()
    assert [j["title"] for j in listed["jobs"]] == ["Mainframe Programmer"] and listed["employers"] == []
    client.delete(f"/api/jobs/{jid}/hide")
    assert titles(client.get("/api/jobs", params={"q": "mainframe"})) == ["Mainframe Programmer"]
    assert client.get(f"/api/jobs/{jid}").json()["removed"] is None
    assert client.post(f"/api/jobs/{jid}/hide", json={"reason": "bogus"}).json()["reason"] == "not_interested"


def test_remove_an_employer_from_every_source(client, session, now):  # noqa: F811
    other = Company(name="Adzuna", ats="themuse", slug="us")
    beta = Company(name="Beta", ats="lever", slug="beta")
    session.add_all([other, beta])
    session.flush()
    prefs = get_prefs(session)
    for c in (other, beta):
        process_company(session, c, [], prefs, now - timedelta(hours=1))
    process_company(session, other, [nj("x1", "Cloud Architect", "Denver, CO", company_name="Acme")], prefs, now)
    process_company(session, beta, [nj("b1", "Data Analyst", "Austin, TX")], prefs, now)
    session.commit()
    before = set(titles(client.get("/api/jobs", params={"hide_no_sponsor": False})))
    assert {"Cloud Architect", "Mainframe Programmer"} <= before
    jid = _id(client, "mainframe")
    client.post(f"/api/jobs/{jid}/hide", json={"employer": True})
    after = titles(client.get("/api/jobs", params={"hide_no_sponsor": False}))
    assert "Cloud Architect" not in after and "Mainframe Programmer" not in after  # Acme's jobs from every source
    assert after == ["Data Analyst"]  # Beta's stays
    assert client.get("/api/jobs", params={"hide_no_sponsor": False}).json()["total"] == 1  # the count agrees
    emp = client.get("/api/hidden").json()["employers"]
    assert [e["name"] for e in emp] == ["Acme"] and emp[0]["open_jobs"] >= 2
    client.delete(f"/api/hidden/employers/{emp[0]['key']}")
    assert set(titles(client.get("/api/jobs", params={"hide_no_sponsor": False}))) == before
    assert client.get("/api/hidden").json() == {"jobs": [], "employers": [], "total_jobs": 0}


def test_removed_jobs_skip_alerts_and_apply_today_and_spam_is_reported(client, session, now):  # noqa: F811
    jid = _id(client, "data analyst")
    user = session.query(User).first()
    session.add(ApplyPick(user_id=user.id, job_id=jid, day=now.date(), status="ready", created_at=now))
    session.commit()
    prefs = get_prefs(session, user.id)
    since = now - timedelta(days=1)
    assert jid in [j.id for j in alerts.jobs_for(session, user, prefs, now, since=since)]
    client.post(f"/api/jobs/{jid}/hide", json={"reason": "spam"})
    session.expire_all()
    assert jid not in [j.id for j in alerts.jobs_for(session, user, prefs, now, since=since)]
    pick = session.query(ApplyPick).filter(ApplyPick.job_id == jid).one()
    assert pick.status == "skipped"
    assert session.query(Activity).filter(Activity.kind == "job_reported").count() == 1


def test_removals_are_per_user(client, session, now):  # noqa: F811
    jid = _id(client, "mainframe")
    client.post(f"/api/jobs/{jid}/hide", json={"employer": True})
    with TestClient(app) as other:
        sign_up(other, "second@example.com")
        assert "Mainframe Programmer" in titles(other.get("/api/jobs", params={"q": "mainframe"}))
        assert other.delete("/api/hidden/employers/acme").status_code == 404
