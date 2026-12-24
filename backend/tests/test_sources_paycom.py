"""Paycom career portals: a session token from the portal page, then the portal's own JSON API (app/sources/paycom.py)."""
import asyncio

import httpx
import respx

from app.pipeline.detect import detect_board
from app.sources import paycom
from app.sources.paycom import PaycomAdapter, detect, place

KEY = "4BC32F7296CADDE199B7C9EA03369846"
PORTAL = f"https://www.paycomonline.net/v4/ats/web.php/portal/{KEY}/career-page"
SEARCH = "https://portal-applicant-tracking.us-cent.paycomonline.net/api/ats/job-posting-previews/search"


def test_paycom_detects_portals_and_tidies_places():
    assert detect(f"https://www.paycomonline.net/v4/ats/web.php/portal/{KEY.lower()}/jobs/311905") == KEY
    assert detect(f"https://www.paycomonline.net/v4/ats/web.php/jobs?clientkey={KEY}&jpt=") == KEY
    assert detect_board(f"https://www.paycomonline.net/v4/ats/web.php/portal/{KEY}/career-page") == ("paycom", KEY)
    assert place("Cheyenne - North Las Vegas, NV 89030-7837") == "North Las Vegas, NV 89030-7837"
    assert place("Tulsa, OK") == "Tulsa, OK"


def test_paycom_lists_it_jobs_and_reads_new_ones(monkeypatch):
    monkeypatch.setattr(paycom, "_capped", set())
    monkeypatch.setattr(paycom._PACE, "seconds", 0)
    rows = [{"jobId": 7, "jobTitle": "Software Engineer", "locations": "HQ - Tulsa, OK 74103", "remoteType": ""},
            {"jobId": 8, "jobTitle": "Sales Clerk", "locations": "Store - Reno, NV", "remoteType": ""},
            {"jobId": 9, "jobTitle": "Data Analyst", "locations": "", "remoteType": "Fully Remote"}]
    with respx.mock(assert_all_called=False) as mock:
        mock.get(PORTAL).respond(200, text='var configsFromHost = {"sessionJWT":"tok.abc.def","i18n":"x"};')
        search = mock.post(SEARCH).respond(200, json={"jobPostingPreviews": rows, "jobPostingPreviewsCount": 3})
        detail = mock.get(url__regex=r".*/api/ats/job-postings/7$").respond(200, json={"jobPosting": {
            "description": "<p>Build services in Python.</p>", "descriptionTitle": "Description",
            "qualifications": "<p>3 years</p>", "qualificationsTitle": "Qualifications",
            "salaryRange": "$90,000 - $120,000 per year", "location": "HQ - Tulsa, OK 74103"}})

        async def go():
            async with httpx.AsyncClient() as client:
                return await PaycomAdapter().fetch(client, KEY, known_ids={"9"})
        jobs = asyncio.run(go())
    assert search.calls[0].request.headers["Authorization"] == "tok.abc.def"
    by = {j.external_id: j for j in jobs}
    assert set(by) == {"7", "9"}  # the sales clerk isn't IT
    assert detail.called and "Python" in by["7"].description and "Salary: $90,000" in by["7"].description
    assert by["7"].locations == ["Tulsa, OK 74103"]
    assert by["9"].remote and by["9"].locations == ["United States (Remote)"]
    assert by["7"].url.endswith(f"/portal/{KEY}/jobs/7")
    assert PaycomAdapter().last_fetch_complete(KEY)


def test_paycom_portal_without_a_session_fails_instead_of_reading_no_jobs(monkeypatch):
    monkeypatch.setattr(paycom._PACE, "seconds", 0)
    with respx.mock() as mock:
        mock.get(PORTAL).respond(200, text="<html>maintenance</html>")

        async def go():
            async with httpx.AsyncClient() as client:
                return await PaycomAdapter().fetch(client, KEY)
        try:
            asyncio.run(go())
        except ValueError as e:
            assert "session" in str(e)
        else:
            raise AssertionError("expected a failure")


def test_paycom_portals_from_common_crawl_are_candidates_despite_their_id_slug():
    from app.pipeline.harvest import board_candidates
    url = f"https://www.paycomonline.net/v4/ats/web.php/portal/{KEY}/jobs/311905"
    assert board_candidates([url]) == [("paycom", KEY)]
