"""Taleo Business Edition: one RSS feed per career site (app/sources/taleobe.py)."""
import asyncio

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources.taleobe import TaleoBEAdapter, detect, employer, parse_feed

FEED = """<?xml version="1.0" encoding="UTF-8" ?><rss xmlns:taleo="urn:TBERss" version="2.0"><channel>
<title>WILMINGTON UNIVERSITY Job Feed</title>
<item><title>Systems Administrator</title><link>x</link><pubDate>Tue, 08 Dec 2026 20:45:48 GMT</pubDate>
<taleo:reqId>17</taleo:reqId><taleo:location>New Castle, DE</taleo:location><taleo:department>IT</taleo:department>
<taleo:html-description>&lt;p&gt;Run Linux servers and \u2013 write scripts.&lt;/p&gt;</taleo:html-description></item>
<item><title>Assistant Coach</title><link>y</link><pubDate>Tue, 08 Dec 2026 20:45:48 GMT</pubDate>
<taleo:reqId>18</taleo:reqId><taleo:location>WU Sports Complex</taleo:location></item>
</channel></rss>"""


def test_taleobe_detects_sites_in_every_link_form():
    assert detect("https://phf.tbe.taleo.net/phf03/ats/careers/v2/searchResults?org=CALTECH&cws=37") == \
        "phf.tbe.taleo.net|phf03|CALTECH|37"
    assert detect("https://phh.tbe.taleo.net/phh02/ats/careers/v2/jobSearch?act=redirectCwsV2&cws=41&org=MIDSTECH") \
        == "phh.tbe.taleo.net|phh02|MIDSTECH|41"
    assert detect("https://ch.tbe.taleo.net/CH17/ats/careers/jobSearch.jsp?org=FHDA&amp;cws=1") == \
        "ch.tbe.taleo.net|CH17|FHDA|1"
    assert detect_board("https://phh.tbe.taleo.net/dispatcher/servlet/DispatcherServlet?org=MIDSTECH&act=x&cws=45") \
        == ("taleobe", "phh.tbe.taleo.net||MIDSTECH|45")


def test_taleobe_reads_its_feed_and_places_building_names_in_the_sites_city():
    jobs = parse_feed(FEED, "phh.tbe.taleo.net", "phh02", "WILMU", "51")
    assert [j.external_id for j in jobs] == ["17", "18"]
    assert jobs[0].locations == ["New Castle, DE"] and jobs[1].locations == ["New Castle, DE"]
    assert "Linux servers" in jobs[0].description
    assert jobs[0].url == "https://phh.tbe.taleo.net/phh02/ats/careers/v2/viewRequisition?org=WILMU&cws=51&rid=17"
    assert jobs[0].posted_at.year == 2026
    assert employer(FEED) == "WILMINGTON UNIVERSITY"


def test_taleobe_resolves_a_dispatcher_link_and_decodes_windows_text():
    slug = "phh.tbe.taleo.net||WILMU|51"
    with respx.mock() as mock:
        mock.get(url__regex=r".*DispatcherServlet.*").respond(
            302, headers={"Location": "https://phh.tbe.taleo.net/phh02/ats/careers/v2/jobSearch?org=WILMU&cws=51"})
        mock.get(url__regex=r".*/phh02/ats/careers/v2/jobSearch.*").respond(200, text="<html></html>")
        mock.get(url__regex=r".*/phh02/ats/servlet/Rss.*").respond(200, content=FEED.encode("cp1252"))

        async def go():
            async with httpx.AsyncClient() as client:
                return await TaleoBEAdapter().fetch(client, slug)
        jobs = asyncio.run(go())
    assert len(jobs) == 2 and "\u2013" in jobs[0].description
