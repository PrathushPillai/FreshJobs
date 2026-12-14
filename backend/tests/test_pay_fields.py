"""The pay a posting states (Job.pay_*, 2026-12-14): from the ATS's own field, else from the description."""

from app.models import Company
from app.pipeline.pay import stated_pay
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob
from app.sources.ashby import ashby_pay
from app.sources.lever import lever_pay

DESC = "Build data pipelines in Python and SQL for our analytics platform, with dbt and Airflow, for many teams."


def test_ashby_compensation_gives_the_salary_component():
    """OpenAI's Ashby job: "$266K – $385K" beside the description, not in it."""
    comp = {"compensationTierSummary": "$266K – $385K", "summaryComponents": [
        {"compensationType": "EquityPercentage", "interval": "1 YEAR", "minValue": 0.1, "maxValue": 0.2},
        {"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "USD", "minValue": 266000, "maxValue": 385000}]}
    assert ashby_pay(comp) == {"pay_min": 266000.0, "pay_max": 385000.0, "pay_period": "year", "pay_currency": "USD"}
    assert ashby_pay({"summaryComponents": [{"compensationType": "Salary", "interval": "1 HOUR", "minValue": 40,
                                             "maxValue": None, "currencyCode": "USD"}]})["pay_max"] == 40.0
    assert ashby_pay(None) == {} and ashby_pay({"summaryComponents": []}) == {}


def test_lever_salary_range():
    assert lever_pay({"currency": "USD", "interval": "per-year-salary", "min": 150000, "max": 190000}) == {
        "pay_min": 150000.0, "pay_max": 190000.0, "pay_period": "year", "pay_currency": "USD"}
    assert lever_pay(None) == {} and lever_pay({"interval": "per-year-salary"}) == {}


def test_stated_pay_from_text():
    assert stated_pay("The base pay range is $120,000 - $150,000 per year.") == (120000.0, 150000.0, "year")
    assert stated_pay("CA: $100,000-$130,000; NY: $110,000-$140,000 annually") == (100000.0, 140000.0, "year")
    assert stated_pay("Pay: $45/hr") == (45.0, 45.0, "hour")
    assert stated_pay("401(k) match up to $5,000") is None and stated_pay(None) is None


def test_saved_jobs_carry_the_ats_pay_or_the_text_pay(session, now):
    board = Company(name="Acme", ats="ashby", slug="acme")
    session.add(board)
    session.flush()
    ats = NormalizedJob(external_id="1", title="Data Engineer", url="https://x/1", locations=["Austin, TX"],
                        description=DESC + " Salary $90,000 - $100,000.", pay_min=266000, pay_max=385000,
                        pay_period="year", pay_currency="USD")
    text = NormalizedJob(external_id="2", title="Data Analyst", url="https://x/2", locations=["Austin, TX"],
                         description=DESC + " The pay range for this role is $95,000 - $120,000 per year.")
    none = NormalizedJob(external_id="3", title="Data Scientist", url="https://x/3", locations=["Austin, TX"],
                         description=DESC)
    jobs = {j.external_id: j for j in process_company(session, board, [ats, text, none], get_prefs(session), now)}
    assert (jobs["1"].pay_min, jobs["1"].pay_max, jobs["1"].pay_source) == (266000, 385000, "ats")
    assert (jobs["2"].pay_min, jobs["2"].pay_max, jobs["2"].pay_period, jobs["2"].pay_source) == (
        95000, 120000, "year", "text")
    assert jobs["3"].pay_min is None and jobs["3"].pay_source is None
    assert jobs["1"].pay_year == 385000 and jobs["3"].pay_year is None


def test_greenhouse_pay_takes_the_usd_ranges_in_one_period():
    from app.sources.greenhouse import greenhouse_pay
    ranges = [
        {"min_cents": 7100000, "max_cents": 8400000, "currency_type": "EUR", "title": "Germany Annual Base Pay"},
        {"min_cents": 15000000, "max_cents": 19000000, "currency_type": "USD", "title": "US Zone 1 Annual Salary"},
        {"min_cents": 13000000, "max_cents": 17000000, "currency_type": "USD", "title": "US Zone 2 Annual Salary"},
    ]
    assert greenhouse_pay(ranges) == {"pay_min": 130000, "pay_max": 190000, "pay_period": "year", "pay_currency": "USD"}
    hourly = [{"min_cents": 4500, "max_cents": 6000, "currency_type": "USD", "title": "Hourly Pay Range"}]
    assert greenhouse_pay(hourly)["pay_period"] == "hour"
    assert greenhouse_pay([{"min_cents": 4500, "max_cents": 6000, "currency_type": "USD", "title": "Pay Range"}])["pay_period"] == "hour"
    assert greenhouse_pay(ranges[:1]) == {} and greenhouse_pay(None) == {}


def test_pay_a_year_is_the_top_of_the_range():
    from app.pipeline.pay import per_year
    assert per_year(40, 50, "hour") == 104000
    assert per_year(150000, None, "year") == 150000
    assert per_year(None, None, None) is None
