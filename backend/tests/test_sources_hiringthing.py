"""HiringThing: customer sitemaps from one S3 index, IT-looking titles only, new ones read from JSON-LD."""
import asyncio
import gzip
import json

import httpx
import pytest
import respx

from app.sources import hiringthing
from app.sources.hiringthing import HiringThingAdapter

INDEX = """<sitemapindex><sitemap><loc>https://s3.amazonaws.com/b/sitemaps/cid_00000001_sitemap.xml.gz</loc></sitemap>
<sitemap><loc>https://s3.amazonaws.com/b/sitemaps/cid_00000002_sitemap.xml.gz</loc></sitemap></sitemapindex>"""
MAP1 = """<urlset><url><loc>https://acme.prismhr-hire.com/job/101/senior-software-engineer</loc></url>
<url><loc>https://acme.prismhr-hire.com/job/102/forklift-operator</loc></url></urlset>"""
MAP2 = """<urlset><url><loc>https://beta.hiringthing.com/job/201/data-analyst</loc></url></urlset>"""
LD = {"@type": "JobPosting", "title": "Senior Software Engineer",
      "hiringOrganization": {"@type": "Organization", "name": "Acme Corp"},
      "jobLocation": {"@type": "Place", "address": {"addressLocality": "Wilmington", "addressRegion": "NC",
                                                    "addressCountry": "US"}},
      "datePosted": "2026-12-01", "description": "<p>Build APIs in Python.</p>"}


def _mock(map1_status=200):
    respx.get(hiringthing.INDEX).mock(return_value=httpx.Response(200, text=INDEX))
    respx.get("https://s3.amazonaws.com/b/sitemaps/cid_00000001_sitemap.xml.gz").mock(
        return_value=httpx.Response(map1_status, content=gzip.compress(MAP1.encode())))
    respx.get("https://s3.amazonaws.com/b/sitemaps/cid_00000002_sitemap.xml.gz").mock(
        return_value=httpx.Response(200, content=gzip.compress(MAP2.encode())))


def _run(**kw):
    async def run():
        async with httpx.AsyncClient() as client:
            return await HiringThingAdapter().fetch(client, "hiringthing", **kw)
    return asyncio.run(run())


@respx.mock
def test_hiringthing_keeps_it_titles_reads_new_pages_and_lists_known_ones(monkeypatch):
    monkeypatch.setattr(hiringthing, "REQUEST_SPACING", 0)
    _mock()
    page = respx.get("https://acme.prismhr-hire.com/job/101/senior-software-engineer").mock(
        return_value=httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(LD)}</script>'))
    forklift = respx.get("https://acme.prismhr-hire.com/job/102/forklift-operator")
    jobs = {j.external_id: j for j in _run(known_ids={"201"})}
    assert set(jobs) == {"101", "201"}  # the forklift job is never saved
    assert page.call_count == 1 and not forklift.called
    new = jobs["101"]
    assert new.company_name == "Acme Corp" and "Wilmington" in new.locations[0] and "Python" in new.description
    assert jobs["201"].title == "data analyst"


@respx.mock
def test_hiringthing_a_missing_customer_sitemap_fails_the_fetch():
    _mock(map1_status=503)
    with pytest.raises(httpx.HTTPStatusError):
        _run(known_ids={"201"})


def test_hiringthing_postings_parse_links():
    assert hiringthing.postings(MAP1)[0] == (
        "https://acme.prismhr-hire.com/job/101/senior-software-engineer", "101", "senior software engineer")
