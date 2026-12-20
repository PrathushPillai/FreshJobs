"""Gusto Hiring (jobs.gusto.com): the sitemap lists postings, new ones are read from their JSON-LD (sources/gusto.py)."""
import asyncio
import json

import httpx
import respx

from app.sources import gusto
from app.sources.gusto import GustoAdapter

U1 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
U2 = "11111111-2222-3333-4444-555555555555"
SITEMAP = f"""<urlset><url><loc>https://jobs.gusto.com/postings/acme-labs-senior-software-engineer-{U1}</loc></url>
<url><loc>https://jobs.gusto.com/postings/old-co-office-manager-{U2}</loc></url>
<url><loc>https://jobs.gusto.com/about</loc></url></urlset>"""
LD = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Senior Software Engineer",
      "hiringOrganization": {"@type": "Organization", "name": "Acme Labs"},
      "jobLocation": {"@type": "Place", "address": {"addressLocality": "Austin", "addressRegion": "TX",
                                                    "addressCountry": "US"}},
      "datePosted": "2026-11-09T12:28:54-08:00", "validThrough": "2026-12-30T00:00:00-08:00",
      "description": "<p>Build services in Python.</p>",
      "baseSalary": {"@type": "MonetaryAmount", "currency": "USD",
                     "value": {"@type": "QuantitativeValue", "unitText": "YEAR", "minValue": 120000, "maxValue": 150000}}}


@respx.mock
def test_gusto_reads_new_postings_and_lists_known_ones(monkeypatch):
    monkeypatch.setattr(gusto, "CRAWL_DELAY", 0)
    respx.get("https://jobs.gusto.com/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP))
    page = respx.get(f"https://jobs.gusto.com/postings/acme-labs-senior-software-engineer-{U1}").mock(
        return_value=httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(LD)}</script>'))

    async def run():
        async with httpx.AsyncClient() as client:
            return await GustoAdapter().fetch(client, "jobs.gusto.com", known_ids={U2})
    jobs = {j.external_id: j for j in asyncio.run(run())}
    assert set(jobs) == {U1, U2} and page.call_count == 1  # the known posting is listed without a request
    new = jobs[U1]
    assert new.company_name == "Acme Labs" and new.title == "Senior Software Engineer"
    assert new.locations and "Austin" in new.locations[0] and "Python" in new.description
    assert new.posted_at.year == 2026 and new.valid_through is not None


def test_gusto_sitemap_parsing():
    rows = gusto.parse_sitemap(SITEMAP)
    assert [r[2] for r in rows] == [U1, U2] and rows[0][1] == "acme-labs-senior-software-engineer"
