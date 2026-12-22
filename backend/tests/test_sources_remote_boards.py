"""Himalayas and Jobicy remote-job feeds (app/sources/himalayas.py, app/sources/jobicy.py)."""
import asyncio

import httpx
import respx

from app.sources import himalayas
from app.sources.himalayas import HimalayasAdapter
from app.sources.jobicy import JobicyAdapter


def _h(slug, title, places=None, salary=(None, None)):
    return {"title": title, "guid": f"https://himalayas.app/companies/acme/jobs/{slug}",
            "applicationLink": f"https://himalayas.app/companies/acme/jobs/{slug}?utm_source=api",
            "companyName": "Acme", "description": "<p>Build services in Go and Postgres for payments.</p>",
            "locationRestrictions": places or [], "parentCategories": ["Developer"], "pubDate": "1797368255",
            "expiryDate": "1799955923", "minSalary": salary[0], "maxSalary": salary[1], "salaryPeriod": "annual",
            "currency": "USD"}


def _run(adapter, **kw):
    async def go():
        async with httpx.AsyncClient() as client:
            return await adapter.fetch(client, "", **kw)
    return asyncio.run(go())


@respx.mock
def test_himalayas_keeps_us_it_jobs_and_stops_once_caught_up(monkeypatch):
    monkeypatch.setattr(himalayas, "PAGE_DELAY", 0)
    pages = {1: [_h("backend", "Backend Engineer", ["United States", "Canada"], (150000, 190000)),
                 _h("nurse", "Registered Nurse"),
                 _h("eu", "Data Engineer", ["Germany"])],
             2: [_h("old", "Site Reliability Engineer")],
             3: [_h("older", "Platform Engineer")]}
    route = respx.get(himalayas.API).mock(side_effect=lambda req: httpx.Response(
        200, json={"jobs": pages.get(int(req.url.params["page"]), [])}))
    jobs = _run(HimalayasAdapter(), known_ids={"/companies/acme/jobs/old"})
    assert [j.title for j in jobs] == ["Backend Engineer", "Site Reliability Engineer"]
    first = jobs[0]
    assert first.company_name == "Acme" and first.remote and first.locations == ["United States"]
    assert first.url.endswith("?utm_source=api")  # the application link, unchanged
    assert (first.pay_min, first.pay_max, first.pay_period) == (150000, 190000, "year")
    assert first.posted_at.year == 2026 and first.valid_through and "Postgres" in first.description
    assert route.call_count == 2  # page 2 had nothing new
    assert himalayas.from_api({**_h("w", "Data Engineer"), "companyName": "Walmart - Internal"}).company_name == "Walmart"


@respx.mock
def test_jobicy_reads_the_us_feed_with_pay_and_its_own_links(monkeypatch):
    from app.sources import jobicy
    monkeypatch.setattr(jobicy, "PAGE_DELAY", 0)
    body = {"hasMore": False, "jobs": [
        {"id": 170301, "url": "https://jobicy.com/jobs/170301-staff-software-engineer", "jobTitle": "Staff Software Engineer",
         "companyName": "Discord", "jobIndustry": ["Software Engineering"], "jobGeo": "USA",
         "jobDescription": "<p>Work on safety systems in Python and Rust.</p>", "pubDate": "2026-12-21T10:49:57+00:00",
         "expiryDate": "2027-01-20T23:59:59+00:00", "salaryMin": 279000, "salaryMax": 341000, "salaryCurrency": "USD",
         "salaryPeriod": "yearly"},
        {"id": 2, "url": "https://jobicy.com/jobs/2-account-executive", "jobTitle": "Account Executive", "companyName": "X"}]}
    respx.get(jobicy.API).mock(return_value=httpx.Response(200, json=body))
    jobs = _run(JobicyAdapter())
    assert [j.title for j in jobs] == ["Staff Software Engineer"]
    job = jobs[0]
    assert job.url.startswith("https://jobicy.com/jobs/") and job.company_name == "Discord"
    assert job.locations == ["United States"] and job.remote and "Rust" in job.description
    assert (job.pay_min, job.pay_max, job.pay_period) == (279000, 341000, "year") and job.valid_through
