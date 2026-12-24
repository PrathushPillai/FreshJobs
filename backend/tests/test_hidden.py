"""Removing jobs from your own feed (like LinkedIn's "Not interested"): one job, or every job of an employer from
every source; undo; the restore list; and removed jobs never reach alerts or Apply today."""

from datetime import timedelta

from fastapi.testclient import TestClient

from tests.conftest import sign_up
from tests.test_api import client, nj, titles  # noqa: F401  (client is a fixture)

from app.main import app
from app.models import Activity, Application, ApplyPick, Company, User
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
    assert client.get("/api/hidden").json() == {"jobs": [], "employers": [], "total_jobs": 0,
                                                "learned": {"states": [], "hide_senior": False}}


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


def _more(session, now, jobs):
    """Another board's jobs, found after its first poll."""
    board = Company(name="Gamma", ats="lever", slug="gamma-" + jobs[0].external_id)
    session.add(board)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, board, [], prefs, now - timedelta(hours=1))
    process_company(session, board, jobs, prefs, now)
    session.commit()


def _ids(client, **params):  # noqa: F811
    return {j["title"]: j["id"] for j in client.get(
        "/api/jobs", params={"hide_no_sponsor": False, "limit": 100, **params}).json()["items"]}


def test_two_removals_for_location_in_one_state_offer_to_leave_it_out(client, session, now):  # noqa: F811
    _more(session, now, [nj("t1", "Cloud Engineer", "Dallas, TX"), nj("t2", "Java Developer", "Houston, TX"),
                         nj("t3", "Backend Engineer", "Remote - Austin, TX"), nj("t4", "QA Analyst", "Denver, CO")])
    ids = _ids(client)
    first = client.post(f"/api/jobs/{ids['Cloud Engineer']}/hide", json={"reason": "location"}).json()
    assert first["suggest"] is None  # once isn't a pattern
    got = client.post(f"/api/jobs/{ids['Java Developer']}/hide", json={"reason": "location"}).json()
    assert got["suggest"]["kind"] == "state" and got["suggest"]["value"] == "TX"
    assert "Texas" in got["suggest"]["label"]
    assert "Data Analyst" in _ids(client)  # nothing changes until the user accepts
    learned = client.post("/api/feed-rules", json={"kind": "state", "value": "TX"}).json()["learned"]
    assert learned["states"] == [{"code": "TX", "name": "Texas"}]
    after = _ids(client)
    assert "Data Analyst" not in after and "QA Analyst" in after  # Austin's job leaves, Denver's stays
    assert "Data Engineer" in after  # remote jobs stay
    user = session.query(User).first()
    session.expire_all()
    since = now - timedelta(days=1)
    assert "Data Analyst" not in [j.title for j in alerts.jobs_for(session, user, get_prefs(session, user.id), now, since=since)]
    # already in place: not offered again; and dropping it brings the jobs back
    client.delete(f"/api/jobs/{ids['Cloud Engineer']}/hide")
    assert client.post(f"/api/jobs/{ids['Cloud Engineer']}/hide", json={"reason": "location"}).json()["suggest"] is None
    client.delete("/api/feed-rules/state/TX")
    assert "Data Analyst" in _ids(client)
    assert client.post("/api/feed-rules", json={"kind": "state", "value": "ZZ"}).status_code == 400


def test_two_senior_removals_offer_to_hide_senior_roles(client, session, now):  # noqa: F811
    _more(session, now, [nj("s1", "Senior Data Engineer", "Boston, MA"), nj("s2", "Data Scientist", "Boston, MA")])
    ids = _ids(client)
    assert client.post(f"/api/jobs/{ids['Senior Data Engineer']}/hide", json={"reason": "seniority"}).json()["suggest"] is None
    got = client.post(f"/api/jobs/{ids['Senior Software Engineer']}/hide", json={"reason": "seniority"}).json()
    assert got["suggest"]["kind"] == "level"
    client.delete(f"/api/jobs/{ids['Senior Software Engineer']}/hide")
    assert "Senior Software Engineer" in _ids(client)
    client.post("/api/feed-rules", json={"kind": "level", "value": "senior"})
    assert "Senior Software Engineer" not in _ids(client) and "Data Scientist" in _ids(client)
    # asking for senior roles in the level filter still shows them
    assert "Senior Software Engineer" in _ids(client, exp_levels="senior")
    assert client.get("/api/hidden").json()["learned"]["hide_senior"] is True
    client.delete("/api/feed-rules/level/senior")
    assert "Senior Software Engineer" in _ids(client)


def test_the_same_role_removed_twice_offers_to_leave_it_out_of_for_you(client, session, now):  # noqa: F811
    _more(session, now, [nj("q1", "QA Engineer", "Miami, FL"), nj("q2", "Sr. QA Engineer II (Remote)", "Miami, FL")])
    ids = _ids(client)
    assert client.post(f"/api/jobs/{ids['QA Engineer']}/hide", json={"reason": "not_a_fit"}).json()["suggest"] is None
    got = client.post(f"/api/jobs/{ids['Sr. QA Engineer II (Remote)']}/hide", json={"reason": "not_interested"}).json()
    assert got["suggest"] == {"kind": "title", "value": "qa engineer", "label": "Leave “qa engineer” out of For you",
                              "count": 2, "text": "You've removed 2 “qa engineer” jobs."}
    client.post("/api/feed-rules", json={"kind": "title", "value": "qa engineer"})
    user = session.query(User).first()
    session.expire_all()
    assert "qa engineer" in get_prefs(session, user.id).exclude_keywords
    # one of the user's own roles is never offered or taken
    own = get_prefs(session, user.id).include_keywords[0]
    assert client.post("/api/feed-rules", json={"kind": "title", "value": own}).status_code == 400


def test_differently_worded_titles_sharing_a_role_offer_that_role(client, session, now):  # noqa: F811
    """"Senior Sales Engineer - Cloud Platform" and "Solutions Sales Engineer" both name "sales engineer"."""
    from app.hidden_api import _phrases

    assert _phrases("solutions sales engineer") == ["solutions sales", "sales engineer"]
    assert _phrases("head of data platform") == ["head of data", "data platform"]
    _more(session, now, [nj("s1", "Senior Sales Engineer - Cloud Platform", "Miami, FL"),
                         nj("s2", "Solutions Sales Engineer", "Miami, FL")])
    ids = _ids(client)
    first = client.post(f"/api/jobs/{ids['Senior Sales Engineer - Cloud Platform']}/hide", json={"reason": "not_a_fit"})
    assert first.json()["suggest"] is None
    got = client.post(f"/api/jobs/{ids['Solutions Sales Engineer']}/hide", json={"reason": "not_interested"}).json()
    assert got["suggest"]["value"] == "sales engineer" and got["suggest"]["count"] == 2


def test_already_applied_elsewhere_goes_in_the_tracker(client, session, now):  # noqa: F811
    jid = _id(client, "data analyst")
    got = client.post(f"/api/jobs/{jid}/hide", json={"reason": "applied"}).json()
    assert got["tracked"] is True
    app_ = session.query(Application).filter(Application.job_id == jid).one()
    assert app_.status == "applied" and app_.applied_at is not None and app_.follow_up_on is not None
    client.delete(f"/api/jobs/{jid}/hide")  # Undo takes the tracker row back out too
    session.expire_all()
    assert session.query(Application).filter(Application.job_id == jid).count() == 0


def test_a_title_rule_is_never_a_single_word_or_part_of_the_users_own_role(client, session, now):  # noqa: F811
    from app.hidden_api import too_broad

    assert too_broad("engineer", ["data engineer"]) and too_broad("analyst", [])
    assert too_broad("data engineer", ["data engineer"]) and too_broad("senior data engineers", ["data engineer"])
    assert not too_broad("qa engineer", ["data engineer", "software engineer"])
    _more(session, now, [nj("e1", "Senior Engineer II", "Miami, FL"), nj("e2", "Engineer III - Data", "Miami, FL")])
    ids = _ids(client)
    client.post(f"/api/jobs/{ids['Senior Engineer II']}/hide", json={"reason": "not_a_fit"})
    assert client.post(f"/api/jobs/{ids['Engineer III - Data']}/hide", json={"reason": "not_a_fit"}).json()["suggest"] is None
    assert client.post("/api/feed-rules", json={"kind": "title", "value": "engineer"}).status_code == 400


def test_not_an_it_job_report_from_the_admin_hides_the_title_for_everyone_and_undo_restores(client, session, now):  # noqa: F811
    from app.models import Job
    from app.pipeline import ai_titles

    beta = Company(name="Beta", ats="lever", slug="beta")
    session.add(beta)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, beta, [], prefs, now - timedelta(hours=1))
    process_company(session, beta, [nj("b1", "Production Planner", "Austin, TX"),
                                    nj("b2", "production  planner", "Denver, CO"),
                                    nj("b3", "Senior Production Planner", "Boston, MA")], prefs, now)
    session.commit()
    ai_titles._reset_cache()
    jid = session.query(Job).filter_by(external_id="b1").one().id
    session.query(Job).filter_by(external_id="b1").update({"it_role": "edge"})
    session.query(Job).filter_by(external_id="b2").update({"it_role": "edge"})
    session.query(Job).filter_by(external_id="b3").update({"it_role": "edge"})
    session.commit()
    got = client.post(f"/api/jobs/{jid}/hide", json={"reason": "not_it"}).json()  # the first account is the admin
    assert got["reason"] == "not_it" and got["hidden_same_title"] == 2 and got["suggest"] is None
    session.expire_all()
    roles = {j.external_id: j.it_role for j in session.query(Job).filter(Job.company_id == beta.id)}
    assert roles["b1"] == roles["b2"] == "other" and roles["b3"] == "edge"  # exactly that title, any case/spacing
    act = session.query(Activity).filter_by(kind="it_role_reported").one()
    assert "Production Planner" in act.detail and "hid 2" in act.detail
    assert any(r["kind"] == "it_role_reported" for r in client.get("/api/admin/overview").json()["reports"])
    # a later job with the title is hidden as it is saved
    process_company(session, beta, [nj("b1", "Production Planner", "Austin, TX"),
                                    nj("b2", "production  planner", "Denver, CO"),
                                    nj("b3", "Senior Production Planner", "Boston, MA"),
                                    nj("b4", "Production Planner", "Reno, NV")], prefs, now + timedelta(minutes=5))
    session.commit()
    assert session.query(Job).filter_by(external_id="b4").one().it_role == "other"
    client.delete(f"/api/jobs/{jid}/hide")  # undo: the rules label them again
    session.expire_all()
    assert session.query(ai_titles.ProbeCache).filter(
        ai_titles.ProbeCache.company_key.like("aip:%")).count() == 0


def test_not_an_it_job_report_from_a_user_hides_it_for_them_and_reaches_the_admin(client, session):  # noqa: F811
    from app.models import Job

    jid = _id(client, "mainframe")
    role = session.get(Job, jid).it_role
    other = TestClient(app)
    sign_up(other, "someone@example.com")
    got = other.post(f"/api/jobs/{jid}/hide", json={"reason": "not_it"}).json()
    assert got["hidden_same_title"] == 0
    session.expire_all()
    assert session.get(Job, jid).it_role == role  # nobody else's feed changes
    assert session.query(Activity).filter_by(kind="it_role_reported").count() == 1
    assert titles(client.get("/api/jobs", params={"q": "mainframe"})) == ["Mainframe Programmer"]


def test_apply_clicks_and_answers_are_recorded_for_learning(client, session):  # noqa: F811
    """The "Did you apply?" prompt (2026-12-18) records each Apply click and answer in the activity log."""
    jid = _id(client, "mainframe")
    assert client.post(f"/api/jobs/{jid}/apply-event", json={"event": "clicked"}).status_code == 200
    assert client.post(f"/api/jobs/{jid}/apply-event", json={"event": "applied"}).status_code == 200
    assert client.post(f"/api/jobs/{jid}/apply-event", json={"event": "nonsense"}).status_code == 400
    assert client.post("/api/jobs/999999/apply-event", json={"event": "clicked"}).status_code == 404
    kinds = [(a.kind, a.detail.split(" | ")[0]) for a in session.query(Activity).order_by(Activity.id)
             if a.kind.startswith("apply_")]
    assert kinds == [("apply_clicked", "clicked"), ("apply_answer", "applied")]
