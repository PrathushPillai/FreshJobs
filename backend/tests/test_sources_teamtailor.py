"""Teamtailor career sites: one RSS feed per site (sources/teamtailor.py)."""
import asyncio

import httpx
import pytest
import respx

from app.pipeline.detect import detect_board
from app.sources import teamtailor
from app.sources.teamtailor import TeamtailorAdapter

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:tt="https://teamtailor.com/locations"><channel><title>Acme</title>
<item><title>Senior Data Engineer</title>
<description>&lt;p&gt;Build pipelines in Python and SQL for our analytics platform, every day of the week.&lt;/p&gt;</description>
<pubDate>Fri, 18 Dec 2026 09:13:51 +0100</pubDate>
<link>https://acme.teamtailor.com/jobs/123-senior-data-engineer</link><remoteStatus>hybrid</remoteStatus>
<guid>aaaa-bbbb</guid>
<tt:locations><tt:location><tt:name>NYC office</tt:name><tt:city>New York</tt:city><tt:country>United States</tt:country></tt:location>
<tt:location><tt:name>Austin</tt:name><tt:city>Austin</tt:city><tt:country>United States</tt:country></tt:location></tt:locations>
<tt:department>Data</tt:department></item>
<item><title>Remote QA Engineer</title><description>x</description><pubDate>bad date</pubDate>
<link>https://acme.teamtailor.com/jobs/124-qa</link><remoteStatus>fully</remoteStatus><guid>cccc</guid></item>
</channel></rss>"""


@respx.mock
def test_teamtailor_reads_every_job_from_the_rss_feed():
    respx.get("https://acme.teamtailor.com/jobs.rss").mock(return_value=httpx.Response(200, text=FEED))

    async def run():
        async with httpx.AsyncClient() as client:
            return await TeamtailorAdapter().fetch(client, "acme.teamtailor.com")
    jobs = {j.external_id: j for j in asyncio.run(run())}
    a = jobs["aaaa-bbbb"]
    assert a.title == "Senior Data Engineer" and a.locations == ["New York, United States", "Austin, United States"]
    assert "Python" in a.description and a.department == "Data" and a.posted_at.year == 2026 and not a.remote
    assert jobs["cccc"].remote and jobs["cccc"].posted_at is None


@respx.mock
def test_teamtailor_a_page_that_is_not_a_feed_fails():
    respx.get("https://acme.teamtailor.com/jobs.rss").mock(return_value=httpx.Response(200, text="<html>hi</html>"))

    async def run():
        async with httpx.AsyncClient() as client:
            return await TeamtailorAdapter().fetch(client, "acme.teamtailor.com")
    with pytest.raises(ValueError):
        asyncio.run(run())


def test_teamtailor_sites_are_detected_but_not_its_own_hosts():
    assert teamtailor.detect("https://acme.teamtailor.com/jobs/123-x") == "acme.teamtailor.com"
    assert teamtailor.detect("https://acme.na.teamtailor.com/jobs") == "acme.na.teamtailor.com"
    assert teamtailor.detect("https://www.teamtailor.com/en/") is None
    assert detect_board("https://acme.teamtailor.com/jobs/123-x") == ("teamtailor", "acme.teamtailor.com")


def test_teamtailor_connect_login_pages_are_not_avature_portals():
    from app.sources import avature
    assert avature.detect("https://securitas.teamtailor.com/connect/Login") is None
    assert detect_board("https://securitas.teamtailor.com/connect/Login") == ("teamtailor", "securitas.teamtailor.com")
    assert avature.detect("https://careers.acme.com/careers/JobDetail/1") == "careers.acme.com/careers"


def test_teamtailor_country_georgia_becomes_its_code():
    xml = FEED.replace("<tt:city>Austin</tt:city><tt:country>United States</tt:country>",
                       "<tt:city>Tbilisi</tt:city><tt:country>Georgia</tt:country>")
    job = teamtailor.parse_feed(xml)[0]
    assert job.locations[1] == "Tbilisi, GE"
