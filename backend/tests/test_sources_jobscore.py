"""JobScore boards: one JSON feed per board (app/sources/jobscore.py)."""
import asyncio

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources.jobscore import JobScoreAdapter, detect

FEED = {"company_name": "PTP", "jobs": [
    {"id": "c-abc", "title": "Senior Data Engineer", "detail_url": "https://careers.jobscore.com/careers/ptp/jobs/x",
     "location": "Remote", "city": "Austin", "state": "TX", "country": "US", "remote": "Yes | Can telecommute",
     "description": "<p>Build <b>pipelines</b> in Python and SQL.</p>", "department": "Data",
     "opened_date": "2026-11-11T20:44:10.790Z"},
    {"id": "c-def", "title": "Office Manager", "city": "Boston", "state": "MA", "country": "US", "remote": "No"},
    {"id": "", "title": "broken"},
]}


@respx.mock
def test_jobscore_reads_a_boards_feed():
    respx.get("https://careers.jobscore.com/jobs/ptp/feed.json").mock(return_value=httpx.Response(200, json=FEED))

    async def run():
        async with httpx.AsyncClient() as client:
            return await JobScoreAdapter().fetch(client, "ptp")
    jobs = asyncio.run(run())
    assert [j.external_id for j in jobs] == ["c-abc", "c-def"]
    first = jobs[0]
    assert first.locations == ["Austin, TX, United States"] and first.remote and "pipelines" in first.description
    assert first.posted_at.year == 2026 and first.url.endswith("/jobs/x")
    assert not jobs[1].remote


def test_jobscore_boards_are_detected():
    assert detect("https://careers.jobscore.com/careers/ptp/jobs/account-executive-c-1") == "ptp"
    assert detect_board("https://careers.jobscore.com/careers/Ierus") == ("jobscore", "ierus")
    assert detect("https://example.com/careers") is None
