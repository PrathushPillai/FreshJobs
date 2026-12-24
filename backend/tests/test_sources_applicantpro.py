"""ApplicantPro career sites: the /jobs/ page for the domain id, one JSON list, job details for new ids
(app/sources/applicantpro.py)."""
import asyncio
import json

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources import applicantpro
from app.sources.applicantpro import ApplicantProAdapter, detect, site_name

PAGE = ('<script>mountingData.courierCurrentRouteData = {"domain_id":"12963","career_site_name":"Systems & Solutions"};'
        '</script><div>{ componentData: { organizationId : 6338, domainId : 12963, getParams : {} }}</div>')
LIST = {"success": True, "message": "", "data": {"jobCount": 2, "jobs": [
    {"id": 1912931, "title": "Solutions Engineer", "city": "Idaho Falls", "iso3": "USA", "abbreviation": "ID",
     "startDateRef": "Aug 31, 2021", "endDateRef": "May 10, 2028", "untilFilled": 1, "orgTitle": "Sales",
     "workplaceType": None, "jobLocation": "Idaho Falls, ID, USA", "payType": "Salary",
     "payTypeFrame": "per year", "minSalary": "70,000", "maxSalary": "90000",
     "jobUrl": "https://SystemsSolutions.applicantpro.com/jobs/1912931"},
    {"id": 1912932, "title": "Data Analyst", "city": "", "iso3": "USA", "startDateRef": "Dec 18, 2026",
     "endDateRef": "Jan 18, 2027", "untilFilled": 0, "workplaceType": "Fully remote", "jobLocation": "",
     "abbreviation": "UT", "jobUrl": "https://SystemsSolutions.applicantpro.com/jobs/1912932"},
    {"id": 3, "title": "  "},
]}}
DETAILS = {"success": True, "data": {"id": "1912931", "title": "Solutions Engineer",
           "description": "<p>Work with <strong>customers</strong> on network solutions.</p>",
           "benefits": "Health and 401k.", "startDateRef": "31-Aug-2021"}}


def _mock():
    applicantpro._domain_ids.clear()
    applicantpro._PACE.seconds = 0
    respx.get("https://systemssolutions.applicantpro.com/jobs/").mock(return_value=httpx.Response(200, text=PAGE))
    route = respx.get("https://systemssolutions.applicantpro.com/core/jobs/12963").mock(
        return_value=httpx.Response(200, json=LIST))
    respx.get("https://systemssolutions.applicantpro.com/core/jobs/12963/1912931/job-details").mock(
        return_value=httpx.Response(200, json=DETAILS))
    respx.get("https://systemssolutions.applicantpro.com/core/jobs/12963/1912932/job-details").mock(
        return_value=httpx.Response(404))
    return route


def _fetch(**kwargs):
    async def run():
        async with httpx.AsyncClient() as client:
            return await ApplicantProAdapter().fetch(client, "SystemsSolutions", **kwargs)
    return asyncio.run(run())


@respx.mock
def test_applicantpro_reads_the_list_and_new_jobs_details():
    route = _mock()
    jobs = _fetch(first_scan=True)
    assert [j.external_id for j in jobs] == ["1912931", "1912932"]
    first, second = jobs
    assert first.locations == ["Idaho Falls, ID, United States"] and not first.remote
    assert "customers" in first.description and "Benefits: Health" in first.description
    assert first.posted_at.year == 2021 and first.pay_period == "year"
    assert first.valid_through is None and first.pay_min == 70000 and first.pay_max == 90000
    assert second.remote and second.locations == ["UT, United States"] and second.description == ""
    assert second.valid_through.year == 2027 and second.valid_through.hour == 12 and second.posted_at.month == 12
    assert json.loads(route.calls[0].request.url.params["getParams"])["isInternal"] == 0


@respx.mock
def test_applicantpro_known_jobs_read_no_page():
    _mock()
    jobs = _fetch(known_ids={"1912931", "1912932"})
    assert len(jobs) == 2 and all(j.description == "" for j in jobs)
    assert not any("job-details" in str(c.request.url) for c in respx.calls)


def test_applicantpro_sites_are_detected():
    assert detect("https://SystemsSolutions.applicantpro.com/jobs/1912931") == "systemssolutions"
    assert detect_board("https://corus.applicantpro.com/jobs/") == ("applicantpro", "corus")
    assert detect("https://www.applicantpro.com/pricing") is None
    assert detect("https://LearnBaker.isolvedhire.com/jobs/123") == "learnbaker.isolvedhire.com"
    assert detect_board("https://learnbaker.isolvedhire.com/jobs/") == ("applicantpro", "learnbaker.isolvedhire.com")
    from app.sources.applicantpro import host
    assert host("corus") == "corus.applicantpro.com" and host("learnbaker.isolvedhire.com") == "learnbaker.isolvedhire.com"
    assert detect("https://example.com/careers") is None
    assert site_name(PAGE) == "Systems & Solutions"
