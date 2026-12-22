"""PeopleAdmin university job sites: one Atom feed, the posting's page for new IT jobs (app/sources/peopleadmin.py)."""
import asyncio

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources import peopleadmin
from app.sources.peopleadmin import PeopleAdminAdapter, detect

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xml:lang="en-US" xmlns="http://www.w3.org/2005/Atom" xmlns:pa="utah.peopleadmin.com">
  <entry>
    <id>https://utah.peopleadmin.com/postings/1</id>
    <published>2026-12-21T16:10:05-07:00</published>
    <link rel="alternate" type="text/html" href="https://utah.peopleadmin.com/postings/1"/>
    <title>Systems Administrator &amp; Cloud Engineer</title>
    <author><name>00143 - UIT</name></author>
    <pa:location>Salt Lake City, UT</pa:location>
  </entry>
  <entry>
    <id>https://utah.peopleadmin.com/postings/2</id>
    <published>2026-12-20T10:00:00-07:00</published>
    <link rel="alternate" type="text/html" href="https://utah.peopleadmin.com/postings/2"/>
    <title>Assistant Professor of Psychology</title>
  </entry>
  <entry>
    <id>https://utah.peopleadmin.com/postings/3</id>
    <published>2026-12-19T10:00:00-07:00</published>
    <link rel="alternate" type="text/html" href="https://utah.peopleadmin.com/postings/3"/>
    <title>Data Analyst</title>
  </entry>
  <entry>
    <link rel="alternate" type="text/html" href="https://utah.peopleadmin.com/postings/4"/>
    <title>Web Developer</title>
    <pa:location>Campus</pa:location>
  </entry>
</feed>"""
PAGE = """<table><tr><th>City</th><td>Ogden, UT</td></tr>
<tr><th>Job Summary</th><td><p>Builds dashboards in SQL and Python for the registrar's office.</p></td></tr>
<tr><th>EEO/Non-Discrimination Information</th><td>Boilerplate</td></tr></table>"""


@respx.mock
def test_peopleadmin_reads_the_feed_keeps_it_titles_and_reads_new_pages(monkeypatch):
    monkeypatch.setattr(peopleadmin, "_PACE", peopleadmin.http_util.Spacer(0))
    respx.get("https://utah.peopleadmin.com/postings/search.atom").mock(return_value=httpx.Response(200, text=FEED))
    pages = respx.get("https://utah.peopleadmin.com/postings/3").mock(return_value=httpx.Response(200, text=PAGE))

    async def go():
        async with httpx.AsyncClient() as client:
            return await PeopleAdminAdapter().fetch(client, "utah.peopleadmin.com", known_ids={"1", "4"})
    jobs = asyncio.run(go())
    assert [j.external_id for j in jobs] == ["1", "3", "4"]  # the professor post is left out
    sysadmin, analyst, web = jobs
    assert web.locations == ["Salt Lake City, UT"]  # the site's city for a bare "Campus"
    assert sysadmin.title == "Systems Administrator & Cloud Engineer"
    assert sysadmin.locations == ["Salt Lake City, UT"] and sysadmin.posted_at.year == 2026
    assert analyst.locations == ["Ogden, UT"] and "dashboards in SQL" in analyst.description
    assert "Boilerplate" not in analyst.description
    assert pages.call_count == 1


def test_peopleadmin_sites_are_detected():
    assert detect("https://utah.peopleadmin.com/postings/213084") == "utah.peopleadmin.com"
    assert detect_board("https://jobs-ua.peopleadmin.com/postings/1") == ("peopleadmin", "jobs-ua.peopleadmin.com")
    assert detect("https://example.com/postings/1") is None


@respx.mock
def test_a_board_check_counts_campus_postings_as_us(monkeypatch):
    from app.pipeline.board_lists import vet
    monkeypatch.setattr(peopleadmin, "_PACE", peopleadmin.http_util.Spacer(0))
    feed = FEED.replace("<pa:location>Salt Lake City, UT</pa:location>", "<pa:location>Campus</pa:location>")
    respx.get("https://utah.peopleadmin.com/postings/search.atom").mock(return_value=httpx.Response(200, text=feed))

    async def go():
        async with httpx.AsyncClient() as client:
            return await vet(client, "peopleadmin", "utah.peopleadmin.com")
    seen, us, it = asyncio.run(go())
    assert (seen, us) == (3, 3) and it >= 2
