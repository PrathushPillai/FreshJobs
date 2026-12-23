"""Employers whose postings mostly rule sponsorship out lend a badge to their jobs we hold no description for."""
from datetime import datetime, timedelta, timezone

from app import main
from app.models import Company, EmployerSponsorStat, Job, ProbeCache
from app.pipeline import employer_sponsorship as es


def _job(session, company, i, *, described=True, no_sponsor=False, key="centene", role="tech", days=5):
    now = datetime.now(timezone.utc)
    j = Job(company_id=company.id, external_id=f"x{i}", title="Data Analyst", url=f"https://x/{i}",
            company_name="Centene", company_key=key, fingerprint=f"{key}{i}", first_seen_at=now - timedelta(days=days), it_role=role,
            described=described, no_sponsor=no_sponsor, description="d" * 200 if described else "")
    session.add(j)
    return j


def test_an_employer_that_mostly_rules_sponsorship_out_badges_its_undescribed_jobs(session):
    c = Company(name="Centene", ats="workday", slug="centene|wd5|x")
    session.add(c)
    session.flush()
    for i in range(12):
        _job(session, c, i, no_sponsor=i < 8)  # 8 of 12 described postings rule it out: 67%
    _job(session, c, 50, described=False, days=400)  # old and undescribed: no evidence, gets the badge
    _job(session, c, 51, no_sponsor=False, role="other")  # non-IT: not counted
    for i in range(20):
        _job(session, c, 100 + i, key="sponsorfriendly", no_sponsor=i < 3)  # 15%: not kept
    blank = _job(session, c, 200, described=False)
    flagged = _job(session, c, 201, described=False, no_sponsor=True)
    other = _job(session, c, 202, described=False, key="sponsorfriendly")
    read = _job(session, c, 203, described=True)
    session.commit()

    assert es.counts(session)["centene"] == [13, 8]  # job 203 counts too
    assert es.step(session, force=True)["employers"] == 1
    assert session.get(EmployerSponsorStat, "centene").rules_out == 8
    assert session.get(ProbeCache, "empsponsor:last") is not None

    assert es.signal(session, blank) == {"rules_out": 8, "described": 13, "share": 0.62}
    assert es.signal(session, flagged) is None  # its own posting already says so
    assert es.signal(session, read) is None  # a described job speaks for itself
    assert es.signal(session, other) is None  # employer under 50%
    page = main._page_signals(session, [blank, read])
    assert page[blank.id]["employer_no_sponsor"]["share"] == 0.62 and page[read.id]["employer_no_sponsor"] is None


def test_the_step_runs_once_a_night(session):
    night = datetime(2026, 12, 23, 6, tzinfo=timezone.utc)
    assert es.step(session, now=night)["employers"] == 0
    assert es.step(session, now=night) == {"skipped": True}
    assert es.step(session, now=datetime(2026, 12, 23, 15, tzinfo=timezone.utc)) == {"skipped": True}
