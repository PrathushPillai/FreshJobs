import httpx
import pytest
import respx

from app.sources.jsearch import JSearchAdapter

RESPONSE = {
    "status": "OK",
    "data": [
        {
            "job_id": "abc123==",
            "employer_name": "Acme Analytics",
            "job_publisher": "LinkedIn",
            "job_title": "Data Analyst",
            "job_apply_link": "https://www.linkedin.com/jobs/view/1",
            "apply_options": [
                {"publisher": "LinkedIn", "apply_link": "https://www.linkedin.com/jobs/view/1", "is_direct": False},
                {"publisher": "Acme Careers", "apply_link": "https://careers.acme.com/1", "is_direct": True},
            ],
            "job_description": "Analyze data. 2+ years of SQL experience.",
            "job_is_remote": False,
            "job_posted_at_datetime_utc": "2026-11-03T14:00:00.000Z",
            "job_city": "Austin",
            "job_state": "TX",
            "job_country": "US",
            "job_highlights": {"Qualifications": ["Bachelor's degree"]},
        }
    ],
}


@pytest.mark.asyncio
@respx.mock
async def test_jsearch_parses_and_prefers_direct_apply(monkeypatch):
    monkeypatch.setattr("app.sources.jsearch.settings.jsearch_api_key", "k")
    route = respx.get("https://jsearch.p.rapidapi.com/search-v2").mock(return_value=httpx.Response(200, json=RESPONSE))
    async with httpx.AsyncClient() as client:
        [job] = await JSearchAdapter().fetch(client, "query=data analyst in USA&date_posted=3days")
    params = route.calls.last.request.url.params
    assert params["query"] == "data analyst in USA" and params["date_posted"] == "3days"
    assert route.calls.last.request.headers["X-RapidAPI-Key"] == "k"
    assert job.company_name == "Acme Analytics"
    assert job.url == "https://careers.acme.com/1"
    assert job.location == "Austin, TX, US"
    assert "Bachelor's degree" in job.description and job.department == "via LinkedIn"
    assert job.posted_at.isoformat() == "2026-11-03T14:00:00+00:00"


def test_jsearch_needs_key(monkeypatch):
    monkeypatch.setattr("app.sources.jsearch.settings.jsearch_api_key", "")
    assert not JSearchAdapter().is_configured()


@pytest.mark.asyncio
@respx.mock
async def test_jsearch_rejects_unexpected_shapes(monkeypatch):
    monkeypatch.setattr("app.sources.jsearch.settings.jsearch_api_key", "k")
    respx.get("https://jsearch.p.rapidapi.com/search-v2").mock(
        return_value=httpx.Response(200, json={"status": "ERROR", "data": "quota exceeded"})
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="unexpected JSearch response"):
            await JSearchAdapter().fetch(client, "query=x")


@pytest.mark.asyncio
@respx.mock
async def test_jsearch_skips_non_job_items(monkeypatch):
    monkeypatch.setattr("app.sources.jsearch.settings.jsearch_api_key", "k")
    body = {"status": "OK", "data": ["ad", RESPONSE["data"][0]]}
    respx.get("https://jsearch.p.rapidapi.com/search-v2").mock(return_value=httpx.Response(200, json=body))
    async with httpx.AsyncClient() as client:
        jobs = await JSearchAdapter().fetch(client, "query=x")
    assert [j.external_id for j in jobs] == ["abc123=="]


@pytest.mark.asyncio
@respx.mock
async def test_jsearch_search_can_set_its_own_interval(monkeypatch):
    monkeypatch.setattr("app.sources.jsearch.settings.jsearch_api_key", "k")
    monkeypatch.setattr("app.sources.jsearch.settings.jsearch_min_interval_minutes", 600)
    adapter = JSearchAdapter()
    assert adapter.interval_for("query=Tesla data jobs in USA&every=1440") == 1440
    assert adapter.interval_for("query=data analyst jobs in USA") == 600
    route = respx.get("https://jsearch.p.rapidapi.com/search-v2").mock(return_value=httpx.Response(200, json=RESPONSE))
    async with httpx.AsyncClient() as client:
        await adapter.fetch(client, "query=Tesla data jobs in USA&every=1440")
    assert "every" not in route.calls.last.request.url.params  # our own setting, never sent to the API


@pytest.mark.asyncio
@respx.mock
async def test_jsearch_keeps_only_the_named_employer_and_reads_no_results(monkeypatch):
    monkeypatch.setattr("app.sources.jsearch.settings.jsearch_api_key", "k")
    other = dict(RESPONSE["data"][0], job_id="x2", employer_name="Tesla, Inc.")
    route = respx.get("https://jsearch.p.rapidapi.com/search-v2").mock(
        return_value=httpx.Response(200, json={"status": "OK", "data": [RESPONSE["data"][0], other]}))
    async with httpx.AsyncClient() as client:
        jobs = await JSearchAdapter().fetch(client, "query=Tesla jobs in USA&employer=Tesla")
        assert [j.company_name for j in jobs] == ["Tesla, Inc."]
        assert "employer" not in route.calls.last.request.url.params
        route.mock(return_value=httpx.Response(200, json={"status": "OK", "parameters": {}}))
        assert await JSearchAdapter().fetch(client, "query=nothing") == []


def test_repost_sites_spam_hosts_and_non_employers_are_left_out():
    from app.sources.jsearch import junk
    assert junk({"employer_name": "Acme"}, "https://jooble.org/desc/123")
    assert junk({"employer_name": "Databricks"}, "https://careerember.infinityfreeapp.com/southwest")
    assert junk({"employer_name": "Remote Freelance"}, "https://acme.com/jobs/1")
    assert not junk({"employer_name": "Tesla"}, "https://www.linkedin.com/jobs/view/123")
    assert not junk({"employer_name": "Acme"}, "https://www.ziprecruiter.com/c/Acme/Job/1")
