"""Cornerstone (csod.com) and PageUp university career sites (app/sources/cornerstone.py, app/sources/pageup.py)."""
import asyncio
import json

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources import cornerstone, pageup
from app.sources.cornerstone import CornerstoneAdapter
from app.sources.pageup import PageUpAdapter

CTX = {"corp": "usm", "cultureID": 1, "cultureName": "en-US", "token": "guest-token",
       "endpoints": {"cloud": "https://us.api.csod.com/", "api": "/"}}
PAGE = f"<html><script>csod.context={json.dumps(CTX)};csod.other=1;</script></html>"


def _req(rid, title, city="Hattiesburg", state="MS", desc="Builds reports in SQL."):
    return {"requisitionId": rid, "postingEffectiveDate": "12/22/2026", "postingExpirationDate": "-",
            "displayJobTitle": title, "locations": [{"city": city, "state": state, "country": "US"}],
            "externalDescription": desc}


def _run(adapter, slug):
    async def go():
        async with httpx.AsyncClient() as client:
            return await adapter.fetch(client, slug)
    return asyncio.run(go())


@respx.mock
def test_cornerstone_reads_the_sites_search_with_its_guest_token_and_keeps_it_jobs(monkeypatch):
    monkeypatch.setattr(cornerstone, "_API", cornerstone.http_util.Spacer(0))
    monkeypatch.setattr(cornerstone, "CRAWL_DELAY", 0)
    monkeypatch.setattr(cornerstone, "PAGE_SIZE", 2)
    respx.get("https://usm.csod.com/ux/ats/careersite/1/home?c=usm").mock(return_value=httpx.Response(200, text=PAGE))
    pages = [
        {"data": {"totalCount": 3, "requisitions": [_req(1, "Systems Analyst II"), _req(2, "HVAC I")]}},
        {"data": {"totalCount": 3, "requisitions": [_req(3, "Web Developer", "Long Beach", desc="<p>React</p>")]}},
    ]
    search = respx.post("https://us.api.csod.com/rec-job-search/external/jobs").mock(
        side_effect=[httpx.Response(200, json=p) for p in pages])
    adapter = CornerstoneAdapter()
    jobs = _run(adapter, "usm|1")
    assert [j.external_id for j in jobs] == ["1", "3"]  # HVAC is left out
    assert search.call_count == 2
    sent = search.calls[0].request
    assert sent.headers["Authorization"] == "Bearer guest-token"
    assert json.loads(sent.content)["careerSiteId"] == 1
    analyst, web = jobs
    assert analyst.locations == ["Hattiesburg, MS, US"] and analyst.posted_at.day == 22
    assert analyst.valid_through is None and "SQL" in analyst.description
    assert analyst.url == "https://usm.csod.com/ux/ats/careersite/1/home/requisition/1?c=usm"
    assert web.description == "React"
    assert adapter.last_fetch_complete("usm|1")


def test_cornerstone_and_pageup_links_are_detected():
    assert cornerstone.detect("https://isu.csod.com/ux/ats/careersite/5/home/requisition/2890?c=isu") == "isu|5"
    assert cornerstone.detect("https://mvcc.csod.com/ats/careersite/search.aspx?site=1&c=mvcc") == "mvcc|1"
    assert cornerstone.detect("https://acme.csod.com/client/acme/default.aspx") is None  # the learning system
    assert detect_board("https://tri-c.csod.com/ux/ats/careersite/10/home?c=tri-c") == ("cornerstone", "tri-c|10")
    assert pageup.detect("https://careers.pageuppeople.com/873/eb/en-us/job/564804") == "873/eb"
    assert pageup.detect("https://careers.pageuppeople.com/968/ci/en-us/job/1") is None  # internal careers
    assert detect_board("https://careers.pageuppeople.com/695/cw/en-us/listing/") == ("pageup", "695/cw")


RSS = """<?xml version="1.0" encoding="utf-8"?><rss xmlns:a10="http://www.w3.org/2005/Atom" version="2.0">
<channel xmlns:job="http://pageuppeople.com/">
<item><link>https://careers.pageuppeople.com/873/eb/en-us/job/1</link><title>Information Technology Consultant</title>
<description>Short summary</description><pubDate>Fri, 18 Dec 2026 17:00:00 Z</pubDate>
<job:refNo>1</job:refNo><job:description>&lt;p&gt;Supports &lt;strong&gt;Azure&lt;/strong&gt; and Linux.&lt;/p&gt;</job:description>
<job:location>Northern California|East Bay</job:location><job:closingDate></job:closingDate><job:workType>Staff</job:workType></item>
<item><link>https://careers.pageuppeople.com/873/eb/en-us/job/2</link><title>Lecturer - Biology</title>
<pubDate>Fri, 18 Dec 2026 17:00:00 Z</pubDate><job:location>Northern California|East Bay</job:location></item>
<item><link>https://careers.pageuppeople.com/873/eb/en-us/job/3</link><title>Data Analyst</title>
<pubDate>Thu, 17 Dec 2026 17:00:00 Z</pubDate><job:location>Concord, CA</job:location></item>
</channel></rss>"""


@respx.mock
def test_pageup_reads_the_rss_feed_and_places_region_only_jobs_at_the_home_place(monkeypatch):
    monkeypatch.setattr(pageup, "_PACE", pageup.http_util.Spacer(0))
    respx.get("https://careers.pageuppeople.com/873/eb/en-us/rss/").mock(return_value=httpx.Response(200, text=RSS))
    jobs = _run(PageUpAdapter(), "873/eb|Hayward, CA")
    assert [j.external_id for j in jobs] == ["1", "3"]
    consultant, analyst = jobs
    assert consultant.locations == ["Hayward, CA"]
    assert consultant.description == "Supports Azure and Linux." and consultant.posted_at.day == 18
    assert analyst.locations == ["Concord, CA"]


def test_one_posting_for_several_campuses_of_a_pageup_instance_is_shown_once(session):
    """CSU campuses share PageUp instance 873: a San Francisco Bay Region job is listed on the East Bay, SF State and
    Sonoma feeds with one job id (2026-12-24). The second and third copies are duplicates of the first."""
    from datetime import datetime, timezone

    from app.models import Company
    from app.pipeline.poller import process_company
    from app.prefs import get_prefs
    from app.sources import NormalizedJob

    now = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    prefs = get_prefs(session)
    boards = [Company(name=n, ats="pageup", slug=s, poll_count=1) for n, s in
              (("California State University, East Bay", "873/eb|Hayward, CA"),
               ("San Francisco State University", "873/sf|San Francisco, CA"),
               ("Kenyon College", "695/cw|Gambier, OH"))]
    session.add_all(boards)
    session.flush()

    def job(slug):
        return NormalizedJob(external_id="564426", title="Network Engineer, San Francisco Bay Region Network",
                             url=f"https://careers.pageuppeople.com/{slug}/en-us/job/564426/x",
                             locations=["San Francisco, CA"], description="Run the regional network. " * 10)

    first = process_company(session, boards[0], [job("873/eb")], prefs, now)[0]
    session.flush()
    second = process_company(session, boards[1], [job("873/sf")], prefs, now)[0]
    other = process_company(session, boards[2], [job("695/cw")], prefs, now)[0]
    assert not first.is_repost
    assert second.is_repost and second.repost_of_id == first.id
    assert not other.is_repost  # another instance: ids are its own


def test_cornerstone_places_abroad_spell_out_the_country():
    """A bare country code read as a US state: "Dortmund, DE" was Delaware, "MA" Massachusetts (2026-12-26)."""
    from app.pipeline.filters import is_us_location
    from app.sources.cornerstone import _place

    assert _place({"city": "Dortmund", "country": "DE"}) == "Dortmund, Germany"
    assert _place({"country": "MA"}) == "Morocco"
    assert _place({"city": "Bremen", "state": "Bremen", "country": "DE"}) == "Bremen, Germany"
    assert _place({"city": "Chicago", "state": "IL", "country": "US"}) == "Chicago, IL, US"
    for loc in ({"city": "Dortmund", "country": "DE"}, {"country": "MA"}, {"city": "Calgary", "state": "AB", "country": "CA"}):
        assert not is_us_location(_place(loc), False)
    assert is_us_location(_place({"city": "Chicago", "state": "IL", "country": "US"}), False)


def test_pageup_places_skip_the_labels_written_beside_them():
    from app.sources.pageup import us_places

    assert us_places("Campus Site, Fairfax, VA,Workplace Type, Hybrid Eligible") == ["Fairfax, VA"]
    assert us_places("Mississippi - Main Campus, Main Campus - Starkville, MS") == ["Starkville, MS"]
    assert us_places("Herndon, VA 20171") == ["Herndon, VA"]
    assert us_places("Northern California, East Bay") == []
    assert us_places("Main Campus Gainesville") == []
