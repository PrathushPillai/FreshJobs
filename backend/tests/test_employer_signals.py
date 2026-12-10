"""Likely cap-exempt employers, hiring momentum and stale jobs (app/employer_signals.py, 2026-12-10)."""

from datetime import date, datetime, timedelta, timezone

from app import employer_signals as es
from app.models import Company, EmployerActivity, H1BSponsor, Job


def test_cap_exempt_by_name_takes_universities_and_research_institutes_only():
    for key in ["universityofmichigan", "bostoncollege", "massachusettsinstituteoftechnology", "broadinstitute",
                "mayoclinic", "scrippsresearch", "icahnschoolofmedicineatmountsinai"]:
        assert es.cap_exempt_by_name(key), key
    for key in ["collegeboard", "universitycreditunion", "universityofphoenix", "collegehunkshaulingjunk",
                "stripe", "universityhonda", "akunacapitaluniversity", "achieversearlycollegeprep", "bncollege",
                "associationofamericanmedicalcolleges", "toyotaresearchinstitute", "revivalresearchinstitutellc",
                "hamptoninnalbanywesternaveuniversityarea", "collegenanniesaustin", ""]:
        assert not es.cap_exempt_by_name(key), key


def test_cap_exempt_by_university_industry_code(session):
    es._naics_keys.update(at=0.0)
    session.add(H1BSponsor(name="Emory", name_key="emory", filings=500, naics="611310"))
    session.add(H1BSponsor(name="Emory Hotels", name_key="emory hotels", filings=5, naics="721110"))
    session.add(H1BSponsor(name="The Citadel", name_key="citadel", filings=3, naics="611310"))  # not Citadel LLC
    session.commit()
    assert es.cap_exempt(session, "emory") and not es.cap_exempt(session, "emoryhotels")
    assert not es.cap_exempt(session, "citadel")
    es._naics_keys.update(at=0.0)


def _job(company, n, **kw):
    now = datetime.now(timezone.utc)
    defaults = dict(company=company, external_id=str(n), title="Data Engineer", url=f"u{n}", location="Boston, MA",
                    company_key="acme", first_seen_at=now, baseline=False, is_repost=False, it_role="tech",
                    fingerprint=f"f{n}")
    defaults.update(kw)
    return Job(**defaults)


def test_momentum_counts_new_it_jobs_per_week_against_the_usual_week(session):
    company = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(company)
    session.flush()
    today = date(2026, 12, 10)
    jobs = [_job(company, i) for i in range(6)]
    jobs += [_job(company, 10, baseline=True), _job(company, 11, is_repost=True), _job(company, 12, it_role="other")]
    es.record_new_jobs(session, jobs, today)
    es.record_new_jobs(session, [_job(company, 20)], today)  # a second save the same day adds to it
    session.add(EmployerActivity(company_key="acme", day=today - timedelta(days=10), new_it=4))  # the usual weeks
    session.commit()
    m = es.momentum(session, ["acme", "globex"], today)
    assert m["acme"] == {"week": 7, "usual": 1.0, "surge": True}
    assert "globex" not in m
    # A bulk load (a board's catch-up) counts as at most DAY_CAP jobs.
    session.add(EmployerActivity(company_key="bulk", day=today, new_it=1000))
    session.commit()
    assert es.momentum(session, ["bulk"], today)["bulk"]["week"] == es.DAY_CAP


def test_freshness_calls_a_job_stale_only_from_the_employers_history(session):
    company = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(company)
    session.flush()
    now = datetime.now(timezone.utc)
    es._close_cache.clear()
    # The employer's jobs usually close within about 10 days...
    for i in range(6):
        session.add(_job(company, 100 + i, title=f"Role {i}", first_seen_at=now - timedelta(days=40),
                         closed_at=now - timedelta(days=30)))
    old = _job(company, 1, first_seen_at=now - timedelta(days=90), listed_at=now - timedelta(days=90))
    new = _job(company, 2, title="ML Engineer", first_seen_at=now - timedelta(days=3), listed_at=now - timedelta(days=3))
    session.add_all([old, new])
    session.commit()
    stale = es.freshness(session, old)
    assert stale["verdict"] == "stale" and stale["usual_close_days"] == 10.0 and stale["open_days"] == 90
    assert es.freshness(session, new)["verdict"] == "active"
    # Without enough closed jobs there's no usual time, and age alone never makes a job stale.
    es._close_cache.clear()
    other = Company(name="Globex", ats="lever", slug="globex")
    session.add(other)
    session.flush()
    lone = _job(other, 3, company_key="globex", first_seen_at=now - timedelta(days=200))
    session.add(lone)
    session.commit()
    assert es.freshness(session, lone)["verdict"] == "unknown"


def test_relisted_title_makes_a_long_open_job_stale(session):
    company = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(company)
    session.flush()
    now = datetime.now(timezone.utc)
    es._close_cache.clear()
    for i in range(3):
        session.add(_job(company, 50 + i, first_seen_at=now - timedelta(days=40 + i * 20)))
    session.commit()
    job = session.query(Job).filter_by(external_id="50").one()
    f = es.freshness(session, job)
    assert f["times_listed"] == 3 and f["verdict"] == "stale"


def test_feed_shows_cap_exempt_badge_and_filter(session):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.pipeline.poller import process_company
    from app.prefs import get_prefs
    from app.sources import NormalizedJob

    es._filter_keys.update(at=0.0)
    uni = Company(name="University of Testing", ats="greenhouse", slug="utest")
    session.add(uni)
    session.flush()
    process_company(session, uni, [NormalizedJob(external_id="u1", title="Data Engineer", url="https://x/u1",
                                                 locations=["Boston, MA"])], get_prefs(session), datetime.now(timezone.utc))
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    process_company(session, acme, [NormalizedJob(external_id="a1", title="Data Engineer", url="https://x/a1",
                                                  locations=["Boston, MA"])], get_prefs(session), datetime.now(timezone.utc))
    session.commit()
    from tests.conftest import sign_up

    with TestClient(app) as client:
        sign_up(client)
        everyone = client.get("/api/jobs", params={"hide_no_sponsor": False}).json()["items"]
        assert {j["company"]: j["cap_exempt"] for j in everyone} == {"University of Testing": True, "Acme": False}
        items = client.get("/api/jobs", params={"hide_no_sponsor": False, "cap_exempt_only": True}).json()["items"]
        assert [j["company"] for j in items] == ["University of Testing"]
        detail = client.get(f"/api/jobs/{items[0]['id']}").json()
        assert detail["cap_exempt"] and detail["freshness"]["verdict"] == "active"
    es._filter_keys.update(at=0.0)
