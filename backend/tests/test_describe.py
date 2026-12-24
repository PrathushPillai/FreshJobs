import httpx
import pytest
import respx

from app.pipeline.describe import fetch_description


@pytest.mark.asyncio
@respx.mock
async def test_lever_description_comes_from_every_section():
    respx.get("https://api.lever.co/v0/postings/pigment/3401c965-2e1a-426d-8d58-9ca56c5054bf").mock(
        return_value=httpx.Response(200, json={"descriptionPlain": "", "lists": [{"text": "Your mission", "content": "<li>Build</li>"}]}))
    async with httpx.AsyncClient() as client:
        text = await fetch_description(client, "https://jobs.lever.co/pigment/3401c965-2e1a-426d-8d58-9ca56c5054bf")
    assert text == "Your mission\nBuild"


@pytest.mark.asyncio
@respx.mock
async def test_workday_greenhouse_and_json_ld():
    respx.get("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/Austin/Intern_R1").mock(
        return_value=httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "<p>Workday text</p>"}}))
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs/123").mock(
        return_value=httpx.Response(200, json={"content": "&lt;p&gt;Greenhouse text&lt;/p&gt;"}))
    page = '<script type="application/ld+json">{"@type":"JobPosting","description":"<p>From the page</p>"}</script>'
    respx.get("https://careers.example.com/jobs/9").mock(return_value=httpx.Response(200, text=page))
    respx.get("https://careers.example.com/jobs/gone").mock(return_value=httpx.Response(404))
    async with httpx.AsyncClient() as client:
        assert await fetch_description(client, "https://acme.wd5.myworkdayjobs.com/Careers/job/Austin/Intern_R1") == "Workday text"
        assert await fetch_description(client, "https://job-boards.greenhouse.io/acme/jobs/123") == "Greenhouse text"
        assert await fetch_description(client, "https://careers.example.com/jobs/9") == "From the page"
        assert await fetch_description(client, "https://careers.example.com/jobs/gone") is None
        assert await fetch_description(client, "https://www.linkedin.com/jobs/view/1") is None  # never fetched


def test_short_descriptions_count_as_missing(session, now):
    from app.models import Company
    from app.pipeline.poller import process_company
    from app.prefs import get_prefs
    from app.sources import NormalizedJob

    company = Company(name="Acme", ats="lever", slug="acme")
    session.add(company)
    session.flush()
    jobs = process_company(session, company, [
        NormalizedJob(external_id="1", title="Intern", url="u1", locations=["NY"], description="\n"),
        NormalizedJob(external_id="2", title="Intern", url="u2", locations=["NY"], description="Category: Software\nTerms: Summer 2026"),
        NormalizedJob(external_id="3", title="Software Engineering Intern", url="u3", locations=["NY"], description="A real description. " * 10),
    ], get_prefs(session), now)
    assert [j.described for j in sorted(jobs, key=lambda j: j.external_id)] == [False, False, True]


@pytest.mark.asyncio
@respx.mock
async def test_phenom_page_without_json_ld_uses_its_embedded_job():
    page = ('<html><script src="https://cdn.phenompeople.com/x.js"></script><script>phApp.ddo = '
            '{"jobDetail": {"data": {"job": {"description": "<p>Stock the sales floor.</p>"}}}}; '
            'phApp.experimentData = {};</script></html>')
    respx.get("https://jobs.tjx.com/global/en/job/R2325246").mock(return_value=httpx.Response(200, text=page))
    async with httpx.AsyncClient() as client:
        text = await fetch_description(client, "https://jobs.tjx.com/global/en/job/R2325246")
    assert text == "Stock the sales floor."


@pytest.mark.asyncio
@respx.mock
async def test_json_ld_description_escaped_twice_loses_its_tags():
    page = ('<script type="application/ld+json">{"@type":"JobPosting","description":'
            '"Marshalls&lt;div&gt;&lt;p style=\\"text-align:left\\"&gt;At TJX&lt;/p&gt;&lt;/div&gt;"}</script>')
    respx.get("https://jobs.tjx.com/global/en/job/REQ1").mock(return_value=httpx.Response(200, text=page))
    async with httpx.AsyncClient() as client:
        text = await fetch_description(client, "https://jobs.tjx.com/global/en/job/REQ1")
    assert "<" not in text and "At TJX" in text


@pytest.mark.asyncio
@respx.mock
async def test_an_on_demand_description_brings_the_postings_pay():
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs/123").mock(return_value=httpx.Response(200, json={
        "content": "&lt;p&gt;Greenhouse text&lt;/p&gt;",
        "pay_input_ranges": [{"min_cents": 15000000, "max_cents": 18000000, "currency_type": "USD", "title": "US Salary"}]}))
    page = ('<script type="application/ld+json">{"@type":"JobPosting","description":"<p>From the page</p>",'
            '"baseSalary":{"currency":"USD","value":{"minValue":30,"maxValue":40,"unitText":"HOUR"}}}</script>')
    respx.get("https://careers.example.com/jobs/9").mock(return_value=httpx.Response(200, text=page))
    async with httpx.AsyncClient() as client:
        gh, ld = {}, {}
        await fetch_description(client, "https://job-boards.greenhouse.io/acme/jobs/123", gh)
        await fetch_description(client, "https://careers.example.com/jobs/9", ld)
    assert (gh["pay_min"], gh["pay_max"], gh["pay_period"]) == (150000, 180000, "year")
    assert (ld["pay_min"], ld["pay_max"], ld["pay_period"]) == (30, 40, "hour")


JAZZ_PAGE_NO_LD = """<div class='job-header'><div class='container'><h2>Data Center Technician</h2>
<div class="job-attributes-container"><div title="Location">
<i class='fa fa-map-marker'></i>Tacoma, WA                    </div></div></div></div>
<div class='col col-xs-7 description' id="job-description"><h3>Job Description: Data Center Technician</h3>
<p><strong>Overview:</strong> The Archetype Strategy is seeking a detail-oriented Data Center Technician to install data
cabinets and racks, run pre-connectorized fiber and keep our data centers reliable and secure.</p>
<a class="share" id="resumator-mobile-share-button">Share</a>
<button type="button" id="resumator-mobile-apply-button" class='btn'>Apply</button></div>
<div id="job-application-form-container">Name Email Phone Resume</div>"""


@pytest.mark.asyncio
@respx.mock
async def test_jazzhr_page_without_json_ld_gives_its_description_and_place():
    # 2026-12-15: 5,915 open IT JazzHR jobs had no description: their pages carry no JobPosting JSON-LD.
    from app.sources.jazzhr import _from_url, _with_details
    job = _with_details(_from_url("archetypestrategy", "WhZ9e3FE1U", "Data-Center-Technician"), JAZZ_PAGE_NO_LD)
    assert job.locations == ["Tacoma, WA"]
    assert job.description.startswith("Job Description: Data Center Technician")
    assert "pre-connectorized fiber" in job.description
    assert "Resume" not in job.description and not job.description.endswith(("Share", "Apply"))
    url = "https://archetypestrategy.applytojob.com/apply/WhZ9e3FE1U/Data-Center-Technician"
    respx.get(url).mock(return_value=httpx.Response(200, text=JAZZ_PAGE_NO_LD))
    async with httpx.AsyncClient() as client:
        text = await fetch_description(client, url)
    assert text and "pre-connectorized fiber" in text


def test_jazzhr_old_resumator_layout_gives_its_description_and_place():
    """9 in 10 open IT JazzHR jobs left without a description (2026-12-23) used the older "resumator" page layout."""
    from app.sources import NormalizedJob
    from app.sources.jazzhr import page_details

    body = "We test web and mobile apps with Selenium and Python, write test plans and track defects in Jira. " * 3
    page = ('<h2 id="resumator-job-location" class="resumator-jobs-text">\n\t<strong>Location:</strong> Austin, TX\t</h2>'
            f'<div id="resumator-job-description" class="resumator-jobs-text clrfix"><p>{body}</p></div>'
            '<div id="resumator-job-button-email">Email</div><div id="resumator-content-right-wrapper">Apply form</div>')
    job = page_details(NormalizedJob(external_id="1", title="QA Tester", url="u", locations=[], description=""), page)
    assert job.locations == ["Austin, TX"]
    assert job.description.startswith("We test web") and "Apply form" not in job.description and "Email" not in job.description
