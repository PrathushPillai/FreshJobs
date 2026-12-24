"""JazzHR's sitemaps keep listing jobs whose page answers 410 Gone: the sweep closes them, and the next poll
of the sitemap doesn't reopen them (Adapter.lists_gone_jobs)."""

from datetime import timedelta

import httpx
import pytest
import respx

from app.models import Company, JobEvent, ProbeCache
from app.pipeline.liveness import sweep_source
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob


def _jobs(n: int) -> list[NormalizedJob]:
    return [NormalizedJob(external_id=f"acme/{i}", title=f"Data Analyst {i}", url=f"https://acme.applytojob.com/apply/{i}/x",
                          locations=["Boston, MA"], company_name="Acme") for i in range(n)]


def _jazz(session, now):
    jazz = Company(name="JazzHR", ats="jazzhr", slug="all")
    session.add(jazz)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, jazz, [], prefs, now - timedelta(hours=1))
    jobs = process_company(session, jazz, _jobs(5), prefs, now)
    session.flush()
    return jazz, prefs, sorted(jobs, key=lambda j: j.id)


@pytest.mark.asyncio
@respx.mock
async def test_sweep_closes_gone_jobs_and_the_listing_does_not_reopen_them(session, now):
    jazz, prefs, jobs = _jazz(session, now)
    for i, job in enumerate(jobs):
        respx.get(job.url).mock(return_value=httpx.Response(410 if i in (1, 3) else 200, text="Apply"))
    async with httpx.AsyncClient() as client:
        counts = await sweep_source(session, client, "jazzhr", now, limit=10)
    assert counts["checked"] == 5 and counts["closed"] == 2
    assert [j.closed_at is not None for j in jobs] == [False, True, False, True, False]
    assert all(j.checked_at == now for j in jobs)

    # The sitemap still lists all five: the gone ones stay closed, with no "reopened" event.
    process_company(session, jazz, _jobs(5), prefs, now + timedelta(hours=1))
    assert [j.closed_at is not None for j in jobs] == [False, True, False, True, False]
    assert session.query(JobEvent).filter(JobEvent.kind == "reopened").count() == 0


@pytest.mark.asyncio
@respx.mock
async def test_sweep_goes_on_from_its_cursor_wraps_around_and_stops_when_refused(session, now):
    jazz, _, jobs = _jazz(session, now)
    for job in jobs:
        respx.get(job.url).mock(return_value=httpx.Response(200, text="Apply"))
    async with httpx.AsyncClient() as client:
        await sweep_source(session, client, "jazzhr", now, limit=3)
        assert session.get(ProbeCache, f"sweep:{jazz.id}").found == str(jobs[2].id)
        counts = await sweep_source(session, client, "jazzhr", now, limit=3)  # jobs 3, 4, then 0 again
        assert counts["checked"] == 3 and counts.get("wrapped")
        assert session.get(ProbeCache, f"sweep:{jazz.id}").found == str(jobs[0].id)

        respx.get(jobs[1].url).mock(return_value=httpx.Response(429))
        counts = await sweep_source(session, client, "jazzhr", now, limit=3)
    assert counts.get("refused") and counts["checked"] == 0
    assert session.get(ProbeCache, f"sweep:{jazz.id}").found == str(jobs[0].id)  # job 1 is read next time
    assert all(j.closed_at is None for j in jobs)


def test_only_jazzhr_lists_gone_jobs():
    from app.sources import ADAPTERS

    assert [ats for ats, a in ADAPTERS.items() if a.lists_gone_jobs] == ["jazzhr"]


@pytest.mark.asyncio
@respx.mock
async def test_open_pages_whose_text_mentions_closing_stay_open():
    """Phrases found in open postings by the 2026-12-13 audit: they closed ~1,300 open jobs in 6 days."""
    from app.pipeline.liveness import check

    ld = '<script type="application/ld+json">{"@type": "JobPosting", "title": "Data Analyst"}</script>'
    pages = {
        "https://a.applytojob.com/apply/1": ld + "<p>Review continues until the position is filled.</p>",
        "https://a.applytojob.com/apply/2": "<p>Applicants will be notified that the position has been filled.</p>",
        "https://a.applytojob.com/apply/3": "<h1>Nurse</h1><p>Don't see the job you are looking for?</p>",
        "https://jobs.acme.com/us/en/job/4": ('<script>phApp.ddo = {"jobDetail": {"status": 200, "data": {"job": '
                                             '{"title": "Engineer"}}}};</script><div>We\'re sorry, the job you are '
                                             'trying to apply for has been filled</div>'),
        "https://a.applytojob.com/apply/5": "<h1>Sorry</h1><p>This position has been filled.</p>",
    }
    for url, html in pages.items():
        respx.get(url).mock(return_value=httpx.Response(200, text=html))
    async with httpx.AsyncClient() as client:
        got = {url[-1]: (await check(client, url))[0] for url in pages}
    assert got == {"1": True, "2": True, "3": True, "4": True, "5": False}


@pytest.mark.asyncio
@respx.mock
async def test_the_sweep_closes_only_pages_that_are_gone(session, now):
    """A listing that keeps gone jobs never reopens a closed one, so the sweep must not act on a phrase."""
    _, _, jobs = _jazz(session, now)
    respx.get(jobs[0].url).mock(return_value=httpx.Response(200, text="<p>This position has been filled.</p>"))
    respx.get(jobs[1].url).mock(return_value=httpx.Response(404))
    for job in jobs[2:]:
        respx.get(job.url).mock(return_value=httpx.Response(200, text="Apply"))
    async with httpx.AsyncClient() as client:
        counts = await sweep_source(session, client, "jazzhr", now, limit=10)
    assert counts["closed"] == 1 and jobs[0].closed_at is None and jobs[1].closed_at is not None


@pytest.mark.asyncio
@respx.mock
async def test_the_sweep_closes_jobs_of_a_jazzhr_account_that_is_no_longer_active(session, now):
    """JazzHR answers 200 with an "Inactive Career Page" for every job of an account that left it (2026-12-24)."""
    _, _, jobs = _jazz(session, now)
    respx.get(jobs[0].url).mock(return_value=httpx.Response(200, text=(
        "<html><head><title>JazzHR - Inactive Career Page</title></head>"
        "<body>This account is no longer active. Learn more about JazzHR.</body></html>")))
    for job in jobs[1:]:
        respx.get(job.url).mock(return_value=httpx.Response(200, text="Apply"))
    async with httpx.AsyncClient() as client:
        counts = await sweep_source(session, client, "jazzhr", now, limit=10)
    assert counts["closed"] == 1 and jobs[0].closed_at is not None and jobs[1].closed_at is None
