"""A posting's own apply-by date (Job.valid_through): parsed, stored, refreshed, closed on, and shown."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.models import Company, Job, JobEvent
from app.pipeline.poller import close_past_deadline, process_company, sane_deadline
from app.prefs import get_prefs
from app.sources import NormalizedJob
from app.sources.base import parse_deadline

DESC = "Join our team to build reliable distributed backend systems in Python and Go for millions of users worldwide."
UTC = timezone.utc


def nj(ext_id, valid_through=None, title="Software Engineer"):
    return NormalizedJob(external_id=ext_id, title=title, url=f"https://x/{ext_id}", locations=["New York, NY"],
                         description=DESC, valid_through=valid_through)


def board(session, ats="greenhouse", now=None):
    company = Company(name=f"Acme {ats}", ats=ats, slug=f"acme-{ats}", last_ok_at=now)
    session.add(company)
    session.flush()
    return company


def test_parse_deadline_reads_a_day_as_noon_utc_and_keeps_a_real_time():
    noon = datetime(2026, 12, 31, 12, tzinfo=UTC)
    for value in ("2026-12-31", "2026-12-31T00:00:00", "2026-12-31T00:00:00-05:00", "2026-12-31T23:59:59.000Z",
                  "2026-12-31 23:59:00", "12/31/2026", datetime(2026, 12, 31, tzinfo=UTC)):
        assert parse_deadline(value) == noon, value
    assert parse_deadline("2026-12-31T17:00:00-05:00") == datetime(2026, 12, 31, 22, tzinfo=UTC)
    assert parse_deadline(int(datetime(2026, 12, 31, 15, 31, tzinfo=UTC).timestamp() * 1000)) == \
        datetime(2026, 12, 31, 15, 31, tzinfo=UTC)
    # Midnight in a US zone or India's, written in UTC (iCIMS, Jibe; SuccessFactors' Java dates)
    assert parse_deadline("2027-02-02T05:00:00.000Z") == datetime(2027, 2, 2, 12, tzinfo=UTC)
    assert parse_deadline("2027-02-02T05:00:00+0000") == datetime(2027, 2, 2, 12, tzinfo=UTC)
    assert parse_deadline("Tue Dec 15 18:30:00 UTC 2026") == datetime(2026, 12, 16, 12, tzinfo=UTC)
    assert parse_deadline("Mon Jan 04 23:00:00 UTC 2027") == datetime(2027, 1, 5, 12, tzinfo=UTC)
    assert parse_deadline("2026-12-26T11:26:35+00:00") == datetime(2026, 12, 26, 11, 26, 35, tzinfo=UTC)  # Remotive
    for junk in (None, "", "soon", "2026-13-45", True):
        assert parse_deadline(junk) is None


def test_placeholder_and_impossible_deadlines_are_dropped(now):
    assert sane_deadline(datetime(2099, 12, 31, 12, tzinfo=UTC), now) is None
    assert sane_deadline(now - timedelta(days=346), now) is None  # long before we saw the job
    assert sane_deadline(now + timedelta(days=30), now, posted_at=now + timedelta(days=60)) is None  # before posting
    assert sane_deadline(now + timedelta(days=30), now) == now + timedelta(days=30)
    assert sane_deadline(now - timedelta(days=5), now) == now - timedelta(days=5)  # passed, but believable
    # iCIMS's default: the posting date + 1 year
    assert sane_deadline(now + timedelta(days=330), now, posted_at=now - timedelta(days=35)) is None
    assert sane_deadline(now + timedelta(days=250), now, posted_at=now - timedelta(days=115)) is None


def test_adapters_read_the_deadline():
    from app.sources.greenhouse import _job
    from app.sources.jazzhr import _from_url, _with_details
    from app.sources import ADAPTERS

    gh = _job({"id": 1, "title": "Engineer", "absolute_url": "u", "location": {"name": "NYC"},
               "application_deadline": "2026-12-20"})
    assert gh.valid_through == datetime(2026, 12, 20, 12, tzinfo=UTC)
    page = ('<script type="application/ld+json">{"@type": "JobPosting", "title": "Data Analyst", '
            '"validThrough": "2027-01-28", "description": "x"}</script>')
    jz = _with_details(_from_url("acme", "job_1", "data-analyst"), page)
    assert jz.valid_through == datetime(2027, 1, 28, 12, tzinfo=UTC)
    ph = ADAPTERS["phenom"]._summary("jobs.acme.com", "us", "en", {
        "jobId": "9", "title": "Engineer", "postingEndDate": "2026-12-04T12:59:00", "city": "Austin"})
    assert ph.valid_through == datetime(2026, 12, 4, 12, 59, tzinfo=UTC)


def test_new_job_stores_its_deadline_and_a_moved_one_is_refreshed_with_last_seen(session, now):
    company, prefs = board(session, now=now), get_prefs(session)
    first = datetime(2026, 11, 20, 12, tzinfo=UTC)
    [job] = process_company(session, company, [nj("1", first)], prefs, now)
    assert job.valid_through == first
    moved = datetime(2026, 12, 15, 12, tzinfo=UTC)
    process_company(session, company, [nj("1", moved)], prefs, now + timedelta(hours=1))
    assert job.valid_through == first  # last_seen_at is fresh: nothing rewritten
    process_company(session, company, [nj("1", moved)], prefs, now + timedelta(days=2))
    assert job.valid_through == moved
    process_company(session, company, [nj("1")], prefs, now + timedelta(days=4))
    assert job.valid_through == moved  # an adapter that reads it only for new jobs never clears it


def test_deadline_closes_aggregator_jobs_and_jobs_of_boards_we_cant_read(session, now):
    prefs = get_prefs(session)
    agg = board(session, "jsearch", now)
    complete = board(session, "greenhouse", now)
    failing = board(session, "lever", now - timedelta(days=3))  # no good fetch for days (a block, an outage)
    passed = datetime(2026, 11, 1, 12, tzinfo=UTC)  # Nov 1; now is Nov 3
    [a] = process_company(session, agg, [nj("a", passed)], prefs, now)
    [c] = process_company(session, complete, [nj("c", passed)], prefs, now)
    [f] = process_company(session, failing, [nj("f", passed)], prefs, now)
    failing.last_ok_at = now - timedelta(days=3)
    [later] = process_company(session, agg, [nj("a", passed), nj("later", now + timedelta(days=9))], prefs, now)
    session.commit()

    out = close_past_deadline(session, now)
    assert out == {"closed": 2, "still_listed": 1}
    session.expire_all()
    assert a.closed_at == now and f.closed_at == now
    assert c.closed_at is None  # its working, complete board still lists it: it shows "Apply-by date passed"
    assert later.closed_at is None
    [event] = session.query(JobEvent).filter_by(job_id=a.id, kind="closed").all()
    assert event.detail == "its apply-by date (Nov 01, 2026) has passed"

    # Listed again by the aggregator with the same passed date: it stays closed (no reopen flapping)...
    process_company(session, agg, [nj("a", passed)], prefs, now + timedelta(hours=1))
    session.expire_all()
    assert a.closed_at == now
    # ...but a moved date reopens it, with the new date.
    moved = now + timedelta(days=10)
    process_company(session, agg, [nj("a", moved)], prefs, now + timedelta(hours=2))
    session.expire_all()
    assert a.closed_at is None and a.valid_through == moved


def test_deadline_waits_until_the_day_is_over_in_the_us(session, now):
    prefs = get_prefs(session)
    agg = board(session, "jsearch", now)
    day = parse_deadline("2026-11-03")  # today
    [job] = process_company(session, agg, [nj("1", day)], prefs, now)
    session.commit()
    end_of_day_pacific = datetime(2026, 11, 4, 8, tzinfo=UTC)
    assert close_past_deadline(session, end_of_day_pacific - timedelta(minutes=1))["closed"] == 0
    assert close_past_deadline(session, end_of_day_pacific + timedelta(minutes=1))["closed"] == 1


def test_deadline_close_reads_only_the_partial_index(session, now):
    plan = " ".join(str(r[-1]) for r in session.execute(text(
        "EXPLAIN QUERY PLAN SELECT id, company_id, valid_through FROM jobs INDEXED BY ix_jobs_open_deadline "
        "WHERE closed_at IS NULL "
        "AND valid_through IS NOT NULL AND valid_through < :c ORDER BY valid_through"), {"c": "2026-11-01"}))
    assert "COVERING INDEX ix_jobs_open_deadline" in plan, plan


def test_api_returns_the_deadline(session, now):
    from fastapi.testclient import TestClient

    from app.main import app
    from tests.conftest import sign_up

    company, prefs = board(session, now=now), get_prefs(session)
    process_company(session, company, [nj("1", datetime(2026, 12, 31, 12, tzinfo=UTC))], prefs, now)
    session.commit()
    job_id = session.query(Job.id).scalar()
    with TestClient(app) as client:
        sign_up(client)
        detail = client.get(f"/api/jobs/{job_id}").json()
    assert detail["valid_through"].startswith("2026-12-31T12:00:00")
