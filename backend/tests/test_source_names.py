"""Real employer names for boards named after their slug (app/pipeline/source_names.py)."""

from datetime import datetime, timedelta, timezone

import pytest

from app.models import Company, Job, JobEvent
from app.pipeline import source_names as sn


def co(name, ats, slug):
    return Company(name=name, ats=ats, slug=slug)


@pytest.mark.parametrize("name,company,ok", [
    ("Memorial Hermann Health System", co("Memorialhermann", "workday", "memorialhermann|wd5|external"), True),
    ("AO Garcia Agency", co("Aogarciaagency", "lever", "aogarciaagency"), True),
    ("Northeast Georgia Health System", co("Nghs", "workday", "nghs|wd1|external"), True),  # initials
    ("The TJX Companies", co("Tjx", "workday", "tjx|wd1|TJX_EXTERNAL"), True),
    ("Rambus", co("Careers Rambus.Icims.Com", "icims", "careers-rambus.icims.com"), True),
    ("Marshalls of MA", co("Tjx", "workday", "tjx|wd1|TJX_EXTERNAL"), False),  # a subsidiary's legal name
    ("Workday", co("Acme", "workday", "acme|wd1|x"), False),
])
def test_a_name_must_belong_to_the_board(name, company, ok):
    assert sn.belongs(name, company) is ok


def test_tidy_and_fallback():
    assert sn.tidy("WAL-MART ASSOCIATES, INC.") == "Wal-Mart Associates"
    assert sn.tidy("Acme &amp; Sons, LLC") == "Acme & Sons"
    assert sn.fallback(co("Tjx", "workday", "tjx|wd1|x")) == "TJX"
    assert sn.fallback(co("Acadiahealthcare", "icims", "acadiahealthcare")) is None


def test_only_slug_named_single_employer_boards_need_a_name():
    assert sn.needs_name(co("Tjx", "workday", "tjx|wd1|TJX_EXTERNAL"))
    assert not sn.needs_name(co("TJX Companies", "workday", "tjx|wd1|TJX_EXTERNAL"))
    assert not sn.needs_name(co("New Grad", "simplify", "new-grad"))  # an aggregator


def test_rename_updates_the_board_and_its_jobs(session):
    now = datetime.now(timezone.utc)
    c = co("Nghs", "workday", "nghs|wd1|external")
    session.add(c)
    session.flush()
    session.add(Job(company_id=c.id, external_id="1", title="Nurse", url="https://x/1", company_name="Nghs",
                    company_key="nghs", fingerprint="old", first_seen_at=now, last_seen_at=now))
    session.commit()
    assert sn.rename(session, c, "Northeast Georgia Health System") == 1
    session.commit()
    job = session.query(Job).one()
    session.refresh(job)
    assert c.name == job.company_name == "Northeast Georgia Health System"
    assert job.company_key != "nghs" and job.fingerprint != "old"


def test_stale_jobs_of_switched_off_sources_close(session):
    from app.pipeline.poller import close_stale_of_disabled

    now = datetime.now(timezone.utc)
    off = Company(name="The Muse", ats="themuse", slug="x", enabled=False)
    on = Company(name="Acme", ats="greenhouse", slug="acme", enabled=True)
    session.add_all([off, on])
    session.flush()
    old = now - timedelta(days=30)
    for c, ext, seen in ((off, "a", old), (off, "b", now), (on, "c", old)):
        session.add(Job(company_id=c.id, external_id=ext, title="T", url="https://x", fingerprint=ext,
                        first_seen_at=old, last_seen_at=seen))
    session.commit()
    assert close_stale_of_disabled(session, now) == 1
    closed = {j.external_id for j in session.query(Job).filter(Job.closed_at.is_not(None))}
    assert closed == {"a"}
    assert session.query(JobEvent).filter_by(kind="closed").count() == 1


@pytest.mark.parametrize("slug,answers,name", [
    ("thermofisher|wd5|x", ["0704 Thermo Fisher Scientific Australia Pty"], "Thermo Fisher"),
    ("accenture|wd3|x", ["1500 Accenture do Brasil Ltda"], "Accenture"),
    ("dominos|wd1|x", ["Domino's Assistant Manager(03528)"], "Domino's"),
    ("walmart|wd5|x", ["Wal-Mart Canada"], "Wal-Mart"),
    ("aecom2|wd1|x", ["AECOM Secure Facilities"], "AECOM"),
    ("tjx|wd1|x", ["The TJX Companies", "Marshalls of MA"], "TJX"),
    ("nghs|wd1|x", ["Northeast Georgia Health System"], "Northeast Georgia Health System"),
    ("citi|wd5|x", ["12542 Citicorp Services India Private Limited"], None),  # a legal entity abroad
])
def test_choose_takes_the_brand_not_the_legal_entity(slug, answers, name):
    assert sn.choose(co("x", "workday", slug), answers) == name


def test_stale_closing_query_reads_only_the_index(session):
    """It must stay index-only: SQLite otherwise walked every open job per 500 sources (hours on the server)."""
    from sqlalchemy import text

    plan = " ".join(str(r) for r in session.execute(text(
        "EXPLAIN QUERY PLAN SELECT id FROM jobs INDEXED BY ix_jobs_company_sync WHERE company_id IN (1, 2) "
        "AND closed_at IS NULL AND last_seen_at < '2026-01-01'")))
    assert "ix_jobs_company_sync" in plan and "COVERING" in plan.upper()


@pytest.mark.parametrize("slug,current,answers,name", [
    ("levistraussandco|wd5|External", "Levistraussandco", ["Levi Strauss & Co."], "Levi Strauss & Co"),
    ("procterandgamble", "Procterandgamble", ["Procter & Gamble Company"], "Procter & Gamble"),
    ("att", "Att", ["AT&T"], "AT&T"),
    ("foundation-robotics", "Foundation Robotics", ["Foundation"], None),  # the slug says more than the answer
])
def test_choose_keeps_ampersands_and_never_drops_words(slug, current, answers, name):
    assert sn.choose(co(current, "greenhouse", slug), answers) == name


def test_boards_are_named_from_aggregator_jobs_once(session):
    from app.models import ProbeCache

    now = datetime.now(timezone.utc)
    board = co("Troweprice", "greenhouse", "troweprice")
    other = co("Acme Robotics", "greenhouse", "acmerobotics")  # already named: left alone
    agg = co("New Grad", "simplify", "new-grad")
    session.add_all([board, other, agg])
    session.flush()

    def job(ext, name, url, company=agg):
        return Job(company_id=company.id, external_id=ext, title="Data Engineer", url=url, company_name=name,
                   company_key=name.lower(), fingerprint=ext, first_seen_at=now, last_seen_at=now)

    session.add_all([
        job("own", "Troweprice", "https://boards.greenhouse.io/troweprice/jobs/9", company=board),
        job("a1", "T. Rowe Price", "https://boards.greenhouse.io/troweprice/jobs/1"),
        job("a2", "T. Rowe Price Group", "https://boards.greenhouse.io/troweprice/jobs/2"),
        job("a3", "Acme", "https://boards.greenhouse.io/acmerobotics/jobs/3"),
        job("a4", "Somebody Else", "https://boards.greenhouse.io/troweprice/jobs/4"),  # doesn't belong
    ])
    session.commit()
    out = sn.name_from_aggregators(session)
    assert out["renamed"] == 1 and out["jobs_read"] == 4
    session.refresh(board)
    session.refresh(other)
    assert board.name == "T. Rowe Price" and other.name == "Acme Robotics"
    own = session.query(Job).filter_by(external_id="own").one()
    session.refresh(own)
    assert own.company_name == "T. Rowe Price"
    assert session.get(ProbeCache, "aggnames:last_job_id").found.isdigit()
    assert sn.name_from_aggregators(session)["jobs_read"] == 0  # only jobs found since the last run


def test_a_board_addressed_by_an_id_takes_its_own_name():
    """Spring Health's Ashby board lives at jobs.ashbyhq.com/deaa6ad2-d184-...: no name can match an id, so its
    own page's answer is taken (2026-12-14: its jobs showed "Deaa6Ad2 D184 436B B69E 17F761Da1D94")."""
    slug = "deaa6ad2-d184-436b-b69e-17f761da1d94"
    board = Company(name=sn.name_from_slug(slug), ats="ashby", slug=slug)
    assert sn.needs_name(board) and sn.is_opaque_slug(board)
    assert sn.choose(board, ["Spring Health"]) == "Spring Health"
    named = Company(name="Acme", ats="ashby", slug="acme")
    assert not sn.is_opaque_slug(named) and sn.choose(named, ["Globex Corporation"]) is None


def test_a_slug_ending_in_an_id_is_named_without_it():
    from app.pipeline.harvest import name_from_slug
    assert name_from_slug("getaround-bfe987b9-0ea4-44a6-af8d-164ac2677f44") == "Getaround"
    assert name_from_slug("rumor-avenue-131c654d-d4de-4007-82af-1e959a296220") == "Rumor Avenue"
    assert name_from_slug("acme-labs") == "Acme Labs"


def test_slug_names_drop_a_web_address_ending_and_old_names_still_count_as_code_names():
    from app.models import Company
    from app.pipeline.harvest import name_from_slug
    from app.pipeline.source_names import needs_name

    assert name_from_slug("atg-intelligence-com") == "Atg Intelligence"
    assert name_from_slug("modernrealty-io") == "Modernrealty"
    assert name_from_slug("community-health-net") == "Community Health Net"  # not only a web ending
    assert name_from_slug("blaze-ai") == "Blaze AI"
    assert name_from_slug("referred-fyi") == "Referred Fyi"
    assert name_from_slug("us-corp-footlocker.icims.com") == "Us Corp Footlocker"
    assert name_from_slug("propolis-tech") == "Propolis Tech"
    assert name_from_slug("acme-labs") == "Acme Labs"
    # Boards added before the change still carry "... Com" and are still asked for their name.
    assert needs_name(Company(ats="gem", slug="atg-intelligence-com", name="Atg Intelligence Com"))
    assert needs_name(Company(ats="gem", slug="atg-intelligence-com", name="Atg Intelligence"))
    assert not needs_name(Company(ats="gem", slug="atg-intelligence-com", name="ATG"))


def test_slug_names_drop_a_portal_address_prefix_and_old_names_still_count_as_code_names():
    from app.models import Company
    from app.pipeline.harvest import name_from_slug
    from app.pipeline.source_names import needs_name
    assert name_from_slug("external-careers-friedkin.icims.com") == "Friedkin"
    assert name_from_slug("us-careers-acme") == "Acme"
    assert name_from_slug("careers") == "Careers"            # nothing left: kept
    assert name_from_slug("careersource") == "Careersource"  # a word, not a prefix
    old = Company(ats="icims", slug="external-careers-friedkin.icims.com", name="External Careers Friedkin")
    assert needs_name(old)


def test_a_board_is_named_from_its_own_postings_or_camelcase_slug():
    """Boards whose own page named nothing kept their slug ("Morristechnology", "Stlouiscountymo") (2026-12-16)."""
    morris = co("Morristechnology", "bamboohr", "morristechnology")
    assert sn.name_in_text(morris, ["Join Morris Technology, a leader in morris technology parts."]) == \
        "Morris Technology"
    county = co("Stlouiscountymo", "workday", "stlouiscountymo|wd108|OpportunityCentral")
    assert sn.name_in_text(county, ["St. Louis County is hiring an IT analyst."]) == "St. Louis County"
    armstrong = co("Armstrongfluidtechnology", "bamboohr", "armstrongfluidtechnology")
    assert sn.name_in_text(armstrong, ["We are Armstrong Fluid Technology."]) == "Armstrong Fluid Technology"
    nooks = co("Nooks", "greenhouse", "nooks")
    assert sn.name_in_text(nooks, ["Nooks' mission is calls."]) == "Nooks"
    assert sn.name_in_text(co("Pilgrims", "jobvite", "pilgrims"), ["Pilgrim's is hiring."]) == "Pilgrim's"
    washington = co("Washingtonco", "bamboohr", "washingtonco")
    assert sn.name_in_text(washington, ["Washington is a state."]) is None  # "co" here is a county
    assert sn.name_in_text(morris, ["morris technology in lower case is ordinary text"]) is None
    assert sn.camel_name(co("Northwesternmedicine", "smartrecruiters", "NorthwesternMedicine")) == \
        "Northwestern Medicine"
    assert sn.camel_name(co("X", "smartrecruiters", "UniversityOfMarylandMedicalSystem")) == \
        "University of Maryland Medical System"
    assert sn.camel_name(co("Avaloq1", "smartrecruiters", "Avaloq1")) is None
    assert sn.camel_name(co("Outsurance", "smartrecruiters", "OUTsurance")) is None  # a capital run: ambiguous
    assert sn.camel_name(co("Gptzero", "ashby", "GPTZero")) is None


def test_name_from_own_jobs_renames_once(session):
    c = co("Morristechnology", "bamboohr", "morristechnology")
    session.add(c)
    session.flush()
    session.add(Job(company_id=c.id, external_id="1", title="IT Analyst", url="https://x/1", company_key="morristechnology",
                    fingerprint="f1", description="Morris Technology builds parts. " * 10, described=True))
    session.commit()
    out = sn.name_from_own_jobs(session)
    assert out["renamed"] == 1 and session.get(Company, c.id).name == "Morris Technology"
    assert sn.name_from_own_jobs(session)["tried"] == 0  # each board is tried once


def test_a_lowercase_slug_as_the_name_needs_a_name():
    from app.models import Company
    from app.pipeline.source_names import needs_name
    assert needs_name(Company(name="tanium", ats="greenhouse", slug="tanium"))
    assert needs_name(Company(name="maven agi", ats="ashby", slug="mavenagi"))
    assert not needs_name(Company(name="Tanium Inc.", ats="greenhouse", slug="tanium"))


def test_slug_names_drop_a_glued_careers_or_jobs_ending():
    from app.pipeline.harvest import name_from_slug
    assert name_from_slug("koothjobs") == "Kooth"
    assert name_from_slug("aalyria-careers") == "Aalyria"
    assert name_from_slug("careers") == "Careers"
    assert name_from_slug("koothjobs", keep_portal_words=True) == "Koothjobs"


def test_glued_slug_names_get_their_words_back_from_the_government_lists(session):
    from app.models import Company, EVerifyAccount, H1BSponsor, Job, JobText, ProbeCache
    from app.pipeline import source_names

    session.add_all([H1BSponsor(name="RED LOBSTER HOSPITALITY LLC", name_key="red lobster hospitality", filings=3),
                     EVerifyAccount(name="Trane Technologies Company LLC", name_key="trane technologies", first_token="trane", open=True),
                     H1BSponsor(name="ROCK WOOL INDUSTRIES", name_key="rock wool industries", filings=2),
                     H1BSponsor(name="Salesforce Inc", name_key="salesforce", filings=9),
                     H1BSponsor(name="Sales Force Partners", name_key="sales force partners", filings=1),
                     H1BSponsor(name="Penny Lane LLC", name_key="penny lane", filings=1)])
    red = Company(name="Redlobster", ats="icims", slug="redlobster")
    trane = Company(name="Tranetechnologies", ats="phenom", slug="careers.tranetechnologies.com/us/en")
    wool = Company(name="Rockwool", ats="workday", slug="rockwool|wd3|x")
    sf = Company(name="Salesforce", ats="workday", slug="salesforce|wd12|x")
    penny = Company(name="Pennylane", ats="ashby", slug="pennylane")  # a startup board with no postings: left alone
    session.add_all([red, trane, wool, sf, penny])
    session.flush()
    job = Job(company_id=wool.id, external_id="1", title="Data Engineer", url="https://x/1", company_name="Rockwool", company_key="rockwool", fingerprint="fp-rockwool")
    session.add(job)
    session.flush()
    session.add(JobText(job_id=job.id, description="At Rockwool we make stone wool. Rockwool is a brand."))
    session.commit()

    out = source_names.name_from_registries(session)
    assert out["renamed"] == 2
    assert (red.name, trane.name) == ("Red Lobster", "Trane Technologies")
    assert (wool.name, sf.name, penny.name) == ("Rockwool", "Salesforce", "Pennylane")
    assert session.get(ProbeCache, f"name3:{wool.id}") is not None
    assert source_names.name_from_registries(session)["tried"] == 0  # each board once
