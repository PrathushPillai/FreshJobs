"""Kenexa BrassRing Talent Gateway sites: 50 jobs with descriptions per search request (app/sources/brassring.py)."""
import asyncio
import html
import json

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources import brassring
from app.sources.brassring import BrassRingAdapter, detect, job_from, site_name

SLUG = "sjobs.brassring.com|26336|5014"
HOME = "https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=26336&siteid=5014"
FIRST = "https://sjobs.brassring.com/TgNewUI/Search/Ajax/MatchedJobs"
MORE = "https://sjobs.brassring.com/TgNewUI/Search/Ajax/ProcessSortAndShowMoreJobs"


def _home(total):
    settings = {"TotalCount": total, "KeywordCustomSolrFields": "JobTitle", "LocationCustomSolrFields": "",
                "JobFieldsToDisplay": {"Position1": "formtext27", "JobTitle": "jobtitle",
                                       "Position3": ["autoreq", "formtext21"], "Summary": "jobdescription"},
                "TalentSuiteClientName": "Walgreens"}
    return ('<input name="__RequestVerificationToken" type="hidden" value="tok123" />'
            '<input id="CookieValue" type="hidden" value="^sess" />'
            f'<input id="searchResults" type="hidden" value="{html.escape(json.dumps(settings))}" />')


def _job(rid, title, place="108 WILMOT ROAD,DEERFIELD,IL 60015", day="22-Dec-2026"):
    fields = {"reqid": rid, "jobtitle": title, "lastupdated": day, "formtext27": "Walgreens",
              "formtext21": place, "jobdescription": "<p>Build <b>data pipelines</b> in Python and SQL.</p>"}
    return {"Questions": [{"QuestionName": k, "Value": v} for k, v in fields.items()],
            "Link": f"https://sjobs.brassring.com/TGnewUI/Search/home/HomeWithPreLoad?partnerid=26336&siteid=5014"
                    f"&PageType=JobDetails&jobid={rid}"}


def _page(jobs, total):
    return {"Jobs": {"Job": jobs}, "JobsCount": total}


def _run(**kw):
    async def go():
        async with httpx.AsyncClient() as client:
            return await BrassRingAdapter().fetch(client, SLUG, **kw)
    return asyncio.run(go())


def _reset(monkeypatch):
    monkeypatch.setattr(brassring, "_seen", {})
    monkeypatch.setattr(brassring, "_capped", set())
    monkeypatch.setattr(brassring._PACE, "seconds", 0)


def test_brassring_detects_a_site_from_its_links():
    url = ("https://sjobs.brassring.com/TGnewUI/Search/home/HomeWithPreLoad?partnerid=26336&amp;siteid=5014"
           "&PageType=JobDetails&jobid=1855141")
    assert detect(url) == SLUG
    assert detect_board(url.replace("&amp;", "&")) == ("brassring", SLUG)
    assert detect("https://krb-sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25678&siteid=5275") == \
        "krb-sjobs.brassring.com|25678|5275"
    assert detect("https://example.com/careers") is None
    assert site_name(_home(3)) == "Walgreens"
    blank = _home(3).replace('Walgreens', '')
    assert site_name("<title>Search Jobs at | GardaWorld</title>" + blank) == "GardaWorld"


def test_a_jobs_place_comes_from_a_field_with_a_comma_not_the_clients_name():
    job = job_from(_job("1", "Data Engineer"), ["formtext27", "formtext21"])
    assert job.locations == ["DEERFIELD, IL 60015"]  # the street address dropped, "Walgreens" not a city
    assert "data pipelines" in job.description
    assert job.posted_at.date().isoformat() == "2026-12-22"


@respx.mock
def test_brassring_reads_every_page_keeps_it_titles_and_counts_a_whole_read_complete(monkeypatch):
    _reset(monkeypatch)
    respx.get(HOME).respond(200, text=_home(3))
    first = respx.post(FIRST).respond(200, json=_page([_job("1", "Data Engineer"), _job("2", "Shift Lead")], 3))
    more = respx.post(MORE).respond(200, json=_page([_job("3", "Software Developer")], 3))
    monkeypatch.setattr(brassring, "PAGE_SIZE", 2)
    jobs = _run(full=True)
    assert sorted(j.external_id for j in jobs) == ["1", "3"]  # the store job is left out
    assert first.calls[0].request.headers["RFT"] == "tok123"
    assert json.loads(more.calls[0].request.content)["pageNumber"] == 2
    assert BrassRingAdapter().last_fetch_complete(SLUG)


@respx.mock
def test_a_partial_scan_stops_at_a_page_with_nothing_new_and_closes_nothing(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(brassring, "PAGE_SIZE", 1)
    respx.get(HOME).respond(200, text=_home(3))
    respx.post(FIRST).respond(200, json=_page([_job("1", "Data Engineer")], 3))
    more = respx.post(MORE).mock(side_effect=[
        httpx.Response(200, json=_page([_job("2", "QA Engineer")], 3)),
        httpx.Response(200, json=_page([_job("3", "Data Analyst")], 3)),
    ])
    assert len(_run(full=True)) == 3
    assert BrassRingAdapter().last_fetch_complete(SLUG)
    respx.post(FIRST).respond(200, json=_page([_job("4", "Cloud Engineer")], 4))
    more.side_effect = [httpx.Response(200, json=_page([_job("1", "Data Engineer")], 4))]
    jobs = _run(full=False)
    assert [j.external_id for j in jobs] == ["4", "1"]
    assert not BrassRingAdapter().last_fetch_complete(SLUG)


@respx.mock
def test_a_scan_cut_short_is_incomplete(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(brassring, "PAGE_SIZE", 1)
    respx.get(HOME).respond(200, text=_home(3))
    respx.post(FIRST).respond(200, json=_page([_job("1", "Data Engineer")], 3))
    respx.post(MORE).respond(500, text="error")
    assert [j.external_id for j in _run(full=True)] == ["1"]
    assert not BrassRingAdapter().last_fetch_complete(SLUG)


@respx.mock
def test_a_page_without_the_search_settings_is_not_a_board(monkeypatch):
    _reset(monkeypatch)
    respx.get(HOME).respond(200, text="<html>maintenance</html>")
    try:
        _run(full=True)
    except ValueError as e:
        assert "not a BrassRing" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_a_clients_own_title_description_and_place_fields_are_used():
    raw = {"Questions": [{"QuestionName": k, "Value": v} for k, v in {
        "reqid": "9", "jobtitle": "Mgr, Support Services", "formtext4": "Partner Support Services Specialist",
        "formtext5": "<p>Help partners with Deltek software every day.</p>", "formtext1": "US (Remote) "}.items()],
        "Link": "https://sjobs.brassring.com/x"}
    layout = brassring._layout({"JobFieldsToDisplay": {"JobTitle": "formtext4", "Summary": "formtext5",
                                                       "Position3": ["formtext1", "autoreq"]},
                                "LocationCustomSolrFields": "Location,FORMTEXT1"})
    job = job_from(raw, layout)
    assert job.title == "Partner Support Services Specialist"
    assert "Deltek software" in job.description
    assert job.locations == ["US (Remote)"] and job.remote
    # a state field and a city field: the city first
    raw2 = {"Questions": [{"QuestionName": k, "Value": v} for k, v in {
        "reqid": "10", "jobtitle": "Technician III", "formtext8": "Database Administrator",
        "formtext4": "California ", "formtext5": "Poway "}.items()]}
    layout2 = brassring._layout({"JobFieldsToDisplay": {"JobTitle": "formtext8"},
                                 "LocationCustomSolrFields": "FORMTEXT4,FORMTEXT5"})
    assert job_from(raw2, layout2).locations == ["Poway, California"]


@respx.mock
def test_a_job_with_no_place_on_a_us_site_is_in_the_united_states(monkeypatch):
    _reset(monkeypatch)
    home = _home(1).replace(html.escape('"TalentSuiteClientName"'),
                            html.escape('"ClientSettings": {"DefCountryId": "223"}, "TalentSuiteClientName"'))
    respx.get(HOME).respond(200, text=home)
    respx.post(FIRST).respond(200, json=_page([_job("1", "Data Engineer", place="")], 1))
    jobs = _run(full=True)
    assert jobs[0].locations == ["United States"]
