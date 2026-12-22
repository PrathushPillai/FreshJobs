"""respx-mocked tests for the Radancy (TalentBrew) and Avature career-site adapters.

Fixtures are trimmed copies of real pages captured live in Nov 2026 (careers.arm.com,
careers.moodys.com/en, koch.avature.net/careers, bloomberg.avature.net/careers, synopsys.avature.net/careers).
The adapters are instantiated directly, so these tests don't depend on their registration in ADAPTERS.
"""

import json
from datetime import datetime, timezone

import httpx
import pytest
import respx

from app.sources import avature, http_util, radancy
from app.sources.avature import AvatureAdapter
from app.sources.radancy import RadancyAdapter


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    clock = [1_000_000.0]  # the Spacer's clock moves with each skipped sleep, so it never spins
    monkeypatch.setattr(http_util, "_now", lambda: clock[0])

    async def _tick(seconds, _inner=instant):
        clock[0] += max(seconds, 0)
        await _inner(seconds)

    monkeypatch.setattr(http_util.asyncio, "sleep", _tick)


# --- Radancy ------------------------------------------------------------------------------------

ARM = "https://careers.arm.com"


def _url(loc: str, lastmod: str = "2026-11-09T13:54:37.0366706Z") -> str:
    return f"<url><loc>{loc}</loc><lastmod>{lastmod}</lastmod><changefreq>weekly</changefreq></url>"


ARM_SITEMAP = (
    '﻿<?xml version="1.0" encoding="utf-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    + _url(ARM)
    + _url(f"{ARM}/category/software-engineering-jobs/33099/8081696/1")
    + _url(f"{ARM}/location/united-states-jobs/33099/6252001/2")
    + _url(f"{ARM}/location/united-kingdom-jobs/33099/2635167/2")
    + _url(f"{ARM}/location/austin-texas-united-states-jobs/33099/6252001-4736286-4671654/4")
    + _url(f"{ARM}/location/cambridge-cambridgeshire-united-kingdom-jobs/33099/2635167-6269131-2653940/4")
    + _url(f"{ARM}/location/bengaluru-karnataka-india-jobs/33099/1269750-1267701-1277333/4")
    + _url(f"{ARM}/employment/austin-hardware-engineering-jobs/33099/8081664/6252001-4736286-4737316-4671654/4")
    + _url(f"{ARM}/job/austin/principal-technical-program-manager/33099/102874076256")
    + _url(f"{ARM}/job/austin/staff-cpu-verification-engineer/33099/102860632272")
    + _url(f"{ARM}/job/cambridge/graduate-quality-analytics-and-automation-engineer/33099/103071142448")
    + _url(f"{ARM}/job/bengaluru/principal-software-engineer/33099/103069216016")
    + _url(f"{ARM}/job/remote/field-applications-engineer/33099/103000000001")
    + "</urlset>"
)

ARM_POSTING = {
    "@context": "http://schema.org", "@type": "JobPosting",
    "datePosted": "2026-11-04",
    "description": "<p>Arm is looking for an experienced Technical Program Manager&nbsp;to lead projects.</p>"
                   "<p>We are unable to sponsor visas for this role.</p>",
    "title": "Principal Technical Program Manager",
    "url": f"{ARM}/job/austin/principal-technical-program-manager/33099/102874076256",
    "hiringOrganization": {"@type": "Organization", "name": "ARM"},
    "jobLocation": [{"@type": "Place", "address": {
        "@type": "PostalAddress", "addressLocality": "Austin", "addressRegion": "Texas",
        "addressCountry": "United States", "streetAddress": "5707 Southwest Pkwy", "postalCode": ""}}],
}


def _radancy_page(posting: dict | None, h1: str = "") -> str:
    ld = f'<script type="application/ld+json">{json.dumps(posting)}</script>' if posting else ""
    return (f'<html><head><link href="https://tbcdn.talentbrew.com/company/33099/css/site.css" rel="stylesheet">{ld}'
            f'</head><body data-company-site-id="60641"><h1>{h1}</h1></body></html>')


@pytest.mark.asyncio
@respx.mock
async def test_radancy_lists_us_jobs_from_the_sitemap_and_reads_new_ones():
    respx.get(f"{ARM}/sitemap.xml").mock(return_value=httpx.Response(200, text=ARM_SITEMAP))
    new = respx.get(f"{ARM}/job/austin/principal-technical-program-manager/33099/102874076256").mock(
        return_value=httpx.Response(200, text=_radancy_page(ARM_POSTING)))
    known = respx.get(f"{ARM}/job/austin/staff-cpu-verification-engineer/33099/102860632272")
    uk = respx.get(url__regex=r".*/job/(cambridge|bengaluru)/.*")
    remote = respx.get(f"{ARM}/job/remote/field-applications-engineer/33099/103000000001").mock(
        return_value=httpx.Response(200, text=_radancy_page(None, "Field Applications Engineer")))

    async with httpx.AsyncClient() as client:
        jobs = await RadancyAdapter().fetch(client, "careers.arm.com", known_ids={"102860632272"})

    by_id = {j.external_id: j for j in jobs}
    # Cambridge (UK) and Bengaluru match only non-US places, so they're skipped without a request.
    assert set(by_id) == {"102874076256", "102860632272", "103000000001"}
    assert new.called and remote.called and not known.called and not uk.called

    tpm = by_id["102874076256"]
    assert tpm.title == "Principal Technical Program Manager"
    assert tpm.locations == ["Austin, Texas, United States"]
    assert tpm.posted_at == datetime(2026, 11, 4, tzinfo=timezone.utc)
    assert "unable to sponsor" in tpm.description and "<p>" not in tpm.description
    assert tpm.url.endswith("/33099/102874076256") and tpm.company_name == ""

    known_job = by_id["102860632272"]
    assert known_job.title == "Staff Cpu Verification Engineer" and known_job.locations == ["Austin, Texas, United States"]
    # No JSON-LD: the page's <h1> gives the title, and the city slug says remote.
    assert by_id["103000000001"].title == "Field Applications Engineer" and by_id["103000000001"].remote


@pytest.mark.asyncio
@respx.mock
async def test_radancy_language_prefix_and_failed_details():
    base = "https://careers.moodys.com/en"
    sitemap = ('<?xml version="1.0" encoding="utf-8"?><urlset>'
               + _url(f"{base}/location/new-york-new-york-united-states-jobs/49841/6252001-5128638-5128581/4")
               + _url(f"{base}/job/new-york/sr-modeling-services-analyst/49841/102858762192")
               + _url(f"{base}/job/new-york/vp-credit-ratings/49841/100341497648") + "</urlset>")
    respx.get(f"{base}/sitemap.xml").mock(return_value=httpx.Response(200, text=sitemap))
    respx.get(f"{base}/job/new-york/sr-modeling-services-analyst/49841/102858762192").mock(
        return_value=httpx.Response(200, text=_radancy_page({**ARM_POSTING, "title": "Sr Modeling Services Analyst"})))
    respx.get(f"{base}/job/new-york/vp-credit-ratings/49841/100341497648").mock(return_value=httpx.Response(500))

    async with httpx.AsyncClient() as client:
        jobs = await RadancyAdapter().fetch(client, "careers.moodys.com/en")
    # The failed page is left out (still new next poll), not saved half-read.
    assert [j.title for j in jobs] == ["Sr Modeling Services Analyst"]


@pytest.mark.asyncio
@respx.mock
async def test_radancy_error_page_is_a_failed_fetch_not_an_empty_board():
    respx.get(f"{ARM}/sitemap.xml").mock(return_value=httpx.Response(200, text="<html>Access denied</html>"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError):
            await RadancyAdapter().fetch(client, "careers.arm.com")


def test_radancy_country_from_place_slugs():
    _jobs, places = radancy.parse_sitemap(ARM_SITEMAP)
    assert radancy.maybe_us("austin", places)
    assert not radancy.maybe_us("cambridge", places) and not radancy.maybe_us("bengaluru", places)
    assert radancy.maybe_us("springdale", places)  # no listed place: kept, its page decides
    assert not radancy.maybe_us("united-kingdom", places) and radancy.maybe_us("united-states", places)


def test_radancy_detect_and_page_marker():
    assert radancy.detect(f"{ARM}/job/austin/x/33099/102874076256") == "careers.arm.com"
    assert radancy.detect("https://careers.moodys.com/en/search-jobs") == "careers.moodys.com/en"
    assert radancy.detect("https://jobs.spectrum.com/search-jobs/results?ActiveFacetID=0") == "jobs.spectrum.com"
    assert radancy.detect("https://jobs.spectrum.com/") is None
    assert radancy.detect("https://boards.greenhouse.io/acme/jobs/1") is None
    page = _radancy_page(None)
    assert radancy.PAGE_MARKER.search(page) and not radancy.PAGE_MARKER.search("<html>Workday</html>")
    assert radancy.slug_from_page("https://careers.moodys.com/en", page) == "careers.moodys.com/en"
    assert radancy.slug_from_page("https://jobs.spectrum.com/", page) == "jobs.spectrum.com"
    assert radancy.slug_from_page("https://jobs.spectrum.com/", "<html></html>") is None


# --- Avature ------------------------------------------------------------------------------------

KOCH = "https://koch.avature.net"

KOCH_INDEX = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    f"<sitemap><loc>{KOCH}/es_ES/careers/sitemap.xml</loc></sitemap>"
    f"<sitemap><loc>{KOCH}/en_US/careers/sitemap.xml</loc></sitemap>"
    f"<sitemap><loc>{KOCH}/de_DE/careers/sitemap.xml</loc></sitemap>\n</sitemapindex>"
)


def _aurl(loc: str, lastmod: str) -> str:
    return (f'<url><loc>{loc}</loc><lastmod>{lastmod}</lastmod>'
            f'<xhtml:link rel="alternate" href="{loc}" hreflang="x-default"/></url>')


KOCH_SITEMAP = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
    'xmlns:xhtml="http://www.w3.org/1999/xhtml">\n'
    + _aurl(f"{KOCH}/en_US/careers/AgentCreate", "2026-08-22")
    + _aurl(f"{KOCH}/en_US/careers/JobDetail", "2026-08-22")
    + _aurl(f"{KOCH}/en_US/careers/JobDetail/United-States-Sr-Director-Technology-Development/178597", "2026-10-30")
    + _aurl(f"{KOCH}/en_US/careers/JobDetail/Edmonton-Alberta-Canada-Tower-Mechanic-Level-II/154020", "2024-03-18")
    + "\n</urlset>"
)


def _field(label: str | None, value_html: str) -> str:
    lab = f'<div class="article__content__view__field__label">\n {label} </div>' if label else ""
    return (f'<div class="article__content__view__field m--b--m">{lab}'
            f'<div class="article__content__view__field__value">{value_html}</div></div>')


LONG = "Your Job. The Director, Technology Development will evaluate the Datacenter/AI rack market. " * 3

KOCH_JOB = (
    '<html><head><title>Director, Technology Development - United States - 178597 - Koch</title>'
    '<meta property="og:title" content="Director, Technology Development" />'
    '<link href="/portal/4/favicon.ico" rel="shortcut icon"></head><body>'
    '<div class="article__content__view">'
    + _field("Location(s)", "Austin, Texas | Fremont, California")
    + _field("Eligible for remote", "Yes")
    + _field("Company", "Molex")
    + _field("Job Number", "178597 <a>Apply now</a>")
    + _field(None, f"<p>{LONG}</p><p>Molex will not sponsor visas for this role.</p>")
    + "</div></body></html>"
)


@pytest.mark.asyncio
@respx.mock
async def test_avature_reads_the_english_sitemap_and_new_job_pages():
    respx.get(f"{KOCH}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=KOCH_INDEX))
    en = respx.get(f"{KOCH}/en_US/careers/sitemap.xml").mock(return_value=httpx.Response(200, text=KOCH_SITEMAP))
    other = respx.get(url__regex=r".*/(es_ES|de_DE)/careers/sitemap.xml")
    page = respx.get(f"{KOCH}/en_US/careers/JobDetail/United-States-Sr-Director-Technology-Development/178597").mock(
        return_value=httpx.Response(200, text=KOCH_JOB))
    known = respx.get(f"{KOCH}/en_US/careers/JobDetail/Edmonton-Alberta-Canada-Tower-Mechanic-Level-II/154020")

    async with httpx.AsyncClient() as client:
        jobs = await AvatureAdapter().fetch(client, "koch.avature.net/careers", known_ids={"154020"})

    assert en.called and not other.called and page.called and not known.called
    by_id = {j.external_id: j for j in jobs}
    assert set(by_id) == {"178597", "154020"}

    job = by_id["178597"]
    assert job.title == "Director, Technology Development"
    assert job.locations == ["Austin, Texas", "Fremont, California"] and job.remote
    assert job.company_name == "Molex"
    assert "Datacenter/AI rack market" in job.description and "not sponsor visas" in job.description
    assert "Apply now" not in job.description
    assert job.posted_at == datetime(2026, 10, 30, tzinfo=timezone.utc)  # no date field: the sitemap's lastmod
    assert job.url == f"{KOCH}/en_US/careers/JobDetail/United-States-Sr-Director-Technology-Development/178597"

    assert by_id["154020"].title == "Edmonton Alberta Canada Tower Mechanic Level II"


SYNOPSYS_JOB = (
    '<html><head><meta property="og:title" content="Analog Design, Principal Engineer - 14929" /></head><body>'
    + _field("Job Title", "Application Engineer-Staff Engineer-14929")
    + _field("Job ID", "14929")
    + _field("Country", "United States")
    + _field("City", "Austin")
    + _field("Date Posted", "27-Jan-2026")
    + _field("Remote Eligible", "No")
    + _field("Job Description and Requirements", f"<p>We Are: {LONG}</p>")
    + _field(None, "Short note")
    + "</body></html>"
)

BLOOMBERG_JOB = (
    '<html><head><meta property="og:title" content="2027 - Analytics &amp;amp; Sales - New York" /></head><body>'
    + _field(None, "2027 - Analytics &amp; Sales - New York")
    + _field("Location", "New York")
    + _field("Business Area", "Sales")
    + _field(None, f"<p>{LONG}</p>")
    + "</body></html>"
)


def test_avature_job_page_variants():
    syn = avature.parse_job_page(SYNOPSYS_JOB, "14929")
    assert syn["title"] == "Application Engineer-Staff Engineer"
    assert syn["locations"] == ["Austin, United States"] and not syn["remote"]
    assert syn["posted_at"] == datetime(2026, 1, 27, tzinfo=timezone.utc)
    assert syn["description"].startswith("We Are:") and "Short note" not in syn["description"]
    assert syn["company"] == ""

    bb = avature.parse_job_page(BLOOMBERG_JOB, "45729")
    assert bb["title"] == "2027 - Analytics & Sales - New York"
    assert bb["locations"] == ["New York"] and bb["company"] == ""
    assert "Datacenter" in bb["description"] and bb["posted_at"] is None


@pytest.mark.asyncio
@respx.mock
async def test_avature_explicit_locale_and_single_sitemap_index():
    bb = "https://bloomberg.avature.net"
    respx.get(f"{bb}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><sitemapindex><sitemap><loc>{bb}/careers/sitemap.xml</loc></sitemap></sitemapindex>')))
    respx.get(f"{bb}/careers/sitemap.xml").mock(return_value=httpx.Response(200, text=(
        '<?xml version="1.0"?><urlset>'
        + _aurl(f"{bb}/careers/JobDetail/2027-Analytics-Sales-New-York/45729", "2026-10-19") + "</urlset>")))
    respx.get(f"{bb}/careers/JobDetail/2027-Analytics-Sales-New-York/45729").mock(
        return_value=httpx.Response(200, text=BLOOMBERG_JOB))
    async with httpx.AsyncClient() as client:
        [job] = await AvatureAdapter().fetch(client, "bloomberg.avature.net/careers")
    assert job.title == "2027 - Analytics & Sales - New York" and job.locations == ["New York"]

    respx.get(f"{KOCH}/en_US/careers/sitemap.xml").mock(return_value=httpx.Response(200, text=KOCH_SITEMAP))
    async with httpx.AsyncClient() as client:
        jobs = await AvatureAdapter().fetch(client, "koch.avature.net/en_US/careers", known_ids={"178597", "154020"})
    assert {j.external_id for j in jobs} == {"178597", "154020"}


@pytest.mark.asyncio
@respx.mock
async def test_avature_error_page_is_a_failed_fetch():
    respx.get(f"{KOCH}/careers/sitemap_index.xml").mock(
        return_value=httpx.Response(200, text="<html>Request not processed</html>"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError):
            await AvatureAdapter().fetch(client, "koch.avature.net/careers")


DELOITTE = "https://apply.deloitte.com"


def _search_page(*ids: int) -> str:
    links = "".join(f'<a href="{DELOITTE}/en_US/careers/JobDetail/Azure-Cloud-Engineer-{i}/{i}">x</a>' for i in ids)
    return f"<html><body>{links}<a href='{DELOITTE}/en_US/careers/SearchJobs/?jobOffset=10'>next</a></body></html>"


@pytest.mark.asyncio
@respx.mock
async def test_avature_empty_sitemap_falls_back_to_search_pages(monkeypatch):
    monkeypatch.setattr(avature, "SEARCH_PAGE_DELAY", 0)
    # Deloitte's en_US sitemap has answered 200 with an empty body since 2026-11-10.
    respx.get(f"{DELOITTE}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><sitemapindex><sitemap><loc>{DELOITTE}/en_US/careers/sitemap.xml</loc></sitemap>'
        "</sitemapindex>")))
    respx.get(f"{DELOITTE}/en_US/careers/sitemap.xml").mock(return_value=httpx.Response(200, text=""))
    pages = {0: _search_page(101, 102), 10: _search_page(102, 103), 20: _search_page()}
    search = respx.get(url__startswith=f"{DELOITTE}/en_US/careers/SearchJobs/").mock(
        side_effect=lambda req: httpx.Response(200, text=pages[int(req.url.params["jobOffset"])]))
    detail = respx.get(f"{DELOITTE}/en_US/careers/JobDetail/Azure-Cloud-Engineer-103/103").mock(
        return_value=httpx.Response(200, text=KOCH_JOB))
    adapter = AvatureAdapter()
    async with httpx.AsyncClient() as client:
        jobs = await adapter.fetch(client, "apply.deloitte.com/careers", known_ids={"101", "102"})
    assert search.call_count == 4 and detail.called  # one more: checking that SearchJobs lists jobs
    assert {j.external_id for j in jobs} == {"101", "102", "103"}
    assert adapter.last_fetch_complete("apply.deloitte.com/careers")

    pages[20] = _search_page()
    pages[0] = _search_page()  # empty sitemap and no search results: a failed fetch, not "no jobs"
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError):
            await adapter.fetch(client, "apply.deloitte.com/careers")


@pytest.mark.asyncio
@respx.mock
async def test_avature_search_fallback_partial_scan_stops_at_known_jobs(monkeypatch):
    monkeypatch.setattr(avature, "SEARCH_PAGE_DELAY", 0)
    respx.get(f"{DELOITTE}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><sitemapindex><sitemap><loc>{DELOITTE}/en_US/careers/sitemap.xml</loc></sitemap>'
        "</sitemapindex>")))
    respx.get(f"{DELOITTE}/en_US/careers/sitemap.xml").mock(return_value=httpx.Response(200, text=""))
    pages = {0: _search_page(105, 104), 10: _search_page(103, 102), 20: _search_page(101), 30: _search_page()}
    search = respx.get(url__startswith=f"{DELOITTE}/en_US/careers/SearchJobs/").mock(
        side_effect=lambda req: httpx.Response(200, text=pages[int(req.url.params["jobOffset"])]))
    respx.get(url__regex=r".*/JobDetail/.*/105$").mock(return_value=httpx.Response(200, text=KOCH_JOB))
    adapter = AvatureAdapter()
    adapter._full_search_at["apply.deloitte.com/careers"] = avature.time.monotonic()  # read in full just now
    async with httpx.AsyncClient() as client:
        jobs = await adapter.fetch(client, "apply.deloitte.com/careers", known_ids={"104", "103", "102", "101"})
    assert search.call_count == 3  # the SearchJobs check, then page 2 had only known jobs
    assert {j.external_id for j in jobs} == {"105", "104", "103", "102"}
    assert not adapter.last_fetch_complete("apply.deloitte.com/careers")  # a partial list closes nothing


def test_avature_slugs_detect_and_page_marker():
    assert avature.parse_slug("koch.avature.net/careers") == ("koch.avature.net", "", "careers")
    assert avature.parse_slug("koch.avature.net/en_US/careers") == ("koch.avature.net", "en_US", "careers")
    with pytest.raises(ValueError):
        avature.parse_slug("koch.avature.net")

    assert avature.detect(f"{KOCH}/en_US/careers/JobDetail/X/178597") == "koch.avature.net/careers"
    assert avature.detect(f"{KOCH}/en_US/careers/SearchJobs/?731=6039&732=6299") == "koch.avature.net/careers"
    assert avature.detect("https://bloomberg.avature.net/careers") == "bloomberg.avature.net/careers"
    assert avature.detect("https://apply.deloittece.com/careers/SearchJobs") == "apply.deloittece.com/careers"
    assert avature.detect(f"{KOCH}/portal/4/favicon.ico") is None
    assert avature.detect("https://example.com/careers") is None

    gp = ('<a href="https://koch.avature.net/en_US/careers/SearchJobs/?731=6039&amp;732=6299">Jobs</a>'
          '<a href="https://koch.avature.net/en_US/careers/SearchJobs/?731=6040&amp;732=6299">More</a>')
    assert avature.PAGE_MARKER.search(gp)
    assert avature.slug_from_page("https://www.gp.com/careers", gp) == "koch.avature.net/careers"
    assert avature.slug_from_page("https://jobs.example.com/careers/Home", KOCH_JOB) == "jobs.example.com/careers"
    assert avature.slug_from_page("https://www.example.com/careers", "<html>Greenhouse</html>") is None


def test_avature_dates():
    assert avature.parse_date("27-Jan-2026") == datetime(2026, 1, 27, tzinfo=timezone.utc)
    assert avature.parse_date("2026-10-30") == datetime(2026, 10, 30, tzinfo=timezone.utc)
    assert avature.parse_date("January 5, 2026") == datetime(2026, 1, 5, tzinfo=timezone.utc)
    assert avature.parse_date("soon") is None and avature.parse_date("") is None


@pytest.mark.asyncio
@respx.mock
async def test_radancy_first_scan_reads_only_a_budget_of_job_pages(monkeypatch):
    """A big site's first scan reads FIRST_SCAN_DETAILS job pages; the rest are saved from the sitemap."""
    monkeypatch.setattr(radancy, "FIRST_SCAN_DETAILS", 1)
    respx.get(f"{ARM}/sitemap.xml").mock(return_value=httpx.Response(200, text=ARM_SITEMAP))
    pages = respx.get(url__regex=rf"{ARM}/job/.*").mock(return_value=httpx.Response(200, text=_radancy_page(ARM_POSTING)))
    async with httpx.AsyncClient() as client:
        jobs = await RadancyAdapter().fetch(client, "careers.arm.com", first_scan=True)
    assert pages.call_count == 1
    assert len(jobs) == 3  # Austin x2 and Remote: every US job is listed, with or without its page read
    assert sum(1 for j in jobs if j.description) == 1


@pytest.mark.asyncio
@respx.mock
async def test_radancy_robots_disallowed_site_is_not_read():
    respx.get(f"{ARM}/robots.txt").mock(return_value=httpx.Response(200, text="User-agent: *\nDisallow: /job/\n"))
    sitemap = respx.get(f"{ARM}/sitemap.xml").mock(return_value=httpx.Response(200, text=ARM_SITEMAP))
    http_util._robots.clear()
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="robots.txt"):
            await RadancyAdapter().fetch(client, "careers.arm.com")
    assert sitemap.call_count == 0


KU = "https://jobs.kansashealthsystem.com"


@pytest.mark.asyncio
@respx.mock
async def test_radancy_page_without_json_ld_and_city_only_urls():
    """KU Health System and Jabil: job URLs carry only the city, and pages have no JSON-LD (2026-11-26)."""
    sitemap = ('<?xml version="1.0" encoding="utf-8"?><urlset>'
               + _url(f"{KU}/location/kansas-united-states-jobs/38901/6252001-4273857/3")
               + _url(f"{KU}/location/olathe-kansas-united-states-jobs/38901/6252001-4273857-4276614/4")
               + _url(f"{KU}/location/kansas-city-kansas-united-states-jobs/38901/6252001-4273857-4273837/4")
               + _url(f"{KU}/location/kansas-city-missouri-united-states-jobs/38901/6252001-4398678-4393217/4")
               + _url(f"{KU}/job/olathe/rn-emergency-room/38901/1001")
               + _url(f"{KU}/job/kansas-city/patient-access-rep/38901/1002")
               + _url(f"{KU}/job/albuquerque/operations-project-manager/38901/1003") + "</urlset>")
    respx.get(f"{KU}/sitemap.xml").mock(return_value=httpx.Response(200, text=sitemap))
    page = ('<html><body data-company-site-id="1"><section class="job-description">'
            '<h1 class="module-title">RN - Emergency Room</h1><dl><dd class="job-description__desc-detail '
            'job-detail-location">Albuquerque, New Mexico, United States of America; Baja, Mexico</dd></dl>'
            '<div class="ats-description"><p><b>Summary</b><br>Cares for patients in the emergency room.</p></div>'
            '</section><footer>Share on Facebook</footer></body></html>')
    respx.get(f"{KU}/job/albuquerque/operations-project-manager/38901/1003").mock(
        return_value=httpx.Response(200, text=page))
    async with httpx.AsyncClient() as client:
        jobs = await RadancyAdapter().fetch(client, "jobs.kansashealthsystem.com", known_ids={"1001", "1002"})
    by_id = {j.external_id: j for j in jobs}
    assert by_id["1001"].locations == ["Olathe, Kansas, United States"]
    assert by_id["1002"].locations == ["Kansas City"]  # in two states: left as the city
    new = by_id["1003"]
    assert new.title == "RN - Emergency Room" and "emergency room" in new.description and "Facebook" not in new.description
    assert new.locations == ["Albuquerque, New Mexico, United States of America", "Baja, Mexico"]


@pytest.mark.asyncio
@respx.mock
async def test_avature_sitemap_without_jobs_falls_back_to_search_pages(monkeypatch):
    """By 2026-12-05 most portals' sitemaps listed only their own pages (RelatedJobs, SearchJobsData), so 32 of 46
    tracked portals were saved as "ok (0 open)"; their SearchJobs pages still list every job."""
    monkeypatch.setattr(avature, "SEARCH_PAGE_DELAY", 0)
    syn = "https://synopsys.avature.net"
    respx.get(f"{syn}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><sitemapindex><sitemap><loc>{syn}/careers/sitemap.xml</loc></sitemap></sitemapindex>')))
    respx.get(f"{syn}/careers/sitemap.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><urlset><url><loc>{syn}/careers/RelatedJobs</loc><lastmod>2026-08-13</lastmod></url>'
        f"<url><loc>{syn}/careers/SearchJobsData</loc></url></urlset>")))

    def page(*ids):
        return "".join(f'<a href="{syn}/careers/JobDetail/RD-Engineer-{i}/{i}">x</a>' for i in ids)
    pages = {0: page(201, 202), 10: page(203), 20: ""}
    respx.get(url__startswith=f"{syn}/careers/SearchJobs/").mock(
        side_effect=lambda req: httpx.Response(200, text=pages[int(req.url.params["jobOffset"])]))
    detail = respx.get(url__regex=r".*/JobDetail/.*").mock(return_value=httpx.Response(200, text=KOCH_JOB))
    monkeypatch.setattr(avature, "DETAILS_PER_FETCH", 2)
    async with httpx.AsyncClient() as client:
        jobs = await AvatureAdapter().fetch(client, "synopsys.avature.net/careers", first_scan=True)
    # three jobs listed, two job pages read (the budget); the third waits for the next poll
    assert detail.call_count == 2 and len(jobs) == 2


@pytest.mark.asyncio
@respx.mock
async def test_avature_finds_a_search_page_with_its_own_name(monkeypatch):
    """Two Sigma's portal has no SearchJobs page (404); its home links "OpenRoles", which lists jobs page by page."""
    monkeypatch.setattr(avature, "SEARCH_PAGE_DELAY", 0)
    ts = "https://careers.twosigma.com"
    respx.get(f"{ts}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><sitemapindex><sitemap><loc>{ts}/careers/sitemap.xml</loc></sitemap></sitemapindex>')))
    respx.get(f"{ts}/careers/sitemap.xml").mock(return_value=httpx.Response(
        200, text=f'<?xml version="1.0"?><urlset><url><loc>{ts}/careers/RelatedJobs</loc></url></urlset>'))
    respx.get(url__startswith=f"{ts}/careers/SearchJobs/").mock(return_value=httpx.Response(404, text="nope"))
    respx.get(f"{ts}/careers").mock(return_value=httpx.Response(200, text=(
        f'<a href="{ts}/careers/Login">l</a>' + f'<a href="{ts}/careers/OpenRoles">o</a>' * 3
        + f'<a href="{ts}/careers/ExperiencedRoles">e</a>')))

    def page(*ids):
        return "".join(f'<a href="{ts}/careers/JobDetail/Quant-{i}/{i}">x</a>' for i in ids)
    pages = {0: page(1, 2), 10: page(3), 20: ""}
    respx.get(url__startswith=f"{ts}/careers/OpenRoles/").mock(
        side_effect=lambda req: httpx.Response(200, text=pages[int(req.url.params["jobOffset"])]))
    async with httpx.AsyncClient() as client:
        jobs = await AvatureAdapter().fetch(client, "careers.twosigma.com/careers", known_ids={"1", "2", "3"})
    assert {j.external_id for j in jobs} == {"1", "2", "3"}


def test_avature_search_links_may_carry_a_query():
    html = ('<a href="https://synopsys.avature.net/careers/JobDetail/R-D-Engineer-19627/19627?businessTitle=Web+App">x</a>'
            '<a href="https://synopsys.avature.net/careers/JobDetail/19628">y</a>')
    found = avature._SEARCH_JOB.findall(html)
    assert [(u, i) for u, _, i in found] == [
        ("https://synopsys.avature.net/careers/JobDetail/R-D-Engineer-19627/19627", "19627"),
        ("https://synopsys.avature.net/careers/JobDetail/19628", "19628")]


def test_avature_job_description_links_count_as_job_links():
    html = '<a href="https://maximus.avature.net/careers/Job-Description/PIP-Nurse-UK-Sheffield-GBR-Hybrid/45386">x</a>'
    found = avature._SEARCH_JOB.findall(html)
    assert [(u, i) for u, _, i in found] == [
        ("https://maximus.avature.net/careers/Job-Description/PIP-Nurse-UK-Sheffield-GBR-Hybrid/45386", "45386")]


def test_avature_business_field_is_a_division_not_the_employer():
    """Two Sigma's pages say "Business: Investment Management" (2026-12-06): all 61 of its jobs showed that as
    the employer. Only a Company / Legal entity field names another employer (Koch's "Company: Molex")."""
    page = ('<html><head><meta property="og:title" content="Technical Program Manager" /></head><body>'
            + _field("Business", "Investment Management") + _field("Location", "New York")
            + _field(None, f"<p>{LONG}</p>") + "</body></html>")
    assert avature.parse_job_page(page, "13854")["company"] == ""
    page = page.replace(_field("Business", "Investment Management"), _field("Legal Entity", "Two Sigma Securities"))
    assert avature.parse_job_page(page, "13854")["company"] == "Two Sigma Securities"



@pytest.mark.asyncio
@respx.mock
async def test_avature_search_error_deep_in_the_list_keeps_the_pages_read(monkeypatch):
    """NVA answered 500 and Koch 406 near offset 2,000 (2026-12-13) after ~200 good pages, which failed the whole
    fetch every poll for a week. Now the pages read are kept and the scan is incomplete (it closes nothing)."""
    monkeypatch.setattr(avature, "SEARCH_PAGE_DELAY", 0)
    monkeypatch.setattr(avature, "DETAILS_PER_FETCH", 0)
    nva = "https://careers.nva.com"
    respx.get(f"{nva}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><sitemapindex><sitemap><loc>{nva}/careers/sitemap.xml</loc></sitemap></sitemapindex>')))
    respx.get(f"{nva}/careers/sitemap.xml").mock(return_value=httpx.Response(
        200, text=f'<?xml version="1.0"?><urlset><url><loc>{nva}/careers/RelatedJobs</loc></url></urlset>'))

    def page(*ids):
        return "".join(f'<a href="{nva}/careers/JobDetail/Vet-{i}/{i}">x</a>' for i in ids)
    pages = {0: page(1, 2), 10: page(3)}
    respx.get(url__startswith=f"{nva}/careers/SearchJobs/").mock(side_effect=lambda req: (
        httpx.Response(200, text=pages[int(req.url.params["jobOffset"])]) if int(req.url.params["jobOffset"]) in pages
        else httpx.Response(500, text="error")))
    adapter = AvatureAdapter()
    async with httpx.AsyncClient() as client:
        jobs = await adapter.fetch(client, "careers.nva.com/careers", known_ids={"1", "2", "3"})
    assert {j.external_id for j in jobs} == {"1", "2", "3"}
    assert not adapter.last_fetch_complete("careers.nva.com/careers")


@pytest.mark.asyncio
@respx.mock
async def test_avature_search_error_on_the_first_page_still_fails(monkeypatch):
    monkeypatch.setattr(avature, "SEARCH_PAGE_DELAY", 0)
    nva = "https://careers.nva.com"
    respx.get(f"{nva}/careers/sitemap_index.xml").mock(return_value=httpx.Response(200, text=(
        f'<?xml version="1.0"?><urlset><url><loc>{nva}/careers/RelatedJobs</loc></url></urlset>')))
    respx.get(url__startswith=f"{nva}/careers/").mock(return_value=httpx.Response(500, text="error"))
    with pytest.raises(Exception):
        async with httpx.AsyncClient() as client:
            await AvatureAdapter().fetch(client, "careers.nva.com/careers", first_scan=True)


def test_avature_dl_fields_and_item_pairs_give_place_and_description():
    """Two more Avature templates (2026-12-14): TotalEnergies' fields are <dl>/<dt>/<dd>, NVA's are data-map
    item-title/item-value spans with the description in an itemprop="description" block. Both were read as no place
    and no description, so their jobs never reached the US feed."""
    long = "Design and build data pipelines in Python and SQL for our analytics team. " * 4
    total = f"""<meta property="og:title" content="Engineering Coordinator">
    <div class="article__content__view">
      <dl class="article__content__view__field "><dt class="article__content__view__field__label">Country</dt>
        <dd class="article__content__view__field__value">United States / US</dd></dl>
      <dl class="article__content__view__field "><dt class="article__content__view__field__label">City</dt>
        <dd class="article__content__view__field__value">HOUSTON</dd></dl>
      <dl class="article__content__view__field "><dt class="article__content__view__field__label">Job Description</dt>
        <dd class="article__content__view__field__value"><p>{long}</p></dd></dl>
    </div>"""
    job = avature.parse_job_page(total, "87105")
    assert job["title"] == "Engineering Coordinator"
    assert job["locations"] == ["HOUSTON, United States / US"]
    assert long.strip()[:60] in job["description"]

    nva = f"""<meta property="og:title" content="Data Scientist">
    <article class="article article--details"><div class="article__content"><div class="fluid-cols">
      <p class="paragraph "><span data-map="item-title"><strong>City:</strong></span>
        <span data-map="item-value">Remote - USA</span></p>
      <p class="paragraph "><span data-map="item-title"><strong>Hospital Name:</strong></span>
        <span data-map="item-value">National Veterinary Associates</span></p>
    </div></div></article>
    <article class="article article--details">
      <div class="article__content article__content--rich-text" itemprop="description">
        <div><strong>Job Summary:</strong></div><div>{long}</div>
      </div>
    </article>"""
    job = avature.parse_job_page(nva, "35607")
    assert job["locations"] == ["Remote - USA"]
    assert job["remote"]
    assert job["company"] == ""  # "Hospital Name" is not the employer
    assert "Job Summary" in job["description"] and long.strip()[:60] in job["description"]


def test_avature_place_label_inside_an_unlabeled_block():
    """EA and MetLife put the "Location" label inside the field's value (2026-12-14): ~900 described jobs had no
    place and never reached the US feed."""
    ea = avature.inline_places("Locations: Los Angeles - Chatsworth, California, United States of America \n\n"
                               "Location: Vancouver - Great Northern Way\nState: British Columbia\nCountry: Canada")
    assert ea == ["Los Angeles - Chatsworth, California, United States of America",
                  "Vancouver - Great Northern Way, British Columbia, Canada"]
    assert avature.inline_places("Location\nTokyo, Japan") == ["Tokyo, Japan"]
    assert avature.inline_places("Locations are many and we are a leading company") == []
    assert avature.inline_places("About us\nLocation: Austin") == []
    page = ('<meta property="og:title" content="Senior Software Engineer">'
            '<div class="article__content__view__field "><div class="article__content__view__field__value">'
            '<div><strong>Location</strong></div><div>Austin, Texas, United States of America</div></div></div>')
    assert avature.parse_job_page(page, "1")["locations"] == ["Austin, Texas, United States of America"]


def test_avature_place_a_few_lines_into_a_block_or_from_json_ld():
    """Koch and Wilson HCG write "Location: ..." a few lines into the description; University of Phoenix,
    Frequentis and Maximus pages have no fields, only JSON-LD (2026-12-14)."""
    koch = ('<meta property="og:title" content="Engineering Manager">'
            '<div class="article__content__view__field "><div class="article__content__view__field__value">'
            '<p>MANAGER, ENGINEERING</p><p>Location : Lincoln, Nebraska</p><p>' + "Lead our team. " * 20 + '</p>'
            '</div></div>')
    assert avature.parse_job_page(koch, "1")["locations"] == ["Lincoln, Nebraska"]
    ld = ('<meta property="og:title" content="Test Engineer"><script type="application/ld+json">'
          '{"@type": "JobPosting", "title": "Test Engineer", "jobLocation": {"@type": "Place", "address": '
          '{"addressLocality": "Columbia", "addressRegion": "MD", "addressCountry": "US"}}}</script>')
    assert avature.parse_job_page(ld, "3005")["locations"] == ["Columbia, MD, US"]


def test_avature_fieldset_labels_state_first_headers_and_location_s():
    from app.sources.avature import parse_job_page

    uop = ('<h3>General Information</h3><div class="fieldSet"><p class="fieldSetLabel">Location:</p>'
           '<div class="fieldSetValue">US-AZ - Phoenix</div></div>')
    assert parse_job_page(uop, "1")["locations"] == ["US-AZ - Phoenix"]
    frequentis = ('<div class="jobInfo"><h2 class="jobName">Test Engineer</h2>'
                  '<div class=" moreDetail taUppercase"><span>Maryland, Columbia </span><span>FREQUENTIS USA</span></div></div>')
    assert parse_job_page(frequentis, "2")["locations"] == ["Columbia, Maryland"]
    bnc = '<div class="article__content__view__field"><div>Location(s): Saint-Jean-Sur-Richelieu</div></div>'
    assert parse_job_page(bnc, "3")["locations"] == ["Saint-Jean-Sur-Richelieu"]


@pytest.mark.asyncio
@respx.mock
async def test_radancy_sitemap_at_its_cap_is_incomplete_and_ages_out(monkeypatch):
    """jobs.aus.com lists exactly 10,000 jobs, a different 10,000 each read: such a scan closes nothing."""
    respx.get(f"{ARM}/sitemap.xml").mock(return_value=httpx.Response(200, text=ARM_SITEMAP))
    respx.get(url__regex=rf"{ARM}/job/.*").mock(return_value=httpx.Response(200, text=_radancy_page(ARM_POSTING)))
    adapter = RadancyAdapter()
    async with httpx.AsyncClient() as client:
        await adapter.fetch(client, "careers.arm.com")
        assert adapter.last_fetch_complete("careers.arm.com") and not adapter.ages_out("careers.arm.com")
        monkeypatch.setattr(radancy, "SITEMAP_CAP", 3)  # ARM_SITEMAP holds at least this many job pages
        await adapter.fetch(client, "careers.arm.com")
    assert not adapter.last_fetch_complete("careers.arm.com") and adapter.ages_out("careers.arm.com")


def test_avature_virtual_places_apply_now_titles_us_remote_and_ld_country():
    """MetLife: og:title "X | Apply Now", "Location: Virtual, Virtual" with the place in <title>; Jack Henry: only
    "Remote" and "remotely within the United States"; Mettler Toledo: a city alone, the country in its JSON-LD."""
    field = '<div class="article__content__view__field"><div class="article__content__view__field__label">{}</div>' \
            '<div class="article__content__view__field__value">{}</div></div>'
    body = field.format("Description", "Build things. " * 20)
    metlife = ('<html><head><title>Lead Product Owner - Virtual, United States - 19942 - MetLife</title>'
               '<meta property="og:title" content="Lead Product Owner | Apply Now"></head><body>'
               + field.format("Location", "Virtual, Virtual") + body + '</body></html>')
    r = avature.parse_job_page(metlife, "19942")
    assert r["title"] == "Lead Product Owner"
    assert r["locations"] == ["Virtual, United States"]

    jack = ('<html><head><title>Senior DevOps Engineer -  - 17591</title></head><body>'
            + field.format("Remote", "Remote")
            + field.format("Description", "This position may be worked remotely within the United States. " * 5)
            + '</body></html>')
    assert avature.parse_job_page(jack, "17591")["locations"] == ["United States (Remote)"]
    office = jack.replace("Remote</div>", "Hybrid</div>")
    assert avature.parse_job_page(office, "17591")["locations"] == []

    ld = json.dumps({"@context": "https://schema.org", "@type": "JobPosting", "title": "Field Service Technician",
                     "jobLocation": {"@type": "Place", "address": {"addressRegion": "Nottingham",
                                                                   "addressCountry": "United Kingdom"}}})
    mt = ('<html><head><title>Field Service Technician -  - 24194</title>'
          f'<script type="application/ld+json">{ld}</script></head><body>'
          + field.format("Preferred Location", "Nottingham") + body + '</body></html>')
    assert avature.parse_job_page(mt, "24194")["locations"] == ["Nottingham, United Kingdom"]
