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


def test_json_ld_base_salary_in_any_of_its_shapes():
    from app.sources.http_util import ld_pay
    rng = {"baseSalary": {"@type": "MonetaryAmount", "currency": "USD", "value": {
        "@type": "QuantitativeValue", "minValue": 120000, "maxValue": "150,000", "unitText": "YEAR"}}}
    assert ld_pay(rng) == {"pay_min": 120000, "pay_max": 150000, "pay_period": "year", "pay_currency": "USD"}
    hourly = {"baseSalary": {"currency": "USD", "value": {"value": 32.5, "unitText": "HOUR"}}}
    assert ld_pay(hourly) == {"pay_min": 32.5, "pay_max": 32.5, "pay_period": "hour", "pay_currency": "USD"}
    mislabelled = {"baseSalary": {"currency": "USD", "value": {"minValue": 40, "maxValue": 55, "unitText": "YEAR"}}}
    assert ld_pay(mislabelled)["pay_period"] == "hour"
    assert ld_pay({"baseSalary": {"currency": "EUR", "value": {"minValue": 60000, "unitText": "YEAR"}}}) == {}
    assert ld_pay({"baseSalary": {"currency": "USD", "value": {"minValue": 0, "maxValue": 0}}}) == {}  # placeholder
    assert ld_pay({"baseSalary": {"currency": "USD", "value": {"minValue": 1, "unitText": "MONTH"}}}) == {}
    assert ld_pay({}) == {} and ld_pay({"baseSalary": "Competitive"}) == {}


def test_jazzhr_page_pay_reaches_the_job():
    from app.sources.jazzhr import _from_url, _with_details
    page = ('<script type="application/ld+json">{"@type": "JobPosting", "title": "Data Engineer", "description": "x",'
            ' "baseSalary": {"currency": "USD", "value": {"minValue": 90000, "maxValue": 110000, "unitText": "YEAR"}}}'
            '</script>')
    job = _with_details(_from_url("acme", "job_1", "data-engineer"), page)
    assert (job.pay_min, job.pay_max, job.pay_period) == (90000, 110000, "year")


def test_pay_label_reads_like_the_feed():
    from app.pipeline.pay import pay_label
    assert pay_label(266000, 385000, "year") == "$266K–$385K / yr"
    assert pay_label(45, 60, "hour") == "$45–$60 / hr"
    assert pay_label(32.5, None, "hour") == "$32.5 / hr"
    assert pay_label(None, None, None) is None


def test_yearly_pay_is_only_for_plausible_us_dollar_salaries():
    """2026-12-14, live: Highest pay was topped by INR/COP ranges, freelance $375/hr gigs and test postings."""
    from app.pipeline.pay import per_year
    assert per_year(150_000, 200_000, "year") == 200_000
    assert per_year(40, 60, "hour") == 60 * 2080
    assert per_year(8_000_000, 12_000_000, "year", "INR") is None  # another currency: shown, never compared
    assert per_year(90_000, 120_000, "year", "EUR") is None
    assert per_year(125, 375, "hour") is None  # a gig's hourly rate, not a salary
    assert per_year(72_000, 100_000, "hour") is None  # a yearly figure filed as hourly
    assert per_year(150_000, 1_111_111, "year") is None  # a test posting
    assert per_year(100, 200, "year") is None
    assert per_year(9_000, 12_000, "month") == 144_000


def test_implausible_stated_pay_is_dropped_or_fixed():
    from app.pipeline.pay import sane_pay
    assert sane_pay(0.01, 0.02, "hour") == (None, None, None)
    assert sane_pay(1, 1, "hour") == (None, None, None)
    assert sane_pay(90, 110000, "year") == (90000, 110000, "year")
    assert sane_pay(100000, None, "month") == (None, None, None)
    assert sane_pay(130000, 1800000, "year") == (None, None, None)
    assert sane_pay(120000, 150000, "year") == (120000, 150000, "year")
    assert sane_pay(25, 40, "hour") == (25, 40, "hour")
    assert sane_pay(150000, None, "year") == (150000, None, "year")


def test_pay_wordings_from_the_health_check_of_2026_12_23():
    from app.pipeline.pay import pay_ranges, stated_pay
    t = ("The annual base pay for this position ranges from $142,171.20 - $213,256.80 USD. Hourly and salaried "
         "non-exempt employees will also be paid overtime pay.")
    assert stated_pay(t) == (142171, 213256, "year")  # cents are not kept
    assert pay_ranges("Primary Level Salary Range: $0.00 - $0.00") == []
    assert pay_ranges("Salary Range $1—$100 USD") == []
    assert pay_ranges("Benefits: base salary is competitive. $1.5K monthly meal stipend, $200 monthly wellness") == []
    assert pay_ranges("You'll receive a $300 annual allowance to subscribe to news, on top of your base pay") == []
    assert stated_pay("Salary Range: Engineer 2 – $130,000 to $149.000/year") == (130000, 149000, "year")
    assert stated_pay("Pay: $45.50 per hour")[2] == "hour"


def test_a_perk_word_on_the_next_line_does_not_cancel_the_pay():
    from app.pipeline.pay import stated_pay

    assert stated_pay("Compensation: $24.00 per hour\n\nSelf-Help Credit Union's internship program offers...")[:3] == (24, 24, "hour")
    assert stated_pay("Base salary for this role is $180,000 annually\n\nAnnual bonus potential $20,000")[:3] == (180000, 180000, "year")


def test_pay_plus_a_bonus_keeps_its_range_and_a_bonus_range_is_not_pay():
    from app.pipeline.pay import stated_pay

    assert stated_pay("Get paid for leveling up your skills. Starts at $15/hr-$16.50 per hour + uncapped bonus commissions")[:3] == (15, 16, "hour")
    assert stated_pay("The salary range for this position is $61,200/yr - $123,700/yr plus bonus.")[:3] == (61200, 123700, "year")
    assert stated_pay("Annual Salary: $70,000.00 - $75,000.00\n\nBonus Range\nTarget Bonus Range: $0.00 - $10,500.00 Annually")[:3] == (70000, 75000, "year")
    assert stated_pay("Daily Meals: MatX provides $80/day budget for food") is None
    assert stated_pay("Perks: a $1.5K monthly meal stipend for every employee") is None


def test_intern_stipends_total_pay_lines_and_dot_hr_are_pay():
    from app.pipeline.pay import stated_pay

    assert stated_pay("Get paid to learn: a competitive stipend of $800.00 to $900.00 per week")[:3] == (800, 900, "week")
    assert stated_pay("Pay Range Including Potential Commissions, Incentive, Bonus, etc. Opportunities:$26.00 - $32.00")[:2] == (26, 32)
    assert stated_pay("Pay Range\nThe expected salary for this position is $25.00.hr. Actual compensation will vary")[:3] == (25, 25, "hour")
    assert stated_pay("Base Salary: $70,000 annual\nCommissions: $60,000 annual")[:3] == (70000, 70000, "year")


def test_three_decimal_hourly_rates_and_dot_year():
    from app.pipeline.pay import stated_pay

    assert stated_pay("Starting hourly pay rate is $25.080. Perm hire rate is $26.334 after probation.")[:3] == (25, 25, "hour")
    assert stated_pay("Salary Range: $24.036 - $27.90 per hour")[:3] == (24, 27, "hour")
    assert stated_pay("The salary range for this position is $107,089.00/year- $159,027.00.year for California.")[:2] == (107089, 159027)
    assert stated_pay("Salary: $149.000/year")[:2] == (149000, 149000)
