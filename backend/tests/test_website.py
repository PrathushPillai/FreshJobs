"""Tests for reading jobs straight off a company's own careers page (sources/website.py)."""

import json

import httpx
import pytest
import respx

from app.sources import ADAPTERS
from app.sources.website import inline_jobs, job_links

DESCRIPTION = """<p>Location: Boston, MA (Hybrid)</p><p>Experience Level: 0-1 Years</p>
<h3>What you'll do</h3><p>Be a go-to person for customers over email, chat and calls, helping admins get unstuck.</p>
<h3>Who you are</h3><p>You love helping people and explaining things clearly. Requirements: excellent English.</p>
<p>Salary: $50,000-$75,000. To apply, email jobs@example.com with your resume.</p>"""

# The shape of wizer-training.com/careers: an accordion of jobs, each a heading plus its description.
INLINE_PAGE = f"""<html><h1>Wizer Careers</h1><p>We're a small team making a real difference.</p>
<h2><span>Support Specialist (Hybrid)</span>   <span>Boston, MA</span></h2><div>{DESCRIPTION}</div>
<h2>MDF Program Application</h2><p>Partners can apply for marketing funds here.</p>
<h2>Contact Sales</h2></html>"""


def test_inline_jobs_reads_role_sections_only():
    [job] = inline_jobs(INLINE_PAGE, "https://acme.com/careers")
    assert job.title == "Support Specialist (Hybrid)"
    assert job.locations == ["Boston, MA (Hybrid)"] and job.url == "https://acme.com/careers"
    assert "go-to person" in job.description


@pytest.mark.asyncio
@respx.mock
async def test_website_prefers_json_ld_job_postings():
    ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "JobPosting", "title": "Data Analyst", "identifier": {"value": "DA-7"}, "datePosted": "2026-11-03T13:00:00Z",
         "description": "&lt;p&gt;SQL and Tableau.&lt;/p&gt;", "url": "https://acme.com/careers/data-analyst",
         "jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}}},
    ]}
    page = f'<html><script type="application/ld+json">{json.dumps(ld)}</script></html>'
    respx.get("https://acme.com/careers").mock(return_value=httpx.Response(200, text=page))
    async with httpx.AsyncClient() as client:
        [job] = await ADAPTERS["website"].fetch(client, "https://acme.com/careers")
    assert job.external_id == "DA-7" and job.title == "Data Analyst" and job.locations == ["Austin, TX, US"]
    assert job.description == "SQL and Tableau." and job.posted_at.hour == 13


@pytest.mark.asyncio
@respx.mock
async def test_website_follows_job_links_and_skips_non_jobs():
    listing = """<a href="/careers/data-analyst">Data Analyst</a><a href="/careers/life-at-acme">Life at Acme</a>
                 <a href="https://boards.greenhouse.io/acme/jobs/1">Engineer</a><a href="/blog/post">Blog</a>"""
    respx.get("https://acme.com/careers").mock(return_value=httpx.Response(200, text=listing))
    respx.get("https://acme.com/careers/data-analyst").mock(
        return_value=httpx.Response(200, text=f"<h1>Data Analyst</h1>{DESCRIPTION}"))
    respx.get("https://acme.com/careers/life-at-acme").mock(
        return_value=httpx.Response(200, text="<h1>Life at Acme</h1><p>We have snacks.</p>"))
    assert set(job_links(listing, "https://acme.com/careers")) == {
        "https://acme.com/careers/data-analyst", "https://acme.com/careers/life-at-acme"}
    async with httpx.AsyncClient() as client:
        jobs = await ADAPTERS["website"].fetch(client, "https://acme.com/careers")
        assert [(j.title, j.external_id) for j in jobs] == [("Data Analyst", "https://acme.com/careers/data-analyst")]
        # Known jobs aren't fetched again.
        detail = respx.get("https://acme.com/careers/data-analyst")
        calls = detail.call_count
        await ADAPTERS["website"].fetch(client, "https://acme.com/careers", known_ids={"https://acme.com/careers/data-analyst"})
        assert detail.call_count == calls


@pytest.mark.asyncio
@respx.mock
async def test_add_careers_url_without_ats_uses_website_reader(session):
    from fastapi.testclient import TestClient

    from app.main import app

    respx.get("https://wizer.example/careers").mock(return_value=httpx.Response(200, text=INLINE_PAGE))
    from tests.conftest import sign_up

    with TestClient(app) as c:
        sign_up(c)
        r = c.post("/api/companies/from-url", json={"url": "https://wizer.example/careers", "name": "Wizer"})
    assert r.status_code == 200, r.text
    assert r.json()["company"]["ats"] == "website" and r.json()["company"]["slug"] == "https://wizer.example/careers"


@pytest.mark.asyncio
@respx.mock
async def test_website_reads_a_job_sitemap_it_first_and_remembers_non_jobs():
    from app.sources import website

    website._not_jobs.clear()
    sitemap = """<urlset><url><loc>https://jobs.acme.com/job-opening/</loc></url>
      <url><loc>https://jobs.acme.com/job-opening/grocery-clerk-stocker/</loc></url>
      <url><loc>https://jobs.acme.com/job-opening/sr-mobile-developer-payments/</loc></url>
      <url><loc>https://jobs.acme.com/about-us/</loc></url>
      <url><loc>https://elsewhere.com/jobs/engineer/</loc></url></urlset>"""
    respx.get("https://jobs.acme.com/job_opening-sitemap.xml").mock(return_value=httpx.Response(200, text=sitemap))
    dev = respx.get("https://jobs.acme.com/job-opening/sr-mobile-developer-payments/").mock(return_value=httpx.Response(
        200, text="<h1>Sr Mobile Developer - Payments</h1><p>Location: Lakeland, FL</p><p>Date Posted: Dec 03, 2026</p>"
                  "<p>Responsibilities: build the app. Requirements: Swift. Benefits and how to apply.</p>"))
    clerk = respx.get("https://jobs.acme.com/job-opening/grocery-clerk-stocker/").mock(
        return_value=httpx.Response(200, text="<h1>Grocery Clerk/Stocker</h1><p>Find a store near you.</p>"))
    assert website.sitemap_job_links(sitemap, "https://jobs.acme.com/job_opening-sitemap.xml")[0].endswith("sr-mobile-developer-payments/")
    async with httpx.AsyncClient() as client:
        [job] = await ADAPTERS["website"].fetch(client, "https://jobs.acme.com/job_opening-sitemap.xml")
        assert job.title == "Sr Mobile Developer - Payments" and job.locations == ["Lakeland, FL"]
        assert job.posted_at.year == 2026 and job.posted_at.month == 12 and job.posted_at.day == 3
        # Next poll: the saved job is listed without a request, and the non-job page isn't read again.
        jobs = await ADAPTERS["website"].fetch(client, "https://jobs.acme.com/job_opening-sitemap.xml",
                                               known_ids={job.external_id})
        assert [j.external_id for j in jobs] == [job.external_id]
        assert dev.call_count == 1 and clerk.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_website_reads_every_part_of_a_numbered_sitemap():
    """Bright Horizons (2026-12-16): jobs move between sitemap1.xml and sitemap2.xml; reading only the first
    closed and reopened ~40 jobs every few hours."""
    from app.sources import website

    website._not_jobs.clear()
    one = "<urlset><url><loc>https://careers.acme.com/us/en/job/A1/Data-Engineer</loc></url></urlset>"
    two = "<urlset><url><loc>https://careers.acme.com/us/en/job/B2/Child-Care-Teacher</loc></url></urlset>"
    respx.get("https://careers.acme.com/us/en/sitemap1.xml").mock(return_value=httpx.Response(200, text=one))
    respx.get("https://careers.acme.com/us/en/sitemap2.xml").mock(return_value=httpx.Response(200, text=two))
    respx.get("https://careers.acme.com/us/en/sitemap3.xml").mock(return_value=httpx.Response(200, text="<urlset>\n</urlset>"))
    known = {"https://careers.acme.com/us/en/job/A1/Data-Engineer", "https://careers.acme.com/us/en/job/B2/Child-Care-Teacher"}
    async with httpx.AsyncClient() as client:
        jobs = await ADAPTERS["website"].fetch(client, "https://careers.acme.com/us/en/sitemap1.xml", known_ids=known)
        assert {j.external_id for j in jobs} == known
        # a part that errors fails the fetch, so its jobs aren't closed
        respx.get("https://careers.acme.com/us/en/sitemap2.xml").mock(return_value=httpx.Response(503))
        with pytest.raises(httpx.HTTPStatusError):
            await ADAPTERS["website"].fetch(client, "https://careers.acme.com/us/en/sitemap1.xml", known_ids=known)
    # a sitemap index is read child by child
    index = ("<sitemapindex><sitemap><loc>https://careers.acme.com/us/en/sitemap1.xml</loc></sitemap>"
             "<sitemap><loc>https://careers.acme.com/us/en/sitemap2.xml</loc></sitemap></sitemapindex>")
    respx.get("https://careers.acme.com/us/en/sitemap_index.xml").mock(return_value=httpx.Response(200, text=index))
    respx.get("https://careers.acme.com/us/en/sitemap2.xml").mock(return_value=httpx.Response(200, text=two))
    async with httpx.AsyncClient() as client:
        jobs = await ADAPTERS["website"].fetch(client, "https://careers.acme.com/us/en/sitemap_index.xml", known_ids=known)
        assert {j.external_id for j in jobs} == known


@pytest.mark.asyncio
@respx.mock
async def test_website_sitemap_stops_reading_pages_once_refused():
    from app.sources import website

    website._not_jobs.clear()
    website_pages = "".join(f"<url><loc>https://jobs.acme.com/jobs/{i}/data-engineer-{i}/</loc></url>" for i in range(6))
    respx.get("https://jobs.acme.com/sitemap-jobs.xml").mock(return_value=httpx.Response(200, text=f"<urlset>{website_pages}</urlset>"))
    pages = respx.get(url__regex=r"https://jobs\.acme\.com/jobs/.*").mock(return_value=httpx.Response(403, text="Just a moment..."))
    website.DETAIL_CONCURRENCY, old = 1, website.DETAIL_CONCURRENCY
    try:
        async with httpx.AsyncClient() as client:
            assert await ADAPTERS["website"].fetch(client, "https://jobs.acme.com/sitemap-jobs.xml") == []
    finally:
        website.DETAIL_CONCURRENCY = old
    assert pages.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_website_sitemap_reads_a_job_built_from_script_variables():
    """Parsons' Webflow site: no JSON-LD in the HTML (a script builds it), and the <h1> is a menu heading."""
    from app.sources import website

    website._not_jobs.clear()
    page = r"""<html><head><script>(function(){
  var jobTitle = "Cyber Security Analyst \"Secret Required\"";
  var jobDescriptionHtml = "<p>&lt;p&gt;Responsibilities: monitor SIEM alerts with Splunk.&lt;/p&gt;&lt;p&gt;Secret Clearance is required&lt;/p&gt;</p>";
  var requisitionId = "R184117";
  var postedDate = "Nov 19, 2026";
  var addressLocality = "Aberdeen";
  var addressRegion = "Maryland";
  var addressCountry = "United States of America";
})();</script></head><body><h1>Where we work</h1></body></html>"""
    respx.get("https://jobs.parsons.com/sitemap.xml").mock(return_value=httpx.Response(
        200, text="<urlset><url><loc>https://jobs.parsons.com/jobs/cyber-security-analyst-r-184117</loc></url>"
             "<url><loc>https://jobs.parsons.com/jobs/ai-developer-r-189033</loc></url></urlset>"))
    gone = respx.get("https://jobs.parsons.com/jobs/ai-developer-r-189033").mock(return_value=httpx.Response(404))
    respx.get("https://jobs.parsons.com/jobs/cyber-security-analyst-r-184117").mock(return_value=httpx.Response(200, text=page))
    async with httpx.AsyncClient() as client:
        [job] = await ADAPTERS["website"].fetch(client, "https://jobs.parsons.com/sitemap.xml")
        # A page taken down but still in the sitemap answers 404 and isn't asked for again.
        await ADAPTERS["website"].fetch(client, "https://jobs.parsons.com/sitemap.xml", known_ids={job.external_id})
    assert gone.call_count == 1
    assert job.title == 'Cyber Security Analyst "Secret Required"'
    assert job.locations == ["Aberdeen, Maryland, United States of America"]
    assert "Splunk" in job.description and "<p>" not in job.description and "&lt;" not in job.description
    assert (job.posted_at.year, job.posted_at.month, job.posted_at.day) == (2026, 11, 19)


@respx.mock
def test_a_careers_page_that_lists_job_board_links_is_refused():
    # houston.com/jobs (Adzuna listings) was tracked as one employer's careers page (2026-12-20).
    import asyncio
    import json as _json
    from app.sources.website import WebsiteAdapter, on_job_board
    ld = [{"@type": "JobPosting", "title": "Nurse", "url": "https://www.adzuna.com/land/ad/1",
           "hiringOrganization": {"name": "X"}, "description": "<p>" + "Care for patients. " * 10 + "</p>"}]
    respx.get("https://houston.example/jobs").mock(return_value=httpx.Response(
        200, text=f'<script type="application/ld+json">{_json.dumps(ld)}</script>'))

    async def run():
        async with httpx.AsyncClient() as client:
            return await WebsiteAdapter().fetch(client, "https://houston.example/jobs")
    with pytest.raises(ValueError):
        asyncio.run(run())
    assert on_job_board("https://www.adzuna.com/land/ad/1") and not on_job_board("https://talent.acme.com/jobs/1")
