"""OFLC prevailing-wage levels (app/oflc.py, 2026-12-19): made-up wage tables of two wage years, a city -> county map
learned from LCA worksites, the level a job's stated pay reaches, the API and the calculator."""

from datetime import timedelta

from fastapi.testclient import TestClient

from app import oflc
from app.main import app
from app.models import Company
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob
from tests.conftest import sign_up

DESC = "Build data pipelines in Python and SQL for our analytics platform, with dbt and Airflow, for many teams."


def _write_year(root, year, travis_levels, annual_row=False):
    folder = root / f"OFLC_Wages_{year}"
    folder.mkdir()
    hourly = [round(v / 2080, 4) for v in travis_levels]
    rows = ["Area,SocCode,GeoLvl,Level1,Level2,Level3,Level4,Average,Label",
            f"12420,15-1252,1,{hourly[0]},{hourly[1]},{hourly[2]},{hourly[3]},0,",
            f"12420,15-1243,1,{hourly[0]},{hourly[1]},{hourly[2]},{hourly[3]},0,",
            "41940,15-1252,1,70,85,100,115,0,",
            "41940,29-1141,1,,,,,0,High Wage"]  # no levels: skipped by the lookups
    if annual_row:
        rows.append("12420,25-1021,1,60000,70000,80000,90000,0,Annual Wage")
    (folder / "ALC_Export.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    (folder / "EDC_Export.csv").write_text(
        "Area,SocCode,GeoLvl,Level1,Level2,Level3,Level4,Average,Label\n12420,15-1252,1,20,25,30,35,0,\n",
        encoding="utf-8")
    (folder / "Geography.csv").write_text(
        "Area,AreaName,StateAb,State,CountyTownName\n"
        "12420,\"Austin-Round Rock-San Marcos, TX\",TX,Texas,Travis County\n"
        "12420,\"Austin-Round Rock-San Marcos, TX\",TX,Texas,Williamson County\n"
        "41940,\"San Jose-Sunnyvale-Santa Clara, CA\",CA,California,Santa Clara County\n", encoding="utf-8")
    (folder / "oes_soc_occs.csv").write_text(
        "soccode,Title\n15-1252,Software Developers\n15-1243,Database Architects\n", encoding="utf-8")


def _load(session, tmp_path):
    _write_year(tmp_path, "2026-27", [100_000, 120_000, 140_000, 160_000], annual_row=True)
    _write_year(tmp_path, "2025-26", [95_000, 110_000, 135_000, 150_000])
    done = oflc.import_all(session, tmp_path)
    oflc.import_counties(session, {"TX|austin": {"travis": 900, "williamson": 12}, "TX|round rock": {"williamson": 40},
                                   "CA|san jose": {"santa clara": 500}})
    return done


def test_wage_years_and_keys():
    from datetime import date
    assert oflc.wage_year(date(2026, 12, 19)) == "2026-27" and oflc.wage_year(date(2026, 6, 30)) == "2025-26"
    assert oflc.previous_year("2026-27") == "2025-26"
    assert oflc.county_key("Santa Clara County") == oflc.county_key("SANTA CLARA") == "santa clara"
    assert oflc.county_key("St. Louis city") == "st louis city" and oflc.county_key("Saint Louis") == "st louis"
    assert oflc.city_key("Ft. Worth") == "fort worth"


def test_import_reads_hourly_and_annual_rows_per_year(session, tmp_path):
    done = _load(session, tmp_path)
    assert sorted(d["year"] for d in done) == ["2025-26", "2026-27"]
    assert oflc.years(session) == ["2026-27", "2025-26"]
    area = oflc.area_for(session, "2026-27", "TX", "Austin")
    assert area[0] == "12420" and "Austin" in area[1]
    t = oflc.thresholds(session, "2026-27", "12420", "15-1252")
    assert [round(v) for v in t] == [100_000, 120_000, 140_000, 160_000]
    assert oflc.thresholds(session, "2026-27", "12420", "25-1021") == (60000, 70000, 80000, 90000)  # yearly label
    assert oflc.thresholds(session, "2026-27", "41940", "29-1141") is None  # no levels
    assert oflc.thresholds(session, "2025-26", "12420", "15-1252")[0] < t[0]  # each year its own values
    # ACWIA (education) wages, falling back to All Industries when the occupation has none
    assert round(oflc.thresholds(session, "2026-27", "12420", "15-1252", "edc")[0]) == 41_600
    assert round(oflc.thresholds(session, "2026-27", "12420", "15-1243", "edc")[0]) == 100_000


def test_city_to_county_takes_the_commonest_and_unknown_places_are_none(session, tmp_path):
    _load(session, tmp_path)
    assert oflc.area_for(session, "2026-27", "TX", "Round Rock")[2] == "williamson"
    assert oflc.area_for(session, "2026-27", "TX", "Austin")[2] == "travis"
    assert oflc.area_for(session, "2026-27", "TX", "Nowhere") is None
    assert oflc.area_for(session, "2026-27", "TX", county="Travis County")[0] == "12420"


def test_level_of_a_wage():
    t = (100, 120, 140, 160)
    assert [oflc.level_of(w, t) for w in (99, 100, 130, 159, 200)] == [0, 1, 2, 3, 4]
    assert oflc.level_of(None, t) is None and oflc.level_of(100, None) is None


def test_job_levels_reads_the_low_end_and_offers_the_raise(session, tmp_path):
    _load(session, tmp_path)
    out = oflc.job_levels(session, company="Nobody Inc", title="Software Engineer", pay_min=125_000, pay_max=165_000,
                          period="year", currency="USD", places=[("Austin", "TX")], detail=True)
    assert (out["soc"], out["soc_by"], out["level"], out["level_top"], out["entries"]) == ("15-1252", "title", 2, 4, 2)
    assert out["next"] == {"level": "III", "raise": 15_000, "at": 140_000}
    assert out["soc_title"] == "Software Developers" and out["last_year"] == {"year": "2025-26", "level": 2}
    # hourly pay is turned into a year; another currency, no place or no pay gives nothing
    hourly = oflc.job_levels(session, company="X", title="Software Engineer", pay_min=50, pay_max=None,
                             period="hour", currency="USD", places=[("Austin", "TX")])
    assert hourly["level"] == 1 and hourly["pay_low"] == 104_000
    for kw in ({"currency": "EUR"}, {"places": []}, {"pay_min": None}):
        args = {"company": "X", "title": "Software Engineer", "pay_min": 125_000, "pay_max": None, "period": "year",
                "currency": "USD", "places": [("Austin", "TX")]} | kw
        assert oflc.job_levels(session, **args) is None
    # the best of several places: San Jose's levels are higher, so Austin decides
    both = oflc.job_levels(session, company="X", title="Software Engineer", pay_min=150_000, pay_max=None,
                           period="year", currency="USD", places=[("San Jose", "CA"), ("Austin", "TX")])
    assert both["place"] == "Austin, TX" and both["level"] == 3


def test_below_level_one_is_level_zero_with_no_entries(session, tmp_path):
    _load(session, tmp_path)
    out = oflc.job_levels(session, company="X", title="Data Engineer", pay_min=80_000, pay_max=90_000, period="year",
                          currency="USD", places=[("Austin", "TX")], detail=True)
    assert out["soc"] == "15-1243" and out["level"] == 0 and out["entries"] == 0
    assert out["next"] == {"level": "I", "raise": 20_000, "at": 100_000}


def test_calculator_and_occupation_search(session, tmp_path):
    _load(session, tmp_path)
    out = oflc.calculator(session, 145_000, "15-1252", ["Austin, TX", "Round Rock, TX", "Atlantis, ZZ"])
    assert out["soc_title"] == "Software Developers"
    found = [p for p in out["places"] if p["found"]]
    assert [p["level"] for p in found] == [3, 3] and found[0]["last_year"] == 3
    assert out["places"][2] == {"place": "Atlantis, ZZ", "found": False}
    hits = oflc.search_occupations(session, "software engineer")
    assert hits[0]["soc"] == "15-1252"
    assert oflc.search_occupations(session, "database")[0]["soc"] == "15-1243"


def test_api_cards_detail_and_calculator(session, tmp_path, now):
    _load(session, tmp_path)
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now - timedelta(hours=1))
    job = NormalizedJob(external_id="1", title="Software Engineer", url="https://x/1", locations=["Austin, TX"],
                        description=DESC, pay_min=125_000, pay_max=165_000, pay_period="year", pay_currency="USD")
    process_company(session, acme, [job], prefs, now)
    session.commit()
    with TestClient(app) as c:
        sign_up(c)
        items = c.get("/api/jobs", params={"it_only": "false"}).json()["items"]
        card = next(i for i in items if i["title"] == "Software Engineer")
        assert card["pay_level"]["level"] == 2 and card["pay_level"]["entries"] == 2
        detail = c.get(f"/api/jobs/{card['id']}").json()
        assert detail["pay_levels"]["next"]["level"] == "III" and len(detail["pay_levels"]["thresholds"]) == 4
        r = c.get("/api/wage-levels", params={"salary": 145000, "soc": "15-1252", "places": ["Austin, TX"]})
        assert r.status_code == 200 and r.json()["places"][0]["level"] == 3
        assert c.get("/api/wage-levels", params={"salary": 1, "soc": "nope", "places": ["Austin, TX"]}).status_code == 400
        assert c.get("/api/wage-levels", params={"salary": 1, "soc": "15-1252"}).status_code == 400
        assert c.get("/api/wage-levels/occupations", params={"q": "software"}).json()[0]["soc"] == "15-1252"


def test_wage_years_loaded_while_running_are_seen_without_a_restart(session, tmp_path):
    assert oflc.years(session) == [] and oflc.current_year(session) is None  # nothing loaded: not cached
    _load(session, tmp_path)
    oflc._years, oflc._years_at = None, 0.0  # as in another process: the import cleared only its own caches
    assert oflc.years(session) == ["2026-27", "2025-26"]


def test_title_occupations_for_wage_levels(session, monkeypatch):
    """IT titles get the occupation employers file them under; a word like "Account" in a product title is not an
    accountant, and sales or finance titles get no estimate at all."""
    monkeypatch.setattr("app.h1b.role_history", lambda *a, **k: None)
    cases = {"Manager, Product Management- Card Account Participant Services": "11-3021",
             "Engineering Manager, Payments": "11-3021", "Senior Solutions Architect": "15-1299",
             "IT Support Technician": "15-1232", "SAP FICO Consultant": "15-1299", "Senior Data Engineer": "15-1243",
             "Backend Software Engineer": "15-1252", "Senior Product Designer": "15-1255",
             "Technical Writer II": "27-3042", "Principal Architect": "15-1299"}
    for title, soc in cases.items():
        assert oflc.soc_for(session, "X", title) == (soc, "title"), title
    assert oflc.soc_for(session, "X", "Account Executive") is None
    assert oflc.soc_for(session, "X", "Financial Analyst") is None


def test_titles_learned_from_filings_come_before_the_rules(session, monkeypatch):
    """Employers file most "Project Manager" titles as 15-1299, not as managers: the learned table wins, and level
    words, brackets and a team after a dash don't change the title."""
    monkeypatch.setattr("app.h1b.role_history", lambda *a, **k: None)
    assert oflc.title_key("Sr. Software Engineer II (Remote)") == "software engineer"
    assert oflc.title_key("Data Engineer - Payments") == "data engineer"
    learned = {"project manager": {"15-1299": 30, "11-3021": 10}, "rare software title": {"15-1299": 2}}
    assert oflc.import_title_socs(session, learned) == 1  # under 5 filings: not kept
    assert oflc.soc_for(session, "X", "Senior Project Manager (Hybrid)") == ("15-1299", "filings")
    assert oflc.soc_for(session, "X", "Rare Software Title") == ("15-1252", "title")  # falls back to the rules


def test_wage_years_are_read_from_the_small_county_table(session, tmp_path):
    """Listing the loaded years once scanned all of oflc_wages (1.5M rows, 8 s cold on the server), on the first page
    after every restart and once an hour."""
    from sqlalchemy import event

    from app import db
    _load(session, tmp_path)
    oflc.clear_caches()
    seen = []
    listener = lambda conn, cur, stmt, *a: seen.append(stmt)  # noqa: E731
    event.listen(db.engine, "before_cursor_execute", listener)
    try:
        assert oflc.years(session) == ["2026-27", "2025-26"]
    finally:
        event.remove(db.engine, "before_cursor_execute", listener)
    assert seen and not any("oflc_wages" in s for s in seen)


def test_a_remote_job_is_judged_at_the_employers_own_h1b_worksites(session, tmp_path):
    from app import h1b
    from app.models import H1BRole, H1BSponsor

    _load(session, tmp_path)
    session.add_all([
        H1BSponsor(name="Acme Data Inc", name_key="acme data", filings=50),
        H1BRole(name_key="acme data", soc_code="15-1252", soc_title="Software Developers", filings=50,
                top_titles=["Software Engineer"], top_cities=["Austin, TX", "Nowhere, ZZ"]),
    ])
    session.commit()
    h1b._index = None
    args = {"company": "Acme Data", "title": "Software Engineer", "pay_min": 125_000, "pay_max": None,
            "period": "year", "currency": "USD", "places": []}
    assert oflc.job_levels(session, **args) is None  # no place and not remote: nothing
    out = oflc.job_levels(session, **args, remote=True, detail=True)
    assert (out["place"], out["place_by"], out["level"], out["soc_by"]) == ("Austin, TX", "employer", 2, "employer")
    # a job that names its place is judged there, and says so
    placed = oflc.job_levels(session, **(args | {"places": [("San Jose", "CA")]}), remote=True)
    assert placed["place_by"] == "posting"
    # an employer with no H-1B filings gives no estimate for a remote job
    assert oflc.job_levels(session, **(args | {"company": "Nobody Inc"}), remote=True) is None
    h1b._index = None
