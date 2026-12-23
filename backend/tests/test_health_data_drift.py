"""Salary sanity and per-platform drift of derived fields (health.check_salaries, health.check_derived_drift), on
made-up jobs."""

from datetime import datetime, timedelta, timezone

import pytest

from app import health
from app.health import Check
from app.pipeline.pay import pay_problem, pay_ranges

# ---- reading pay from descriptions -------------------------------------------------------------------------------


@pytest.mark.parametrize("text, low, high, unit", [
    ("The salary range for this role is $120,000 - $150,000 per year.", 120_000, 150_000, "year"),
    ("Pay: $45.00 – $55.00 per hour", 45, 55, "hour"),
    ("Base pay $120K-$150K", 120_000, 150_000, None),
    ("Compensation: $120 - $150K annually", 120_000, 150_000, "year"),
    ("Salary Range: USD $95,000 to $110,000", 95_000, 110_000, None),
    ("Hourly rate: $30 to $40", 30, 40, "hour"),
    ("We pay $25/hr", 25, 25, "hour"),
])
def test_pay_ranges_are_read_with_their_unit(text, low, high, unit):
    (p,) = pay_ranges(text)
    assert (p.low, p.high, p.unit) == (low, high, unit) and p.problem is None


@pytest.mark.parametrize("text", [
    "We raised $40 million to $50 million in Series B funding last year.",
    "Annual revenue of over $6 billion.",
    "Tuition reimbursement up to $5,250 per year.",
    "This position includes location pay of $4,150 per year.",
    "GPS will contribute ($850 per EE annually / $1750 per family annually).",
    "Bring $20 - $30 to the team lunch.",  # no pay word near it
])
def test_money_that_is_not_the_jobs_pay_is_left_out(text):
    assert pay_problem(text) == ([], None) or not pay_problem(text)[1]


@pytest.mark.parametrize("text, problem", [
    ("Pay range: $5,000 - $6,000 per year", "under $10,000 a year"),
    ("Salary: $150,000 - $120,000 per year", "low above high"),
    ("Salary: $120,000 - $150,000 per hour", "a salary-sized figure per hour"),
    ("Annual salary: $45 - $55 per year", "an hourly-sized figure per year"),
    ("Salary range: $60,000-$75,000k DOE", "over $2,000,000 a year"),
])
def test_implausible_pay_says_why(text, problem):
    assert pay_problem(text)[1] == problem


def test_one_odd_figure_beside_a_sound_range_is_not_implausible():
    text = "Salary $120,000 - $150,000 per year. Daily meal rate: $5 - $10 per day."
    found, problem = pay_problem(text)
    assert len(found) == 2 and problem is None


# ---- the salary check ---------------------------------------------------------------------------------------------


def _feed(session, per_platform: dict[str, list[str]]):
    from app.models import Company, Job

    now = datetime.now(timezone.utc)
    n = 0
    for ats, descriptions in per_platform.items():
        c = Company(name=f"{ats} co", ats=ats, slug=f"{ats}-co", enabled=True)
        session.add(c)
        session.flush()
        for d in descriptions:
            n += 1
            session.add(Job(company_id=c.id, external_id=str(n), title=f"Engineer {n}", url=f"https://x/{n}",
                            description=d, described=True, company_name=c.name, company_key=c.name.lower(),
                            location="Austin, TX", us_eligible=True, fingerprint=f"f{n}", first_seen_at=now,
                            last_seen_at=now))
    session.commit()
    return health._feed_sample(session)


def test_salaries_ok_with_a_few_employer_typos(session):
    good = ["Salary: $120,000 - $150,000 per year."] * 150
    rows = _feed(session, {"greenhouse": good + ["Salary: $141,000-$208,00 a year"] * 2, "lever": good})
    check = health.check_salaries(session, rows)
    assert check.level == "ok" and "302 of the newest 302" in check.detail and "2 of them implausible" in check.detail


def test_a_platform_whose_pay_is_mostly_implausible_is_named(session):
    """A conversion bug on one platform (every figure an hourly one stored per year, say) warns and names it, even
    while the feed as a whole stays under the overall share."""
    rows = _feed(session, {"greenhouse": ["Salary: $120,000 - $150,000 per year."] * 400,
                           "icims": ["Annual salary: $45 - $55 per year"] * 25 + ["Pay: $50/hr"] * 5})
    check = health.check_salaries(session, rows)
    assert check.level == "warn" and "mostly implausible on: icims (25 of 30)" in check.detail
    assert check.data["platforms"] == [["icims", 25, 30]]


def test_many_implausible_salaries_across_platforms_warn(session):
    bad, good = ["Salary: $150,000 - $120,000 per year."], ["Salary: $120,000 - $150,000 per year."]
    rows = _feed(session, {"greenhouse": good * 90 + bad * 9, "lever": good * 90 + bad * 9})
    check = health.check_salaries(session, rows)
    assert check.level == "warn" and "18 of them implausible" in check.detail and "(9%" in check.detail


def test_jobs_with_no_pay_text_are_fine(session):
    rows = _feed(session, {"greenhouse": ["Build things."] * 50})
    check = health.check_salaries(session, rows)
    assert check.level == "ok" and check.detail.startswith("0 of the newest 50")


# ---- per-platform drift of derived fields -------------------------------------------------------------------------


def _jobs(session, ats: str, n: int, age: timedelta, *, described=True, place=True, posted=True, it_role="tech",
          baseline=False, gap_days=None):
    from app.models import Company, Job, JobLocation

    c = session.query(Company).filter_by(ats=ats).first()
    if c is None:
        c = Company(name=f"{ats} co", ats=ats, slug=f"{ats}-co", enabled=True)
        session.add(c)
        session.flush()
    at = datetime.now(timezone.utc) - age
    start = session.query(Job).count()
    for i in range(start, start + n):
        j = Job(company_id=c.id, external_id=f"{ats}{i}", title=f"Engineer {i}", url=f"https://x/{ats}/{i}",
                description="text" * 30 if described else "", described=described, it_role=it_role,
                posted_at=at if posted else None, baseline=baseline, fingerprint=f"{ats}{i}", first_seen_at=at,
                last_seen_at=at, listed_earliest=at - timedelta(days=gap_days) if gap_days else None)
        session.add(j)
        session.flush()
        if place:
            session.add(JobLocation(job_id=j.id, country="US", state="TX", city="Austin"))
    session.commit()


def test_a_platform_that_stops_filling_a_field_warns(session):
    """Greenhouse's new jobs had descriptions and places all week; today none do (its JSON changed). Lever is as
    usual. The warning names the platform and both fields."""
    _jobs(session, "greenhouse", 100, timedelta(days=3))
    _jobs(session, "greenhouse", 60, timedelta(hours=5), described=False, place=False)
    _jobs(session, "lever", 100, timedelta(days=3))
    _jobs(session, "lever", 60, timedelta(hours=5))
    check = health.check_derived_drift(session, datetime.now(timezone.utc))
    assert check.level == "warn" and check.data["platforms"] == ["greenhouse"]
    assert {d["field"] for d in check.data["drops"]} == {"described", "place"}
    assert "greenhouse a description on 0% of 60 (usually 100%)" in check.detail


def test_a_non_it_description_dropped_on_purpose_still_counts_as_described(session):
    """poller.drop_description_if_not_it turns described 1 into NULL: the job came with a description."""
    _jobs(session, "lever", 100, timedelta(days=3))
    _jobs(session, "lever", 60, timedelta(hours=5), described=None, it_role="other")
    assert health.check_derived_drift(session, datetime.now(timezone.utc)).level == "ok"


def test_a_burst_of_non_it_jobs_waiting_for_descriptions_does_not_warn(session):
    """Starbucks' Eightfold board posted 1,119 store jobs at once (2026-12-13); the adapter reads 300 descriptions a
    fetch, so most waited for enrichment. Non-IT jobs never show in the feed: not a broken adapter."""
    _jobs(session, "eightfold", 100, timedelta(days=3))
    _jobs(session, "eightfold", 50, timedelta(hours=5))
    _jobs(session, "eightfold", 200, timedelta(hours=4), described=False, it_role="other")
    assert health.check_derived_drift(session, datetime.now(timezone.utc)).level == "ok"


def test_a_board_catching_up_after_days_without_a_check_does_not_warn(session):
    """Koch's and NVA's Avature boards failed for a week; the day after the fix they saved 1,113 jobs read from
    search pages, which carry no date. Jobs found after a gap of over a day are a catch-up, not drift."""
    _jobs(session, "avature", 100, timedelta(days=3))
    _jobs(session, "avature", 60, timedelta(hours=5), posted=False, gap_days=7)
    assert health.check_derived_drift(session, datetime.now(timezone.utc)).level == "ok"
    _jobs(session, "avature", 60, timedelta(hours=4), posted=False, gap_days=0.02)  # a usual gap: still drift
    assert health.check_derived_drift(session, datetime.now(timezone.utc)).level == "warn"


def test_small_samples_first_scans_and_fields_never_filled_do_not_warn(session):
    # Too few new jobs today to judge.
    _jobs(session, "ashby", 100, timedelta(days=3))
    _jobs(session, "ashby", 10, timedelta(hours=5), described=False)
    # A new board's first scan (baseline) has no dates by design; it isn't the adapter breaking.
    _jobs(session, "workday", 100, timedelta(days=3))
    _jobs(session, "workday", 60, timedelta(hours=5))
    _jobs(session, "workday", 200, timedelta(hours=5), posted=False, described=False, baseline=True)
    # A platform that never gives a posting date (Pinpoint) can't drop.
    _jobs(session, "pinpoint", 100, timedelta(days=3), posted=False)
    _jobs(session, "pinpoint", 60, timedelta(hours=5), posted=False)
    check = health.check_derived_drift(session, datetime.now(timezone.utc))
    assert check.level == "ok" and check.data["compared"] == 2


def test_a_mild_dip_does_not_warn(session):
    _jobs(session, "successfactors", 100, timedelta(days=3))
    _jobs(session, "successfactors", 42, timedelta(hours=5))
    _jobs(session, "successfactors", 18, timedelta(hours=5), place=False)  # 70% placed against 100%
    assert health.check_derived_drift(session, datetime.now(timezone.utc)).level == "ok"


def test_drift_during_a_platform_outage_is_part_of_that_alert():
    checks = [Check("job platforms", "warn", "most boards failing on: workday", {"platforms": [["workday", 10, 9]]}),
              Check("derived fields", "warn", "x", {"platforms": ["workday"]})]
    assert health._one_alert_per_incident(checks)[1].level == "ok"
    checks = [Check("job platforms", "warn", "most boards failing on: workday", {"platforms": [["workday", 10, 9]]}),
              Check("derived fields", "warn", "x", {"platforms": ["greenhouse"]})]
    assert health._one_alert_per_incident(checks)[1].level == "warn"
