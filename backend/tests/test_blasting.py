"""Location blasting (pipeline/blasting): one employer's posting copied word for word across many places."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app import health
from app.models import Company, Job, JobLocation, ProbeCache
from app.pipeline import blasting

CITIES = [("Austin", "TX"), ("Dallas", "TX"), ("Denver", "CO"), ("Boise", "ID"), ("Tampa", "FL"), ("Miami", "FL"),
          ("Reno", "NV"), ("Omaha", "NE"), ("Tulsa", "OK"), ("Fargo", "ND"), ("Mobile", "AL"), ("Akron", "OH"),
          ("Salem", "OR"), ("Provo", "UT"), ("Macon", "GA"), ("Erie", "PA"), ("Waco", "TX"), ("Yuma", "AZ"),
          ("Ames", "IA"), ("Butte", "MT"), ("Bangor", "ME"), ("Dover", "DE"), ("Flint", "MI"), ("Gary", "IN")]
TEXT = ("We are hiring a Java Developer to build our payments platform with Spring Boot, Kafka and AWS. "
        "You will design services, review code and mentor engineers. Location: {city}, {state} {zip}. "
        "Pay: $120,000 - $140,000. Apply today, req {n}.")
_n = [0]


def _company(session, name="Blaster Inc", ats="lever"):
    c = Company(name=name, ats=ats, slug=name.lower().replace(" ", ""), enabled=True)
    session.add(c)
    session.flush()
    return c


def _job(session, company, title, city="Austin", state="TX", *, desc=TEXT, remote=False, it_role="tech",
         flag=None, closed=False, key=None, now=None, extra_places=()):
    _n[0] += 1
    n = _n[0]
    now = now or datetime.now(timezone.utc)
    j = Job(company_id=company.id, external_id=f"e{n}", title=title, url=f"https://x/{n}",
            company_name=company.name, company_key=key or company.name.lower().replace(" ", ""),
            location=f"{city}, {state}", remote=remote, us_eligible=True, it_role=it_role, listing_flag=flag,
            description=desc.format(city=city, state=state, zip=70000 + n, n=n) if desc else "",
            described=bool(desc), fingerprint=f"f{n}", first_seen_at=now, last_seen_at=now,
            closed_at=now if closed else None)
    j.places = [JobLocation(city=city, state=state, country="United States"),
                *(JobLocation(city=c, state=s, country="United States") for c, s in extra_places)]
    session.add(j)
    return j


def _copies(session, company, title, count, city_in_title=False, **kw):
    return [_job(session, company, f"{title} - {c}, {s}" if city_in_title else title, c, s, **kw)
            for c, s in CITIES[:count]]


def _flags(session):
    return dict(session.execute(text("SELECT id, listing_flag FROM jobs")).all())


def test_text_key_ignores_the_jobs_own_place_and_numbers():
    a = blasting.text_key(TEXT.format(city="Austin", state="TX", zip=78701, n=1), "Austin, TX")
    b = blasting.text_key(TEXT.format(city="Boise", state="ID", zip=83702, n=2), "Boise, ID",
                          [("Boise", "ID", "United States")])
    assert a == b
    assert blasting.text_key("Build data pipelines in Python. " * 5) != blasting.text_key("Build web apps in Go. " * 5)


def test_title_key_drops_a_place_tail():
    assert blasting.title_key("Java Developer - Austin, TX") == blasting.title_key("Java Developer (Remote)") \
        == blasting.title_key("java developer | Denver") == "java developer"
    assert blasting.title_key("Laravel Developer + React - Remote, Latin America") == "laravel developer + react"


def test_a_small_employer_copying_one_posting_across_cities_is_flagged(session):
    # BC Tech Pro, 2026-12-12: 226 copies of "Computer Field Technician" in 227 places, 84% of its open jobs.
    c = _company(session)
    copies = _copies(session, c, "Java Developer", 12, city_in_title=True)
    scam = _job(session, c, "Java Developer", "Gary", "IN", flag="scam")  # a scam stays a scam
    other = _job(session, c, "Office Manager", desc="Run the office: supplies, visitors and the calendar. " * 4)
    session.commit()
    blasts = blasting.find_blasts(session)
    assert len(blasts) == 1 and len(blasts[0].job_ids) == 13 and blasts[0].places == 13
    assert "of its open jobs are copies" in blasts[0].reason
    counts = blasting.apply(session, blasts)
    flags = _flags(session)
    assert all(flags[j.id] == "blast" for j in copies) and flags[scam.id] == "scam" and flags[other.id] is None
    assert counts["flagged"] == 12
    assert session.get(ProbeCache, "blast:blasterinc").found == "13 copies"


def test_a_chain_hiring_one_role_in_many_places_is_not_flagged(session):
    # Apple's store technical specialists, Tractor Supply's groomers: real openings, among many other jobs.
    c = _company(session, "Big Chain")
    _copies(session, c, "Technical Specialist", 20)
    for i in range(70):
        _job(session, c, f"Engineer {chr(65 + i % 26)}{i}", desc=f"Role {i}: build things. " * 10)
    session.commit()
    assert blasting.find_blasts(session) == []


def test_a_remote_job_copied_across_places_is_flagged_even_at_a_big_employer(session):
    # Jobgether, Bluelight: one remote job listed in dozens of towns; the place means nothing.
    c = _company(session, "Big Remote")
    _copies(session, c, "Senior Engineer, Backend", 10, remote=True)
    for i in range(70):
        _job(session, c, f"Engineer {i}", desc=f"Role {i}: build things. " * 10)
    session.commit()
    blasts = blasting.find_blasts(session)
    assert len(blasts) == 1 and blasts[0].reason == "a remote job listed in many places"


def test_too_few_copies_or_places_or_no_text_is_not_a_blast(session):
    c = _company(session)
    _copies(session, c, "Data Analyst", 9)  # under MIN_COPIES
    for _ in range(12):
        _job(session, c, "QA Engineer", "Austin", "TX")  # many copies, one place (a team hiring several)
    _copies(session, c, "Barista", 12, it_role="other", desc="")  # non-IT jobs keep no description
    _copies(session, c, "Support Engineer", 12, desc="")  # no description: nothing to compare
    one = _job(session, c, "Cloud Architect", extra_places=CITIES[1:15])  # one job listing 15 places (Cisco)
    session.commit()
    assert blasting.find_blasts(session) == []
    assert one.id


def test_different_texts_under_one_title_are_not_copies(session):
    # Accenture: 578 open "Custom Software Engineer" jobs, but 74 different texts in the first 200.
    c = _company(session)
    products = "billing search payroll maps chat ledger audit claims fleet travel lending retail".split()
    for (city, state), product in zip(CITIES[:12], products):
        _job(session, c, "Custom Software Engineer", city, state, desc=f"This team builds the {product} product. " * 8)
    session.commit()
    assert blasting.find_blasts(session) == []


def test_repeats_and_closed_jobs_do_not_count(session):
    c = _company(session)
    jobs = _copies(session, c, "Java Developer", 12)
    jobs[0].closed_at = jobs[1].closed_at = datetime.now(timezone.utc)
    jobs[2].is_repost = True
    session.commit()
    assert blasting.find_blasts(session) == []  # 9 open copies that count


def test_flags_are_cleared_when_the_copies_close(session):
    c = _company(session)
    jobs = _copies(session, c, "Java Developer", 12)
    session.commit()
    blasting.apply(session, blasting.find_blasts(session))
    assert set(_flags(session).values()) == {"blast"}
    for j in jobs[:5]:
        j.closed_at = datetime.now(timezone.utc)
    session.commit()
    counts = blasting.apply(session, blasting.find_blasts(session))
    assert counts["unflagged"] == 7  # the 7 still open
    assert session.get(ProbeCache, "blast:blasterinc") is None and counts["employers"] == 0


def test_a_partial_pass_leaves_other_employers_flags_alone(session):
    c = _company(session)
    _copies(session, c, "Java Developer", 12)
    session.commit()
    blasting.apply(session, blasting.find_blasts(session))
    counts = blasting.apply(session, [], scanned=["someoneelse"])
    assert counts["unflagged"] == 0 and set(_flags(session).values()) == {"blast"}


def test_step_runs_every_few_hours(session):
    c = _company(session)
    _copies(session, c, "Java Developer", 12)
    session.commit()
    now = datetime.now(timezone.utc)
    assert blasting.step(session, now)["flagged"] == 12
    assert blasting.step(session, now + timedelta(hours=1)) == "ran recently"
    assert blasting.step(session, now + timedelta(hours=blasting.EVERY_HOURS))["flagged"] == 0  # already flagged


def test_apply_flags_keeps_the_blast_flag_and_a_scam_overrides_it(session):
    from app.pipeline.poller import apply_flags
    from app.prefs import get_prefs

    c = _company(session)
    j = _job(session, c, "Java Developer", flag="blast")
    session.commit()
    apply_flags(session, j, get_prefs(session))
    assert j.listing_flag == "blast"
    j.description += " Interviews are held on Telegram."
    apply_flags(session, j, get_prefs(session))
    assert j.listing_flag == "scam"
    fresh = _job(session, c, "Java Developer")
    apply_flags(session, fresh, get_prefs(session))
    assert fresh.listing_flag is None


def test_reads_go_through_the_indexes(session):
    plans = {
        "titles": "SELECT company_key, id, title FROM jobs INDEXED BY ix_jobs_company_titles WHERE closed_at IS NULL "
                  "AND company_key IS NOT NULL AND company_key != ''",
        "filters": "SELECT id FROM jobs INDEXED BY ix_jobs_id_feed WHERE id IN (1,2) AND is_repost = 0 "
                   "AND it_role IS NOT 'other'",
        "places": "SELECT job_id, country, state, city FROM job_locations INDEXED BY ix_job_locations_job_place "
                  "WHERE job_id IN (1,2)",
    }
    for name, sql in plans.items():
        plan = " ".join(str(r[-1]) for r in session.execute(text("EXPLAIN QUERY PLAN " + sql)))
        assert "COVERING INDEX" in plan, (name, plan)


def _feed(session, copies=25, others=200):
    blaster = _company(session, "Blaster Inc")
    _copies(session, blaster, "Java Developer", min(copies, len(CITIES)))
    for i in range(copies - len(CITIES)):
        _job(session, blaster, "Java Developer", *CITIES[i % len(CITIES)])
    board = _company(session, "Others", ats="jazzhr")
    for i in range(others):
        _job(session, board, f"Role {i}", key=f"employer{i}", desc=f"Job {i}. " * 30)
    session.commit()
    return next(c for c in health.check_feed_content(session) if c.name == "location blasting")


def test_health_warns_when_an_employer_blasts_among_the_newest_jobs(session):
    check = _feed(session)
    assert check.level == "warn" and "Blaster Inc lists the same posting in many places: 25 of the newest 225" \
        in check.detail and check.data["copies"] == 25


def test_health_is_ok_once_the_copies_carry_the_badge(session):
    # The upkeep flagged them "blast" (amber badge, More can hide them): no warning every 12 hours.
    from sqlalchemy import update

    _feed(session)
    session.execute(update(Job).where(Job.title == "Java Developer").values(listing_flag="blast"))
    session.commit()
    check = next(c for c in health.check_feed_content(session) if c.name == "location blasting")
    assert check.level == "ok" and "25 badged copies of 1 employer" in check.detail


def test_health_is_ok_with_a_few_copies(session):
    check = _feed(session, copies=12)
    assert check.level == "ok" and "12 of the newest 212" in check.detail


def test_health_is_ok_without_blasting(session):
    check = _feed(session, copies=0)
    assert check.level == "ok" and check.detail.startswith("no employer")


def test_a_blasting_employer_flooding_the_feed_is_one_alert():
    checks = [health.Check("location blasting", "warn", "x", {"employer": "Syms Strategic Group"}),
              health.Check("one source flooding", "warn", "y", {"employer": "Syms Strategic Group"})]
    out = {c.name: c.level for c in health._one_alert_per_incident(checks)}
    assert out == {"location blasting": "warn", "one source flooding": "ok"}
    other = [health.Check("location blasting", "warn", "x", {"employer": "A"}),
             health.Check("one source flooding", "warn", "y", {"employer": "B"})]
    assert [c.level for c in health._one_alert_per_incident(other)] == ["warn", "warn"]
