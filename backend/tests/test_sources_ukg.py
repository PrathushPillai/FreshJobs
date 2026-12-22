"""UKG Pro Recruiting boards: one JSON list per board, the posting on each job page (app/sources/ukg.py)."""
import asyncio
import json

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources import ukg
from app.sources.ukg import UKGAdapter, detect, detail_data

SLUG = "recruiting2.ultipro.com/MIL1017/f54234e9-dfde-b183-fd20-4fbdb19cba7a"
BASE = "https://recruiting2.ultipro.com/MIL1017/JobBoard/f54234e9-dfde-b183-fd20-4fbdb19cba7a"


def _opp(i, title, city="Seattle", state="WA", country="USA", kind=0):
    return {"Id": f"0000000{i}-aaaa-bbbb-cccc-dddddddddddd", "Title": title, "JobCategoryName": "IT",
            "PostedDate": "2026-12-21T20:37:16.953Z", "JobLocationType": kind,
            "Locations": [{"LocalizedName": None, "Address": {"City": city, "State": {"Code": state, "Name": state} if state else None,
                                                              "Country": {"Code": country, "Name": "India"}}}]}


LIST = {"totalCount": 2, "opportunities": [_opp(1, "Data Engineer II", kind=2),
                                           _opp(2, "Data Engineer", city="Gurgaon", state=None, country="IND"),
                                           {"Id": "", "Title": "broken"}]}
PAGE = ('<html><script>var x = new US.Opportunity.CandidateOpportunityDetail('
        + json.dumps({"Id": "x", "Description": "<p>Build <b>pipelines</b> in Python and SQL every day.</p>",
                      "PostedDate": "2026-12-20T10:00:00Z"})
        + ');</script></html>')


def _run(adapter, **kw):
    async def go():
        async with httpx.AsyncClient() as client:
            return await adapter.fetch(client, SLUG, **kw)
    return asyncio.run(go())


@respx.mock
def test_ukg_reads_a_boards_list_and_new_jobs_pages(monkeypatch):
    monkeypatch.setattr(ukg, "_PACE", ukg.http_util.Spacer(0))
    respx.post(f"{BASE}/JobBoardView/LoadSearchResults").mock(return_value=httpx.Response(200, json=LIST))
    page = respx.get(url__startswith=f"{BASE}/OpportunityDetail").mock(return_value=httpx.Response(200, text=PAGE))
    adapter = UKGAdapter()
    jobs = _run(adapter, known_ids={"00000002-aaaa-bbbb-cccc-dddddddddddd"})
    assert [j.title for j in jobs] == ["Data Engineer II", "Data Engineer"]
    first, second = jobs
    assert first.locations == ["Seattle, WA, United States"] and first.remote
    assert "pipelines" in first.description and first.posted_at.day == 20
    assert first.url == f"{BASE}/OpportunityDetail?opportunityId=00000001-aaaa-bbbb-cccc-dddddddddddd"
    assert second.locations == ["Gurgaon, India"] and not second.remote and not second.description
    assert page.call_count == 1  # the known job's page isn't read
    assert adapter.last_fetch_complete(SLUG)


@respx.mock
def test_ukg_list_short_of_its_total_is_an_incomplete_read(monkeypatch):
    monkeypatch.setattr(ukg, "_PACE", ukg.http_util.Spacer(0))
    respx.post(f"{BASE}/JobBoardView/LoadSearchResults").mock(
        return_value=httpx.Response(200, json={**LIST, "totalCount": 5}))
    adapter = UKGAdapter()
    _run(adapter, known_ids={"00000001-aaaa-bbbb-cccc-dddddddddddd", "00000002-aaaa-bbbb-cccc-dddddddddddd"})
    assert not adapter.last_fetch_complete(SLUG) and adapter.ages_out(SLUG)


def test_ukg_boards_are_detected():
    url = f"{BASE}/OpportunityDetail?opportunityId=caa572e4-f514-48c0-80c6-620b7465a91e"
    assert detect(url) == SLUG
    assert detect_board(url) == ("ukg", SLUG)
    assert detect("https://medmutual.rec.pro.ukg.net/MED1500MMOO/JobBoard/ef821115-21e9-4a27-9b98-50f8e2f05f30/") \
        == "medmutual.rec.pro.ukg.net/MED1500MMOO/ef821115-21e9-4a27-9b98-50f8e2f05f30"
    assert detect("https://example.com/careers") is None
    assert detail_data("<html>no posting</html>") is None


@respx.mock
def test_ukg_job_page_gives_an_on_demand_description():
    from app.pipeline.describe import fetch_description
    url = f"{BASE}/OpportunityDetail?opportunityId=00000001-aaaa-bbbb-cccc-dddddddddddd"
    respx.get(url).mock(return_value=httpx.Response(200, text=PAGE))

    async def go():
        async with httpx.AsyncClient() as client:
            return await fetch_description(client, url, {})
    assert "pipelines" in asyncio.run(go())
