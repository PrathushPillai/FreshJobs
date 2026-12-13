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
