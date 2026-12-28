from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_up

from app.main import app
from app.models import Company, Job
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob


def nj(ext_id, title, location="New York, NY", description="", company_name=""):
    return NormalizedJob(external_id=ext_id, title=title, url=f"https://x/{ext_id}", locations=[location],
                         description=description, company_name=company_name)


@pytest.fixture()


def client(session, now):
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now - timedelta(hours=1))  # baseline poll
    process_company(session, acme, [
        nj("1", "Data Analyst", "Austin, TX", "Requires 1+ years of SQL experience."),
        nj("2", "Business Intelligence Developer", "Toronto, ON"),
        nj("3", "Senior Software Engineer", "Seattle, WA", "8+ years of professional experience."),
        nj("4", "Mainframe Programmer", "London, UK"),
        nj("5", "Data Engineer", "Remote", "Must be a US citizen."),
    ], prefs, now)
    session.commit()
    with TestClient(app) as c:
        sign_up(c)
        yield c


def titles(resp):
    assert resp.status_code == 200, resp.text
    return sorted(j["title"] for j in resp.json()["items"])


def test_any_role_searchable(client):
    assert titles(client.get("/api/jobs", params={"q": "mainframe"})) == ["Mainframe Programmer"]


def test_related_role_search(client):
    resp = client.get("/api/jobs", params={"q": "data analyst"})
    assert titles(resp) == ["Business Intelligence Developer", "Data Analyst"]
    assert "business intelligence" in resp.json()["related_terms"]
    assert titles(client.get("/api/jobs", params={"q": "data analyst", "related": False})) == ["Data Analyst"]


def test_no_sponsor_hidden_by_default(client):
    assert "Data Engineer" not in titles(client.get("/api/jobs"))
    assert "Data Engineer" in titles(client.get("/api/jobs", params={"hide_no_sponsor": False}))


def test_location_filters(client):
    assert titles(client.get("/api/jobs", params={"countries": "Canada"})) == ["Business Intelligence Developer"]
    assert titles(client.get("/api/jobs", params={"countries": "United States", "states": "TX"})) == ["Data Analyst"]
    assert titles(client.get("/api/jobs", params={"countries": "United States", "cities": "Seattle"})) == ["Senior Software Engineer"]
    assert titles(client.get("/api/jobs", params=[("countries", "Canada"), ("countries", "United Kingdom")])) == [
        "Business Intelligence Developer", "Mainframe Programmer"]


def test_location_facets(client):
    facets = client.get("/api/facets/locations", params={"country": "United States"}).json()
    assert {c["name"] for c in facets["countries"]} >= {"United States", "Canada", "United Kingdom"}
    assert {s["name"] for s in facets["states"]} == {"TX", "WA"}


def test_location_counts_leave_out_non_it_jobs(client, session, now):
    """The picker counts what the IT feed shows (2026-12-11): a line cook in Dallas adds no Dallas or TX count."""
    from app import main

    acme = session.query(Company).filter_by(slug="acme").one()
    process_company(session, acme, [nj("1", "Data Analyst", "Austin, TX"), nj("6", "Line Cook", "Dallas, TX")],
                    get_prefs(session), now)
    session.commit()
    main._facets.update(at=None, rows=[])
    facets = client.get("/api/facets/locations", params={"country": "United States", "state": "TX"}).json()
    assert {c["name"]: c["count"] for c in facets["states"]}["TX"] == 1
    assert "Dallas" not in {c["name"] for c in facets["cities"]}


def test_experience_filters(client):
    assert titles(client.get("/api/jobs", params={"exp_levels": "senior"})) == ["Senior Software Engineer"]
    assert titles(client.get("/api/jobs", params={"exp_levels": "entry"})) == ["Data Analyst"]
    jobs = client.get("/api/jobs", params={"max_years": 3}).json()["items"]
    assert "Senior Software Engineer" not in [j["title"] for j in jobs]
    analyst = next(j for j in jobs if j["title"] == "Data Analyst")
    assert analyst["min_years"] == 1 and analyst["exp_level"] == "entry"


def test_tracker_flow(client):
    job = client.get("/api/jobs", params={"q": "mainframe"}).json()["items"][0]
    created = client.post("/api/applications", json={"job_id": job["id"], "status": "applied"})
    assert created.status_code == 201
    app_id = created.json()["id"]
    assert created.json()["applied_at"] is not None
    assert client.post("/api/applications", json={"job_id": job["id"]}).status_code == 409

    tracked = client.get("/api/jobs", params={"q": "mainframe"}).json()["items"][0]
    assert tracked["application"] == {"id": app_id, "status": "applied"}
    assert titles(client.get("/api/jobs", params={"tracked": "untracked", "q": "mainframe"})) == []

    patched = client.patch(f"/api/applications/{app_id}", json={"status": "interviewing", "notes": "Phone screen Fri"})
    assert patched.json()["status"] == "interviewing" and patched.json()["notes"] == "Phone screen Fri"
    assert client.patch(f"/api/applications/{app_id}", json={"status": "bogus"}).status_code == 400

    manual = client.post("/api/applications", json={"company": "Elsewhere", "title": "Analyst", "status": "saved"})
    assert manual.status_code == 201 and manual.json()["applied_at"] is None
    assert len(client.get("/api/applications").json()) == 2
    assert client.delete(f"/api/applications/{app_id}").status_code == 204
    assert len(client.get("/api/applications").json()) == 1


def test_applied_jobs_leave_the_feed_when_asked(client):
    """The Feed sends hide_applied=true: a job you applied to (any status past "saved") leaves it; saved ones stay."""
    job = client.get("/api/jobs", params={"q": "mainframe"}).json()["items"][0]
    app_id = client.post("/api/applications", json={"job_id": job["id"], "status": "saved"}).json()["id"]
    assert titles(client.get("/api/jobs", params={"q": "mainframe", "hide_applied": True})) != []
    client.patch(f"/api/applications/{app_id}", json={"status": "applied"})
    assert titles(client.get("/api/jobs", params={"q": "mainframe", "hide_applied": True})) == []
    assert titles(client.get("/api/jobs", params={"q": "mainframe"})) != []  # shown when not asked to hide
    client.patch(f"/api/applications/{app_id}", json={"status": "interviewing"})
    assert titles(client.get("/api/jobs", params={"q": "mainframe", "hide_applied": True, "sort": "posted"})) == []


def test_recruiter_links_without_hunter(client, monkeypatch):
    monkeypatch.setattr("app.recruiters.settings.hunter_api_key", "")
    job = client.get("/api/jobs", params={"q": "data analyst", "related": False}).json()["items"][0]
    data = client.get(f"/api/jobs/{job['id']}/recruiters").json()
    assert data["hunter_configured"] is False and data["hunter"] is None
    assert any("linkedin.com/search/results/people" in link["url"] and "Acme" in link["url"] for link in data["links"])
    looked_up = client.post(f"/api/jobs/{job['id']}/recruiters").json()
    assert "HUNTER_API_KEY" in looked_up["hunter"]["error"]


def test_cross_source_duplicate_flagged(session, now):
    prefs = get_prefs(session)
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    agg = Company(name="Adzuna", ats="themuse", slug="us")
    session.add_all([acme, agg])
    session.flush()
    for c in (acme, agg):
        process_company(session, c, [], prefs, now - timedelta(hours=1))
    [original] = process_company(session, acme, [nj("1", "Data Analyst")], prefs, now)
    [dup] = process_company(session, agg, [nj("z9", "Data Analyst", company_name="Acme, Inc.")], prefs, now,
                            complete=False)
    assert dup.is_repost and dup.repost_of_id == original.id
    assert dup.events[0].kind == "duplicate"


def _board_and_list(session, now):
    prefs = get_prefs(session)
    board = Company(name="Rbfcu", ats="workday", slug="rbfcu|wd503|Jobs")
    simplify = Company(name="SimplifyJobs: New Grad", ats="simplify", slug="new-grad")
    session.add_all([board, simplify])
    session.flush()
    for c in (board, simplify):
        process_company(session, c, [], prefs, now - timedelta(hours=1))
    return prefs, board, simplify


def _workday_job(location="San Antonio, TX", ext="JR1"):
    return NormalizedJob(external_id=ext, title="Collections Business Analyst", locations=[location],
                         url=f"https://rbfcu.wd503.myworkdayjobs.com/Jobs/job/San-Antonio/Analyst_{ext}",
                         description="A full description of the role. " * 30)


def _simplify_job(location="San Antonio, TX", ext="s1", url_ext="JR1"):
    # SimplifyJobs keeps a stub description and links the posting with a locale prefix and a different place format.
    return NormalizedJob(external_id=ext, title="Collections Business Analyst", locations=[location],
                         url=f"https://rbfcu.wd503.myworkdayjobs.com/en-US/Jobs/job/San-Antonio/Analyst_{url_ext}?src=simplify",
                         description="Category: Data. Terms: New grad.", company_name="RBFCU")


def test_aggregator_copy_of_a_board_job_is_a_duplicate(session, now):
    prefs, board, simplify = _board_and_list(session, now)
    [original] = process_company(session, board, [_workday_job("ASC - San Antonio")], prefs, now)
    [copy] = process_company(session, simplify, [_simplify_job()], prefs, now + timedelta(minutes=5), complete=False)
    assert copy.is_repost and copy.repost_of_id == original.id and copy.events[0].kind == "duplicate"


def test_board_job_found_after_its_aggregator_copy_wins(session, now):
    prefs, board, simplify = _board_and_list(session, now)
    [copy] = process_company(session, simplify, [_simplify_job()], prefs, now, complete=False)
    session.commit()
    [own] = process_company(session, board, [_workday_job()], prefs, now + timedelta(minutes=5))
    session.commit()
    session.refresh(copy)
    assert not own.is_repost
    assert copy.is_repost and copy.repost_of_id == own.id
    assert [e.kind for e in copy.events][-1] == "duplicate"


def test_same_title_in_another_city_is_not_a_duplicate(session, now):
    prefs, board, simplify = _board_and_list(session, now)
    process_company(session, board, [_workday_job("Austin, TX")], prefs, now)
    [other] = process_company(session, simplify, [_simplify_job("San Antonio, TX", url_ext="JR9")], prefs,
                              now + timedelta(minutes=5), complete=False)
    assert not other.is_repost


def test_url_key():
    from app.pipeline.dedupe import url_key

    assert url_key("https://jobs.ashbyhq.com/x/123/application") == url_key("https://jobs.ashbyhq.com/x/123")
    assert url_key("https://a.wd5.myworkdayjobs.com/en-US/Jobs/job/X_1?q=1") == url_key("https://a.wd5.myworkdayjobs.com/Jobs/job/X_1")
    assert url_key("https://boards.greenhouse.io/a/jobs/1") != url_key("https://boards.greenhouse.io/a/jobs/2")


def test_add_company_from_careers_url(client):
    r = client.post("/api/companies/from-url", json={"url": "https://jobs.lever.co/acme-labs/abc-123"})
    assert r.status_code == 200, r.text
    assert r.json()["added"] is True and r.json()["company"]["ats"] == "lever" and r.json()["company"]["slug"] == "acme-labs"
    again = client.post("/api/companies/from-url", json={"url": "jobs.lever.co/acme-labs"})
    assert again.json()["added"] is False


def test_search_ranks_typed_words_before_related_roles(client):
    items = client.get("/api/jobs", params={"q": "analyst data"}).json()["items"]
    assert [j["title"] for j in items] == ["Data Analyst", "Business Intelligence Developer"]


def test_search_related_roles_can_be_switched_off(client):
    params = {"q": "data analyst"}
    assert titles(client.get("/api/jobs", params=params)) == ["Business Intelligence Developer", "Data Analyst"]
    # "Exact title" (related=false) and switching one related role off both drop the related match.
    assert titles(client.get("/api/jobs", params={**params, "related": "false"})) == ["Data Analyst"]
    assert titles(client.get("/api/jobs", params={**params, "skip": ["business intelligence", "bi developer"]})) == ["Data Analyst"]


def test_data_engineer_relates_to_data_platform_roles():
    from app.pipeline.search import distinct_roles, expand_query

    related = distinct_roles(expand_query("data engineer")[1:], ["data engineer"])
    assert "analytics platform" in related and "data platform" in related
    assert "marketing analyst" not in related


def test_posted_within_filter(client, session, now):
    from app.models import Job

    # The filter compares with the real clock, while the fixture's `now` is a fixed date: date the jobs from today.
    today = datetime.now(timezone.utc)
    old = session.query(Job).filter_by(title="Data Analyst").one()
    old.posted_at = old.listed_at = today - timedelta(days=10)
    session.query(Job).filter_by(title="Business Intelligence Developer").one().listed_at = today - timedelta(hours=1)
    session.commit()
    recent = titles(client.get("/api/jobs", params={"posted_within_hours": 72}))
    assert "Data Analyst" not in recent and "Business Intelligence Developer" in recent
    assert "Data Analyst" in titles(client.get("/api/jobs", params={"posted_within_hours": 24 * 30}))


def test_verify_closes_a_job_whose_apply_page_is_gone(client):
    import httpx
    import respx

    job = client.get("/api/jobs", params={"q": "mainframe"}).json()["items"][0]
    with respx.mock:
        respx.get(job["url"]).mock(return_value=httpx.Response(404))
        resp = client.post(f"/api/jobs/{job['id']}/verify").json()
    assert resp["open"] is False and resp["closed_at"]
    assert job["id"] not in [j["id"] for j in client.get("/api/jobs").json()["items"]]


def test_verify_answers_even_when_the_database_is_locked(client, monkeypatch):
    import httpx
    import respx
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    job = client.get("/api/jobs", params={"q": "mainframe"}).json()["items"][0]

    def locked(self):
        raise OperationalError("COMMIT", {}, Exception("database is locked"))

    monkeypatch.setattr(Session, "commit", locked)
    with respx.mock:
        respx.get(job["url"]).mock(return_value=httpx.Response(404))
        resp = client.post(f"/api/jobs/{job['id']}/verify")
    assert resp.status_code == 200 and resp.json()["open"] is False and resp.json()["saved"] is False


def test_verify_gives_up_on_a_slow_apply_page_after_its_deadline(client, monkeypatch):
    import asyncio

    import app.main as main
    from app.pipeline import liveness

    async def slow(client_, url):
        await asyncio.sleep(5)
        return False, "gone"

    monkeypatch.setattr(main, "VERIFY_DEADLINE", 0.2)
    monkeypatch.setattr(liveness, "check", slow)
    job = client.get("/api/jobs", params={"q": "mainframe"}).json()["items"][0]
    resp = client.post(f"/api/jobs/{job['id']}/verify").json()
    assert resp["open"] is None and not resp.get("closed_at")


def test_job_list_reports_when_its_count_is_capped(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "COUNT_CAP", 1)
    page = client.get("/api/jobs").json()
    assert page["total"] == 1 and page["total_capped"] is True


def test_related_roles_are_suggested_and_only_searched_when_picked(client):
    page = client.get("/api/jobs", params={"q": "mainframe", "related": "false"}).json()
    plain = {j["id"] for j in page["items"]}
    assert page["related_terms"] is not None  # suggestions are always returned
    picked = client.get("/api/jobs", params={"q": "mainframe", "related": "false", "also": ["data analyst"]}).json()
    assert plain <= {j["id"] for j in picked["items"]}
    assert client.get("/api/roles/suggestions", params={"roles": ["data analyst"]}).status_code == 200


def test_repeat_kinds_labelled_and_filterable(client, session, now):
    acme = session.query(Company).filter_by(slug="acme").one()
    agg = Company(name="Adzuna: data", ats="adzuna", slug="data")
    session.add(agg)
    session.flush()
    prefs = get_prefs(session)
    old = nj("6", "Product Manager", "Austin, TX")
    old.posted_at = now - timedelta(days=40)
    process_company(session, acme, [nj("1", "Data Analyst", "Austin, TX", "Requires 1+ years of SQL experience."),
                                    nj("2", "Business Intelligence Developer", "Toronto, ON"),
                                    nj("3", "Senior Software Engineer", "Seattle, WA", "8+ years of professional experience."),
                                    nj("4", "Mainframe Programmer", "London, UK"),
                                    nj("5", "Data Engineer", "Remote", "Must be a US citizen."), old], prefs, now)
    process_company(session, agg, [], prefs, now)  # the aggregator's baseline poll
    process_company(session, agg, [nj("a1", "Data Analyst", "Austin, TX", "Requires 1+ years of SQL experience.", "Acme")],
                    prefs, now + timedelta(minutes=5))
    session.commit()

    assert "Product Manager" not in titles(client.get("/api/jobs"))  # repeats stay hidden by default
    items = client.get("/api/jobs", params={"show_reposts": True}).json()["items"]
    kinds = {(j["title"], j["source"]): j["repost_kind"] for j in items}
    assert kinds[("Product Manager", "greenhouse")] == "resurfaced"
    assert kinds[("Data Analyst", "adzuna")] == "duplicate"
    assert kinds[("Data Analyst", "greenhouse")] is None

    only = client.get("/api/jobs", params={"show_reposts": True, "repeat_kinds": ["resurfaced"]}).json()["items"]
    assert {(j["title"], j["repost_kind"]) for j in only if j["repost_kind"]} == {("Product Manager", "resurfaced")}
    # Some kinds ticked: the page comes from two index walks (normal jobs, ticked repeats) merged in sort order.
    # It must hold the same jobs, in the same order, as showing every kind and dropping the unticked ones.
    for sort in ["newest", "posted", "company", "sponsor"]:
        every = client.get("/api/jobs", params={"show_reposts": True, "sort": sort, "hide_no_sponsor": False}).json()["items"]
        expected = [j["id"] for j in every if j["repost_kind"] in (None, "resurfaced")]
        got = client.get("/api/jobs", params={"show_reposts": True, "repeat_kinds": ["resurfaced"], "sort": sort,
                                              "hide_no_sponsor": False}).json()["items"]
        if sort in ("newest", "posted"):  # orders with an id tie-break: exactly the same
            assert [j["id"] for j in got] == expected, sort
        else:  # company / H-1B order has no tie-break (ties come in index order): same jobs, valid order
            assert sorted(j["id"] for j in got) == sorted(expected), sort
            key = "company" if sort == "company" else "h1b_filings"
            values = [j[key] for j in got]
            assert values == (sorted(values) if sort == "company" else sorted(values, key=lambda v: -(v or -1))), sort
        page2 = client.get("/api/jobs", params={"show_reposts": True, "repeat_kinds": ["resurfaced"], "sort": sort,
                                                "hide_no_sponsor": False, "limit": 2, "offset": 2}).json()["items"]
        assert [j["id"] for j in page2] == [j["id"] for j in got][2:4], sort  # pages follow the same order

    dup = next(j for j in items if j["repost_kind"] == "duplicate")
    detail = client.get(f"/api/jobs/{dup['id']}").json()
    assert detail["repost_of"]["company"] == "Acme" and detail["repost_of"]["closed_at"] is None


def test_student_visa_and_everify_signals(client, session, now):
    acme = session.query(Company).filter_by(slug="acme").one()
    process_company(session, acme, [
        nj("1", "Data Analyst", "Austin, TX", "Requires 1+ years of SQL experience."),
        nj("2", "Business Intelligence Developer", "Toronto, ON"),
        nj("3", "Senior Software Engineer", "Seattle, WA", "8+ years of professional experience."),
        nj("4", "Mainframe Programmer", "London, UK"),
        nj("5", "Data Engineer", "Remote", "Must be a US citizen."),
        nj("7", "Analytics Engineer", "Boston, MA",
           "We're happy to sponsor international candidates (e.g., STEM OPT, OPT, H1B). We participate in E-Verify."),
        nj("8", "Data Scientist", "Boston, MA", "This role is not eligible for visa sponsorship (H1B, OPT/CPT, TN etc)."),
    ], get_prefs(session), now + timedelta(minutes=5))
    session.commit()
    items = {j["title"]: j for j in client.get("/api/jobs", params={"hide_no_sponsor": False}).json()["items"]}
    assert items["Analytics Engineer"]["student_visa"] == "welcome" and items["Analytics Engineer"]["everify_text"]
    assert items["Data Scientist"]["student_visa"] == "excluded" and items["Data Scientist"]["no_sponsor"]
    assert "Data Scientist" not in titles(client.get("/api/jobs"))  # ruling out OPT/CPT hides it like "no sponsorship"
    detail = client.get(f"/api/jobs/{items['Analytics Engineer']['id']}").json()
    assert detail["h1b_roles"] is None  # no H-1B data imported in this test


def test_fresh_counts_in_one_request(client, session):
    from app.models import Job

    today = datetime.now(timezone.utc)
    for title, hours in (("Data Analyst", 0.5), ("Business Intelligence Developer", 3), ("Mainframe Programmer", 30)):
        session.query(Job).filter_by(title=title).one().listed_at = today - timedelta(hours=hours)
    session.query(Job).filter_by(title="Senior Software Engineer").one().listed_at = today - timedelta(hours=12)
    session.commit()
    page = client.get("/api/jobs", params={"fresh_counts": True, "countries": ["United States", "Canada", "United Kingdom"]}).json()
    assert page["fresh"] == {"1": 1, "6": 2, "24": 3} and page["items"] == []


def test_job_lists_are_cached_until_something_changes(client, session):
    first = client.get("/api/jobs", params={"q": "analyst"})
    assert first.headers["X-Cache"] == "miss"
    assert client.get("/api/jobs", params={"q": "analyst"}).headers["X-Cache"] == "hit"
    job_id = first.json()["items"][0]["id"]
    client.post("/api/applications", json={"job_id": job_id, "status": "applied"})  # any change clears the cache
    again = client.get("/api/jobs", params={"q": "analyst"})
    assert again.headers["X-Cache"] == "miss" and again.json()["items"][0]["application"]["status"] == "applied"


def test_adding_or_removing_a_role_updates_for_you_at_once(client):
    for_you = lambda: titles(client.get("/api/jobs", params={"alert_roles_only": True, "hide_no_sponsor": False}))  # noqa: E731
    prefs = client.get("/api/prefs").json()
    assert "Mainframe Programmer" not in for_you() and "Data Analyst" in for_you()
    client.put("/api/prefs", json={**prefs, "include_keywords": [*prefs["include_keywords"], "mainframe"]})
    assert "Mainframe Programmer" in for_you()  # no waiting for a background recheck
    client.put("/api/prefs", json={**prefs, "include_keywords": [k for k in prefs["include_keywords"] if k != "data analyst"]})
    assert "Mainframe Programmer" not in for_you() and "Data Analyst" not in for_you()


def test_ranked_search_pages_in_the_same_order_as_one_page(client):
    params = {"q": "data analyst", "countries": ["United States", "Canada", "United Kingdom"], "hide_no_sponsor": False}
    whole = [j["id"] for j in client.get("/api/jobs", params={**params, "limit": 50}).json()["items"]]
    paged = [j["id"] for off in range(len(whole)) for j in client.get("/api/jobs", params={**params, "limit": 1, "offset": off}).json()["items"]]
    assert len(whole) >= 2 and paged == whole
    titles_in_order = [j["title"] for j in client.get("/api/jobs", params={**params, "limit": 50}).json()["items"]]
    assert titles_in_order[0] == "Data Analyst"  # the exact title ranks before related roles


def test_symbols_only_search_returns_nothing_quickly(client):
    page = client.get("/api/jobs", params={"q": "*&^%$"}).json()
    assert page["total"] == 0 and page["items"] == []


def test_tracked_only_filter(client):
    job_id = client.get("/api/jobs", params={"q": "mainframe", "countries": "United Kingdom"}).json()["items"][0]["id"]
    client.post("/api/applications", json={"job_id": job_id, "status": "saved"})
    tracked = client.get("/api/jobs", params={"tracked": "tracked", "countries": "United Kingdom"}).json()["items"]
    assert [j["id"] for j in tracked] == [job_id]


def test_companies_list_busiest_first_and_searchable(client, session):
    other = Company(name="Zqglobex", ats="lever", slug="zqglobex")
    session.add(other)
    session.commit()
    names = [c["name"] for c in client.get("/api/companies", params={"limit": 50_000}).json()]
    assert names[0] == "Acme" and "Zqglobex" in names  # Acme has the open jobs; the YAML sources have none

    assert [c["name"] for c in client.get("/api/companies", params={"q": "zqglob"}).json()] == ["Zqglobex"]
    assert "Zqglobex" in [c["name"] for c in client.get("/api/companies", params={"q": "lever", "limit": 50_000}).json()]
    assert [c["name"] for c in client.get("/api/companies", params={"limit": 1}).json()] == ["Acme"]  # busiest only


def test_a_job_found_closed_leaves_cached_feed_pages_at_once(client, monkeypatch):
    """Opening a job checks its apply page; when that closes it, the next feed request mustn't show it from the
    60-second page cache (it did, until the cache was cleared on close)."""
    from app.pipeline import liveness

    async def gone(client_, url):
        return False, "the posting is gone (404)"

    params = {"hide_no_sponsor": False}
    before = client.get("/api/jobs", params=params).json()["items"]
    assert client.get("/api/jobs", params=params).headers["X-Cache"] == "hit"  # the page is cached
    target = before[0]
    monkeypatch.setattr(liveness, "check", gone)
    assert client.post(f"/api/jobs/{target['id']}/verify").json()["closed_at"] is not None
    after = client.get("/api/jobs", params=params)
    assert target["id"] not in [j["id"] for j in after.json()["items"]]


def test_sponsor_likely_verdict_and_filter(client, session):
    from app.models import Job

    jobs = {j.title: j for j in session.query(Job)}
    jobs["Data Analyst"].h1b_filings = 250  # likely: 10+ filings
    jobs["Senior Software Engineer"].h1b_filings = 3  # possible: a few filings
    jobs["Business Intelligence Developer"].everify = "yes"  # possible: E-Verify only (STEM OPT)
    jobs["Mainframe Programmer"].sponsors_text = True  # likely: the posting says so
    jobs["Data Engineer"].h1b_filings = 900  # ruled out by its text, whatever the filings
    session.commit()
    from app import main

    main._jobs_cache.clear()
    all_jobs = client.get("/api/jobs", params={"hide_no_sponsor": False}).json()["items"]
    assert {j["title"]: j["sponsor_likely"] for j in all_jobs} == {
        "Data Analyst": "likely", "Senior Software Engineer": "possible",
        "Business Intelligence Developer": "possible", "Mainframe Programmer": "likely", "Data Engineer": "ruled_out"}
    likely = {"hide_no_sponsor": False, "sponsor_likely": "likely"}
    assert titles(client.get("/api/jobs", params=likely)) == ["Data Analyst", "Mainframe Programmer"]
    assert titles(client.get("/api/jobs", params={**likely, "sponsor_likely": "possible"})) == [
        "Business Intelligence Developer", "Data Analyst", "Mainframe Programmer", "Senior Software Engineer"]


def test_startup_survives_a_locked_database(monkeypatch):
    """A locked database during the startup backfill used to end the startup; now it's retried later."""
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import OperationalError

    from app import main
    started = []

    def locked():
        raise OperationalError("UPDATE jobs ...", {}, Exception("database is locked"))

    monkeypatch.setattr(main, "backfill", locked)
    monkeypatch.setattr(main, "_backfill_until_done", lambda: started.append(True))
    with TestClient(main.app) as client:
        assert client.get("/api/status").status_code == 200
    assert started == [True]


def test_status_counts_are_served_at_once_and_recounted_in_the_background(session, monkeypatch):
    import threading
    import time as _time

    from app import main

    main._status_counts.clear()
    first = main._counts(session)  # nothing counted yet: this one waits
    assert "open_jobs" in first
    main._status_counts["at"] = _time.monotonic() - 120  # stale
    started = threading.Event()
    real = main._recount
    monkeypatch.setattr(main, "_recount", lambda s: (started.set(), _time.sleep(0.3), real(s)))
    t = _time.monotonic()
    again = main._counts(session)
    assert _time.monotonic() - t < 0.1 and again is main._status_counts  # served stale, at once
    assert started.wait(2)  # and recounted in the background
    for _ in range(100):
        if _time.monotonic() - main._status_counts["at"] < 60:
            break
        _time.sleep(0.05)
    assert _time.monotonic() - main._status_counts["at"] < 60
    main._status_counts.clear()


def test_h1b_sponsors_filter_in_every_sort(client, session):
    from app.models import Job

    for job in session.query(Job):
        job.h1b_filings = 25 if job.title in ("Data Analyst", "Senior Software Engineer") else 0
    session.commit()
    for sort in ("newest", "posted", "company", "sponsor"):
        got = titles(client.get("/api/jobs", params={"sponsors_only": True, "sort": sort, "countries": []}))
        assert got == ["Data Analyst", "Senior Software Engineer"], sort


def test_h1b_sponsors_filter_does_not_start_from_the_sponsor_index(session):
    # As a plain range, SQLite read every sponsored open job through ix_jobs_by_sponsor and sorted them by
    # date (5-32 s on 1.8M jobs). Written as +jobs.h1b_filings it walks the date index for one page.
    from sqlalchemy import text

    # The statement list_jobs sends for "All jobs, newest found, H-1B sponsors only" (traced 2026-11-11).
    sql = ("SELECT jobs.id FROM jobs WHERE jobs.closed_at IS NULL AND jobs.is_repost IS 0 AND +jobs.h1b_filings > 0 "
           "ORDER BY jobs.first_seen_at DESC, jobs.id DESC LIMIT 50")
    plan = " ".join(str(r[-1]) for r in session.execute(text("EXPLAIN QUERY PLAN " + sql)))
    assert "ix_jobs_by_found_v2" in plan and "TEMP B-TREE FOR ORDER BY" not in plan, plan


def test_consultancies_get_a_badge_and_are_hidden_only_when_asked(client, session):
    from app.models import Job

    for job in session.query(Job):
        job.employer_kind = {"Data Analyst": "consultancy", "Senior Software Engineer": "staffing"}.get(job.title, "")
    session.commit()
    everything = client.get("/api/jobs", params={"countries": [], "hide_no_sponsor": False}).json()["items"]
    kinds = {j["title"]: j["employer_kind"] for j in everything}
    assert kinds["Data Analyst"] == "consultancy" and kinds["Senior Software Engineer"] == "staffing"
    assert "Data Analyst" in kinds  # the API shows them unless asked (the Feed asks by default since 2026-12-17)
    hidden = titles(client.get("/api/jobs", params={"countries": [], "hide_no_sponsor": False, "hide_consultancies": True}))
    assert "Data Analyst" not in hidden and "Senior Software Engineer" not in hidden and "Data Engineer" in hidden


def test_hiding_consultancies_reads_the_staffing_index_not_job_rows(session):
    """employer_kind sits past the description: reading it per walked job took over 2 minutes for one entry-level
    page on the server (2026-12-17). The filter is a lookup by id in the partial ix_jobs_staffing."""
    from sqlalchemy import text as sql

    plan = " ".join(r[-1] for r in session.execute(sql(
        "EXPLAIN QUERY PLAN SELECT id FROM jobs INDEXED BY ix_jobs_by_listed_v2 WHERE closed_at IS NULL AND "
        "is_repost = 0 AND NOT EXISTS (SELECT 1 FROM jobs staff INDEXED BY ix_jobs_staffing WHERE "
        "staff.employer_kind IN ('consultancy', 'staffing') AND staff.closed_at IS NULL AND staff.id = jobs.id) "
        "ORDER BY listed_at DESC LIMIT 50")))
    assert "ix_jobs_staffing" in plan and "COVERING INDEX ix_jobs_by_listed_v2" in plan


def test_a_users_own_roles_walk_the_sort_index_not_every_matching_job(session):
    """For you with several users adds the user's own roles as a full-text id list. As a plain IN, SQLite started from
    every job ever matching those roles and read each row past its description, then sorted: 4-50 s a page on the
    server (2026-12-17). Written "+jobs.id IN", the date index is walked (index-only) and each id checked."""
    from sqlalchemy import text as sql

    plan = " ".join(r[-1] for r in session.execute(sql(
        "EXPLAIN QUERY PLAN SELECT id FROM jobs WHERE closed_at IS NULL AND is_repost IS 0 AND role_match IS 1 AND "
        "it_role IS NOT 'other' AND +jobs.id IN (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH 'engineer') "
        "ORDER BY listed_at DESC, id DESC LIMIT 50")))
    assert "COVERING INDEX ix_jobs_by_listed_v2" in plan and "TEMP B-TREE FOR ORDER BY" not in plan
    src = open(__import__("app.main", fromlist=["x"]).__file__, encoding="utf-8").read()
    assert 'literal_column("+jobs.id").in_(matches.columns' in src  # _own_roles writes it that way


def test_job_employer_kind_rules():
    from app.h1b import SponsorIndex, job_employer_kind

    idx = SponsorIndex([("yash technologies", 68, "consultancy"), ("google", 9000, ""), ("mix", 10, "consultancy"),
                        ("mix holdings", 30, "")])
    assert job_employer_kind("Yash Technologies, Inc", "successfactors", idx) == "consultancy"
    assert job_employer_kind("Google", "greenhouse", idx) == ""
    assert job_employer_kind("Mix", "lever", idx) == ""  # a minority of its filings: hires mostly for itself
    assert job_employer_kind("Talent Software Services", "jobdiva", idx) == "staffing"  # a staffing agency's system
    assert job_employer_kind("Blue Ridge Consulting Group", "lever", idx) == "consultancy"  # the name says so
    assert job_employer_kind("TekPro Staffing", "ashby", idx) == "staffing"
    assert job_employer_kind("Stripe", "greenhouse", idx) == ""
    assert job_employer_kind("SynergisticIT", "jsearch", idx) == "staffing"  # a paid training-and-placement firm


def test_non_it_jobs_are_hidden_by_default_and_shown_with_it_only_off(session, now):
    """FreshJobs is an IT job feed (2026-11-19): clearly non-IT jobs (pipeline/tech_roles) are hidden unless the
    Feed's "Show non-IT jobs" sends it_only=false; jobs not labelled yet (it_role NULL) are shown."""
    from app.models import Job

    co = Company(name="Clinic", ats="greenhouse", slug="clinic")
    session.add(co)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, co, [], prefs, now - timedelta(hours=1))
    process_company(session, co, [nj("n", "Registered Nurse", "Austin, TX"), nj("d", "Data Analyst", "Austin, TX"),
                                  nj("u", "Unlabelled Role", "Austin, TX")], prefs, now)
    session.query(Job).filter_by(title="Unlabelled Role").update({"it_role": None})
    session.commit()
    with TestClient(app) as c:
        sign_up(c)
        shown = titles(c.get("/api/jobs"))
        assert "Registered Nurse" not in shown and "Data Analyst" in shown and "Unlabelled Role" in shown
        assert "Registered Nurse" in titles(c.get("/api/jobs", params={"it_only": False}))
        nurse = next(j for j in c.get("/api/jobs", params={"it_only": False}).json()["items"]
                     if j["title"] == "Registered Nurse")
        assert nurse["it_role"] == "other"
        # "This is an IT job": shown again, and never relabelled by a later re-read.
        assert c.post(f"/api/jobs/{nurse['id']}/it-role").json()["it_role"] == "kept"
        assert "Registered Nurse" in titles(c.get("/api/jobs"))
    from app.pipeline.poller import apply_flags
    job = session.get(Job, nurse["id"])
    session.refresh(job)
    apply_flags(session, job, prefs)
    assert job.it_role == "kept"


def test_a_big_state_is_walked_in_the_sort_index(client, session, monkeypatch):
    """A state or city with many jobs is checked while walking the sort index ("+jobs.id"), never by looking each
    job up: a lookup reads the row past its description, where it_role is (state CA took 54 s, 2026-11-19)."""
    from sqlalchemy import event

    import app.main as m

    monkeypatch.setattr(m, "PLACE_WALK_MIN", 0)
    statements = []

    def seen(conn, cursor, statement, *args):
        statements.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", seen)
    try:
        assert titles(client.get("/api/jobs", params={"countries": "United States", "states": "TX"})) == ["Data Analyst"]
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert any("+jobs.id IN" in st for st in statements)


def test_counts_with_their_own_plan_match_the_lists(client, session, monkeypatch):
    """A big state and "sponsors only" are counted with their own plan (job_locations ids checked in ix_jobs_id_feed;
    a plain h1b_filings range): the count must still equal the jobs listed, alone and combined."""
    import app.main as m
    from app.models import Job

    monkeypatch.setattr(m, "PLACE_WALK_MIN", 0)
    for job in session.query(Job):
        job.h1b_filings = 25 if job.title in ("Data Analyst", "Senior Software Engineer") else 0
    session.commit()
    for params in ({"countries": "United States", "states": "TX"}, {"sponsors_only": True, "countries": []},
                   {"sponsors_only": True, "countries": "United States", "states": "TX"},
                   {"countries": "United States", "states": "TX", "alert_roles_only": True}):
        body = client.get("/api/jobs", params=params).json()
        assert body["total"] == len(body["items"]), params


def test_a_job_its_board_stopped_listing_carries_unseen_days(client, session):
    """A job its own board hasn't listed for 14+ days (Workday refusing us) gets unseen_days, a "may be closed"
    badge; a job seen recently, or a closed one, doesn't."""
    from app.main import UNSEEN_DAYS, unseen_days
    from app.models import Job

    for other in session.query(Job):  # the fixture's jobs were seen at its fixed date; make them seen today
        other.last_seen_at = datetime.now(timezone.utc)
    job = session.query(Job).filter(Job.title == "Mainframe Programmer").one()
    job.last_seen_at = datetime.now(timezone.utc) - timedelta(days=20, hours=1)
    session.commit()
    seen = {j["title"]: j["unseen_days"] for j in client.get("/api/jobs", params={"q": "mainframe"}).json()["items"]}
    assert seen == {"Mainframe Programmer": 20}
    assert client.get(f"/api/jobs/{job.id}").json()["unseen_days"] == 20
    assert all(j["unseen_days"] is None for j in client.get("/api/jobs", params={"q": "data analyst"}).json()["items"])
    job.last_seen_at = datetime.now(timezone.utc) - timedelta(days=UNSEEN_DAYS - 1)
    assert unseen_days(job) is None
    job.last_seen_at = datetime.now(timezone.utc) - timedelta(days=40)
    job.closed_at = datetime.now(timezone.utc)
    assert unseen_days(job) is None


def test_a_repeated_place_part_is_shown_once():
    from app.main import tidy_location

    assert tidy_location("Austin, TX, TX, US") == "Austin, TX, US"
    assert tidy_location("San Antonio, TX, TX") == "San Antonio, TX"
    assert tidy_location("New York, New York, NY") == "New York, NY"  # still readable
    assert tidy_location("Remote") == "Remote"
    assert tidy_location("") == ""


def test_pay_filters_keep_jobs_that_state_pay(client, session):
    """More -> "Only jobs that show pay" and a minimum pay a year (the top of the stated range, any period)."""
    from sqlalchemy import update

    session.execute(update(Job).where(Job.title == "Data Analyst").values(
        pay_min=40, pay_max=50, pay_period="hour", pay_year=104000))
    session.execute(update(Job).where(Job.title == "Senior Software Engineer").values(
        pay_min=180000, pay_max=220000, pay_period="year", pay_year=220000))
    session.commit()
    base = {"alert_roles_only": False}
    assert titles(client.get("/api/jobs", params={**base, "pay_stated": True})) == ["Data Analyst", "Senior Software Engineer"]
    assert titles(client.get("/api/jobs", params={**base, "min_pay": 150000})) == ["Senior Software Engineer"]
    assert titles(client.get("/api/jobs", params={**base, "min_pay": 100000, "sort": "posted"})) == ["Data Analyst", "Senior Software Engineer"]
    item = next(j for j in client.get("/api/jobs", params={**base, "pay_stated": True}).json()["items"] if j["title"] == "Data Analyst")
    assert (item["pay_min"], item["pay_max"], item["pay_period"]) == (40, 50, "hour")


def test_highest_pay_sort_lists_jobs_that_state_pay_best_paid_first(client, session):
    from sqlalchemy import update

    session.execute(update(Job).where(Job.title == "Data Analyst").values(
        pay_min=40, pay_max=50, pay_period="hour", pay_year=104000))
    session.execute(update(Job).where(Job.title == "Senior Software Engineer").values(
        pay_min=180000, pay_max=220000, pay_period="year", pay_year=220000))
    session.commit()
    base = {"alert_roles_only": False, "sort": "pay"}

    def in_order(params):
        resp = client.get("/api/jobs", params=params)
        assert resp.status_code == 200, resp.text
        return [j["title"] for j in resp.json()["items"]]

    assert in_order(base) == ["Senior Software Engineer", "Data Analyst"]
    assert in_order({**base, "min_pay": 150000}) == ["Senior Software Engineer"]
    # with repeats shown (the merged two-part page) the order holds too
    assert in_order({**base, "show_reposts": True, "repeat_kinds": ["repost"]})[:2] == \
        ["Senior Software Engineer", "Data Analyst"]


def test_highest_pay_sort_walks_the_pay_sort_index(session):
    from sqlalchemy import text as sql

    plan = " ".join(r[-1] for r in session.execute(sql(
        "EXPLAIN QUERY PLAN SELECT id FROM jobs WHERE closed_at IS NULL AND is_repost IS 0 AND pay_year IS NOT NULL "
        "AND it_role IS NOT 'other' ORDER BY pay_year DESC, first_seen_at DESC LIMIT 50")))
    assert "ix_jobs_by_pay" in plan and "TEMP B-TREE FOR ORDER BY" not in plan


def test_alert_pay_floor_leaves_out_only_jobs_stating_less(client, session):
    from datetime import datetime, timedelta, timezone

    from app.models import User, UserPrefs
    from app.pipeline.alerts import jobs_for

    now = datetime.now(timezone.utc)
    session.query(Job).update({Job.role_match: True, Job.us_eligible: True, Job.baseline: False,
                               Job.first_seen_at: now, Job.pay_year: None})
    session.query(Job).filter(Job.title == "Data Analyst").update({Job.pay_year: 80000})
    session.query(Job).filter(Job.title == "Senior Software Engineer").update({Job.pay_year: 220000})
    user = User(email="pay@example.com", password_hash="x", unsubscribe_token="t-pay")
    session.add(user)
    session.flush()
    prefs = UserPrefs(user_id=user.id, include_keywords=["analyst", "engineer", "scientist", "developer"],
                      exclude_keywords=[], alert_watermark=now - timedelta(hours=1), alert_min_pay=150000,
                      hide_no_sponsor=False, exclude_senior=False)
    session.add(prefs)
    session.commit()
    got = [j.title for j in jobs_for(session, user, prefs, now)]
    assert "Data Analyst" not in got and "Senior Software Engineer" in got
    assert len(got) > 1  # jobs that state no pay are kept


def test_pay_filter_reads_only_the_pay_index(session):
    from sqlalchemy import text as sql

    plan = " ".join(r[-1] for r in session.execute(sql(
        "EXPLAIN QUERY PLAN SELECT id FROM jobs WHERE pay_year >= 150000")))
    assert "ix_jobs_pay_year" in plan and "COVERING INDEX" in plan


def test_search_count_reads_the_id_index_not_job_rows(client, session):
    """A search's capped count goes through ix_jobs_id_feed (db.indexed_by): SQLite's own plan looked each match up by
    rowid and read the row past its description (14 s for a broad search in one state on the server, 2026-12-14)."""
    from sqlalchemy import event
    from sqlalchemy import text as sql_text

    import app.db as db

    sent = []

    def grab(conn, cursor, statement, *args):
        sent.append(statement)

    event.listen(db.engine, "after_cursor_execute", grab)
    try:
        r = client.get("/api/jobs", params={"q": "data analyst", "alert_roles_only": False,
                                            "countries": "United States", "states": "TX"})
    finally:
        event.remove(db.engine, "after_cursor_execute", grab)
    assert r.status_code == 200 and r.json()["total"] >= 1
    counts = [st for st in sent if "count_1" in st and "jobs_fts" in st]
    assert counts and all("FROM jobs INDEXED BY ix_jobs_id_feed" in st for st in counts)
    plan = " ".join(row[-1] for row in session.execute(sql_text("EXPLAIN QUERY PLAN " + counts[0].replace("?", "NULL"))))
    assert "ix_jobs_id_feed" in plan
    # The page itself, started from the (few) matches, reads its sort column from the same index.
    pages = [st for st in sent if "jobs_fts" in st and "ORDER BY" in st and "count_1" not in st]
    assert pages and all("FROM jobs INDEXED BY ix_jobs_id_feed" in st for st in pages)


def test_broad_search_walks_the_sort_index_for_its_page(client, session, monkeypatch):
    """A search with too many matches to start from walks the newest/posted sort index and stops after a page:
    SQLite's own plan looked every match up by rowid and read its row ("software engineer" 5-11 s, with a hidden
    state 138 s on the server, 2026-12-15)."""
    from sqlalchemy import event

    import app.db as db
    from app import main as m

    monkeypatch.setattr(m, "FTS_FIRST_MAX", 0)  # every search here counts as broad
    sent = []

    def grab(conn, cursor, statement, *args):
        sent.append(statement)

    event.listen(db.engine, "after_cursor_execute", grab)
    try:
        newest = client.get("/api/jobs", params={"q": "data analyst", "alert_roles_only": False, "sort": "newest"})
        posted = client.get("/api/jobs", params={"q": "data analyst", "alert_roles_only": False, "sort": "posted"})
    finally:
        event.remove(db.engine, "after_cursor_execute", grab)
    assert newest.status_code == posted.status_code == 200 and newest.json()["items"]
    assert {j["id"] for j in newest.json()["items"]} == {j["id"] for j in posted.json()["items"]}
    pages = [st for st in sent if "jobs_fts" in st and "ORDER BY" in st and "count_1" not in st]
    assert any("INDEXED BY ix_jobs_by_found_v2" in st for st in pages)
    assert any("INDEXED BY ix_jobs_by_listed_v2" in st for st in pages)


def test_broad_search_in_a_state_reads_its_matches_once(client, session, monkeypatch, now):
    """A broad search in a state reads its full-text matches once, narrowed to the place, into a temp table, and
    takes the count and every tier from it ("tableau developer" in CA: related roles matched 475k jobs, read twice,
    4-6 s; 2026-12-15). Same results, same order, same total."""
    from sqlalchemy import event

    import app.db as db
    import app.main as m

    beta = Company(name="Beta", ats="lever", slug="beta")
    session.add(beta)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, beta, [], prefs, now - timedelta(hours=3))  # baseline poll
    roles = ["Business Intelligence Developer", "Data Analytics Lead", "Analyst, Data", "Senior Data Analyst",
             "BI Analyst", "Data Analytics Engineer"]
    for n in range(len(roles)):  # one new job a poll, so each is listed at its own time
        process_company(session, beta, [nj(f"b{k}", t, "Dallas, TX") for k, t in enumerate(roles[:n + 1])],
                        prefs, now - timedelta(minutes=50 - n))
    session.commit()
    params = {"q": "data analyst", "alert_roles_only": False, "countries": "United States", "states": "TX",
              "sort": "posted", "it_only": False}
    before = client.get("/api/jobs", params=params).json()
    monkeypatch.setattr(m, "FTS_FIRST_MAX", 0)  # every search and tier is "broad"
    sent = []

    def grab(conn, cursor, statement, parameters, *args):
        sent.append((statement, str(parameters)))

    event.listen(db.engine, "after_cursor_execute", grab)
    try:
        after = client.get("/api/jobs", params={**params, "limit": 49, "offset": 0}).json()
    finally:
        event.remove(db.engine, "after_cursor_execute", grab)
    assert sum(st.startswith("INSERT") and "search_ids" in st and "jobs_fts" in st for st, _ in sent) == 1
    # The related roles' match list ("business intelligence" is one) is read only by that insert.
    assert "business intelligence" in after["related_terms"]
    assert [st for st, p in sent if "business intelligence" in p and not st.startswith("INSERT")
            and "LIMIT" not in st.split("jobs_fts")[-1][:60]] == []
    assert after["total"] == before["total"]
    assert len(before["items"]) >= 2 and before["related_terms"]
    assert [j["id"] for j in after["items"]] == [j["id"] for j in before["items"]][:49]


@pytest.mark.parametrize("sort", ["match", "company", "newest"])
def test_narrowed_search_keeps_results_in_every_sort(client, session, monkeypatch, sort):
    """Best match and Company A-Z searches in a state are narrowed too (Best match + "tableau developer" in CA:
    97 s cold, 22 s, 2026-12-15): the same jobs in the same order as the plain plan."""
    import app.main as m

    params = {"q": "data analyst", "alert_roles_only": False, "countries": "United States", "states": "TX",
              "sort": sort, "it_only": False}
    before = client.get("/api/jobs", params=params).json()
    monkeypatch.setattr(m, "FTS_FIRST_MAX", 0)
    after = client.get("/api/jobs", params={**params, "limit": 49}).json()
    assert before["items"] and after["total"] == before["total"]
    assert [j["id"] for j in after["items"]] == [j["id"] for j in before["items"]][:49]


def test_role_suggestions_are_warmed_for_each_users_own_roles(client, session):
    """The Roles bar asks with the person's own roles; warming only the combined list left each person's first
    load after a restart counting from scratch (10 s)."""
    from app import main
    from app.models import UserPrefs

    session.add(UserPrefs(user_id=None, include_keywords=["Data Analyst", "qa engineer"], exclude_keywords=[]))
    session.commit()
    main._suggestion_cache.clear()
    main._warm_suggestions()
    assert ("data analyst", "qa engineer") in main._suggestion_cache
    assert not main._suggestions_refreshing


def test_a_broad_search_looks_among_recent_jobs_first_with_the_same_results(session, now, monkeypatch):
    """A search too broad to start from its matches (over FTS_FIRST_MAX), sorted newest or posted, looks among jobs
    with recent ids first (main._recent_first: "engineer" built an 856k-id list, 5 s, 2026-12-19). A window's answer
    counts only when it fills the page and its last job is newer than everything below the window; otherwise the
    full query runs. Either way: the same jobs in the same order as the full query."""
    from sqlalchemy import event

    from app import db, main
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now - timedelta(hours=30))
    titles = ["Data Engineer", "Engineer, Data Platform", "Senior Data Engineer", "ETL Developer", "Data Analyst",
              "Software Engineer", "Nurse", "Data Engineer II"]
    for i, t in enumerate(titles):  # found an hour apart, newest last
        process_company(session, acme, [nj(str(i), t, "Austin, TX", "Build pipelines in Python and SQL.")], prefs,
                        now - timedelta(hours=len(titles) - i))
    session.commit()
    monkeypatch.setattr(main, "FTS_FIRST_MAX", 0)  # every search counts as broad
    monkeypatch.setattr(main, "RECENT_SPARE", 1)
    seen = []
    listener = lambda conn, cur, stmt, params, *a: seen.append((stmt, params))  # noqa: E731

    def page(sort, limit, windows, margin=timedelta(0)):
        monkeypatch.setattr(main, "RECENT_WINDOWS", windows)
        monkeypatch.setattr(main, "RECENT_MARGIN", margin)
        main._jobs_cache.clear()
        seen.clear()
        r = c.get("/api/jobs", params={"q": "data engineer", "sort": sort, "limit": limit, "it_only": "false",
                                       "countries": "United States"}).json()
        return [j["id"] for j in r["items"]], r["total"]

    with TestClient(app) as c:
        sign_up(c)
        event.listen(db.engine, "before_cursor_execute", listener)
        try:
            for sort in ("posted", "newest"):
                full = page(sort, 2, ())
                assert page(sort, 2, (3,)) == full  # the newest 3 ids hold the page, and they are newer: window used
                assert any("jobs.id > ?" in st and "rowid > ?" in st for st, _ in seen)
                assert page(sort, 2, (3,), margin=timedelta(days=1)) == full  # not provably newer: full query
                assert page(sort, 5, (3,)) == page(sort, 5, ())  # the window can't fill the page: full query
        finally:
            event.remove(db.engine, "before_cursor_execute", listener)


def test_recent_first_answers_from_the_window_when_it_proves_the_page(session, now, monkeypatch):
    from sqlalchemy import event, select

    from app import db, main
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now - timedelta(hours=30))
    for i in range(8):
        process_company(session, acme, [nj(str(i), f"Engineer {i}")], prefs, now - timedelta(hours=8 - i))
    session.commit()
    monkeypatch.setattr(main, "RECENT_WINDOWS", (3,))
    monkeypatch.setattr(main, "RECENT_MARGIN", timedelta(0))
    monkeypatch.setattr(main, "RECENT_SPARE", 1)
    stmt = select(Job.id).where(Job.closed_at.is_(None)).order_by(Job.first_seen_at.desc(), Job.id.desc())
    full = list(session.scalars(stmt.limit(2)))
    seen = []
    listener = lambda conn, cur, st, *a: seen.append(st)  # noqa: E731
    event.listen(db.engine, "before_cursor_execute", listener)
    try:
        got = main._recent_first(session, stmt, Job.first_seen_at, 2, '"engineer"')
    finally:
        event.remove(db.engine, "before_cursor_execute", listener)
    assert got == full
    walks = [st for st in seen if "ORDER BY" in st]
    assert len(walks) == 1 and "jobs.id > ?" in walks[0]  # answered by the window; no full walk after it
    assert main._recent_first(session, stmt, Job.first_seen_at, 4, '"engineer"') == list(session.scalars(stmt.limit(4)))


def test_recent_first_counts_a_window_through_the_id_index(session, now, monkeypatch):
    """A windowed count reads ix_jobs_id_feed, where "id > lo" is a range (For you's count 0.87 -> 0.19 s)."""
    from sqlalchemy import event, func, select

    from app import db, main
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now - timedelta(hours=30))
    for i in range(8):
        process_company(session, acme, [nj(str(i), f"Engineer {i}")], prefs, now - timedelta(hours=8 - i))
    session.commit()
    monkeypatch.setattr(main, "RECENT_WINDOWS", (5,))
    monkeypatch.setattr(main, "RECENT_SPARE", 1)
    monkeypatch.setattr(main, "COUNT_CAP", 2)
    stmt = select(Job.id).where(Job.title.like("Engineer%"))  # each poll closes the last job: count them all
    seen = []
    listener = lambda conn, cur, st, *a: seen.append(st)  # noqa: E731
    event.listen(db.engine, "before_cursor_execute", listener)
    try:
        n = main._recent_first(session, stmt, None, None, '"engineer"')
    finally:
        event.remove(db.engine, "before_cursor_execute", listener)
    assert n == 3
    counts = [st for st in seen if "count(" in st and "jobs.id > ?" in st]
    assert counts and all("ix_jobs_id_feed" in st for st in counts)
    assert session.scalar(select(func.count()).select_from(stmt.subquery())) == 8


def test_recent_first_skips_a_window_without_enough_matches(session, now, monkeypatch):
    """A window whose raw full-text matches can't fill the page (RECENT_SPARE times what's needed) isn't tried."""
    from sqlalchemy import event, select

    from app import db, main
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now - timedelta(hours=30))
    for i in range(5):  # under RECENT_SPARE x 2 = 6 matches in all
        process_company(session, acme, [nj(str(i), f"Engineer {i}")], prefs, now - timedelta(hours=8 - i))
    session.commit()
    monkeypatch.setattr(main, "RECENT_WINDOWS", (3,))
    stmt = select(Job.id).where(Job.closed_at.is_(None)).order_by(Job.first_seen_at.desc(), Job.id.desc())
    seen = []
    listener = lambda conn, cur, st, *a: seen.append(st)  # noqa: E731
    event.listen(db.engine, "before_cursor_execute", listener)
    try:
        got = main._recent_first(session, stmt, Job.first_seen_at, 2, '"engineer"')  # needs 6 raw matches, there are 5
    finally:
        event.remove(db.engine, "before_cursor_execute", listener)
    assert got == list(session.scalars(stmt.limit(2)))
    assert not any("jobs.id > ?" in st for st in seen)


def test_location_counts_are_read_from_the_file_the_background_count_saves(tmp_path, monkeypatch):
    """On the server the place count runs in its own process (counting in the API froze the site 4-6 s,
    2026-12-25) and the API only reads the file it saves, when that file is newer than its snapshot."""
    from app import main, place_counts

    where = tmp_path / "place_counts.json"
    monkeypatch.setattr(place_counts, "path", lambda: where)
    started = []
    monkeypatch.setattr(place_counts, "refresh_in_background", lambda: started.append(1) or True)
    main._facets.clear()
    main._facets.update(at=None, rows=[])
    place_counts.save([("United States", "TX", "Austin", 7), ("Canada", "ON", "Toronto", 2)], where)
    rows = main._place_counts()
    assert ("United States", "TX", "Austin", 7) in rows
    out = main.location_facets(country="United States")
    assert out["states"] == [{"name": "TX", "count": 7}]
    # a newer file replaces the snapshot; no count runs in the API process
    import os
    import time
    place_counts.save([("United States", "TX", "Austin", 9)], where)
    os.utime(where, (time.time() + 5, time.time() + 5))
    assert main._place_counts() == [("United States", "TX", "Austin", 9)]
    main._refresh_place_counts_if_old()
    assert started == []  # the snapshot is fresh: nothing to recount yet
    main._facets["at"] = main._facets["at"] - main.PLACE_COUNTS_EVERY - main.timedelta(minutes=1)
    main._refresh_place_counts_if_old()
    assert started == [1]
    main._facets.clear()
    main._facets.update(at=None, rows=[])


def test_role_suggestions_are_read_from_the_file_the_background_count_saves(tmp_path, monkeypatch):
    """On the server the "Your roles" counts run in their own process (app.role_suggestions, like the location
    counts) and the API reads the file it saves; a stale answer starts that process, not an API thread."""
    import json
    import os
    import time

    from app import main
    from app import role_suggestions as rs

    where = tmp_path / "role_suggestions.json"
    monkeypatch.setattr(rs, "path", lambda: where)
    started = []
    monkeypatch.setattr(rs, "refresh_in_background", lambda: started.append(1) or True)
    monkeypatch.setattr(main, "_suggestion_file_time", 0.0)
    main._suggestion_cache.clear()
    where.write_text(json.dumps({"data analyst|data engineer": [{"role": "analytics engineer", "open_jobs": 42}]}))
    out = main.role_suggestions(roles=["Data Engineer", "data analyst"], session=None)
    assert out == [{"role": "analytics engineer", "open_jobs": 42}]
    assert started == []
    # old counts: answered at once, recounted by the background process
    os.utime(where, (time.time() - 3600, time.time() - 3600))
    monkeypatch.setattr(main, "_suggestion_file_time", 0.0)
    main._suggestion_cache.clear()
    assert main.role_suggestions(roles=["data engineer", "data analyst"], session=None)[0]["open_jobs"] == 42
    assert started == [1]
    main._warm_suggestions()
    assert started == [1, 1]
    main._suggestion_cache.clear()
