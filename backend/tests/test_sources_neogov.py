"""NEOGOV (governmentjobs.com): public employers' IT jobs from one shared search (app/sources/neogov.py)."""
import asyncio
import json

import httpx
import respx

from app.sources import neogov
from app.sources.neogov import NeogovAdapter, add_page, list_jobs

HOST = "www.governmentjobs.com"


def _item(jid, title, employer="State of Washington", place="Thurston County &#x2013; Olympia, WA - Flexible/Hybrid",
          pay="$90,000.00 - $115,200.00 Annually"):
    return (f'<li class="job-item" data-job-id="{jid}" data-job-title="{title}" data-job-category="IT and Computers" '
            f'data-job-employer="{employer}" data-job-location="{place}" data-job-department="IT">'
            f'<h3><a class="job-details-link" href="/jobs/{jid}/slug">{title}</a></h3>'
            f'<div class="primaryInfo">Full-Time | {pay} | Closes in 2 weeks</div></li>')


def _results(items, total):
    return f'<span id="jobs-found" class="sr-only"> {total} jobs found. Page 1. </span><ul>{"".join(items)}</ul>'


def _page(title="Systems Engineer"):
    posting = {"@context": "https://schema.org/", "@type": "JobPosting", "title": title,
               "description": "&lt;p&gt;Run the data center and write Python scripts for its servers.&lt;/p&gt;"
                              * 3,
               "datePosted": "2026-12-24", "validThrough": "2027-01-07T23:59:00",
               "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress",
                                                             "addressLocality": "Anchorage, AK"}}}
    return f'<script type="application/ld&#x2B;json">{json.dumps(posting)}</script>'


def test_neogov_reads_a_results_page():
    jobs, total = list_jobs(HOST, _results([_item("5369948-0", "Data Center Infrastructure Specialist"),
                                            _item("1-0", "Tech", pay="$7,885.00 - $10,604.00 Monthly")], 887))
    assert total == 887
    job = jobs[0]
    assert job.external_id == "5369948-0"
    assert job.company_name == "State of Washington"
    assert job.locations == ["Olympia, WA"]
    assert (job.pay_min, job.pay_max, job.pay_period) == (90000, 115200, "year")
    assert job.url == "https://www.governmentjobs.com/jobs/5369948-0/slug"
    assert jobs[1].pay_period == "month"


def test_neogov_job_page_gives_description_dates_and_escaped_ld_type():
    jobs, _ = list_jobs(HOST, _results([_item("5-0", "Systems Engineer", place="")], 1))
    add_page(jobs[0], _page())
    job = jobs[0]
    assert "Python scripts" in job.description
    assert job.posted_at.date().isoformat() == "2026-12-24"
    assert job.valid_through is not None
    assert job.locations == ["Anchorage, AK"]


def test_neogov_keeps_it_titles_reads_new_pages_and_a_full_read_is_complete(monkeypatch):
    monkeypatch.setattr(neogov, "_seen", {})
    monkeypatch.setattr(neogov, "_capped", set())
    monkeypatch.setattr(neogov._PACE, "seconds", 0)
    monkeypatch.setattr(neogov, "SEARCHES", ("category%5B0%5D=IT%20and%20Computers", "keyword=data"))
    first = _results([_item("1-0", "Software Developer"), _item("2-0", "Bus Driver")], 2)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__regex=r".*/jobs\?category.*").respond(200, text=first)
        mock.get(url__regex=r".*/jobs\?keyword=data.*").respond(200, text=_results([], 0))
        page = mock.get(url__regex=r".*/jobs/1-0/slug").respond(200, text=_page("Software Developer"))

        async def go(**kw):
            async with httpx.AsyncClient() as client:
                return await NeogovAdapter().fetch(client, HOST, **kw)
        jobs = asyncio.run(go(first_scan=True))
    assert [j.external_id for j in jobs] == ["1-0"]  # the bus driver isn't IT
    assert page.called and "Python" in jobs[0].description
    assert NeogovAdapter().last_fetch_complete(HOST)


def test_neogov_refusal_makes_the_scan_incomplete(monkeypatch):
    monkeypatch.setattr(neogov, "_seen", {})
    monkeypatch.setattr(neogov, "_capped", set())
    monkeypatch.setattr(neogov._PACE, "seconds", 0)
    monkeypatch.setattr(neogov, "PAUSE_AFTER_REFUSAL", 0)
    monkeypatch.setattr(neogov, "SEARCHES", ("category%5B0%5D=IT%20and%20Computers", "keyword=data"))
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__regex=r".*/jobs\?category.*").respond(200, text=_results([_item("1-0", "Developer")], 1))
        mock.get(url__regex=r".*/jobs\?keyword=data.*").respond(429)

        async def go():
            async with httpx.AsyncClient() as client:
                return await NeogovAdapter().fetch(client, HOST, known_ids={"1-0"})
        jobs = asyncio.run(go())
    assert [j.external_id for j in jobs] == ["1-0"]
    assert not NeogovAdapter().last_fetch_complete(HOST)


def test_a_job_without_a_department_saves(session):
    from app.models import Company
    from app.pipeline.poller import process_company
    from app.sources.base import NormalizedJob

    company = Company(name="NEOGOV", ats="neogov", slug=HOST)
    session.add(company)
    session.commit()
    job = NormalizedJob(external_id="1-0", title="Developer", url="https://x/1", locations=["Austin, TX"],
                        company_name="City of Austin")
    job.department = None
    from datetime import datetime, timezone

    from app.models import Job
    from app.prefs import get_prefs
    process_company(session, company, [job], get_prefs(session), datetime.now(timezone.utc))
    assert session.query(Job).one().department == ""


def test_a_listed_place_without_a_state_takes_the_pages_address():
    jobs, _ = list_jobs(HOST, _results([_item("7-0", "Network Engineer", place="Farmington Hills")], 1))
    page = _page("Network Engineer").replace('"addressLocality": "Anchorage, AK"',
                                             '"addressLocality": "Farmington Hills", "addressRegion": "MI"')
    add_page(jobs[0], page)
    assert "MI" in jobs[0].locations[0]


def test_public_programming_jobs_are_not_it_but_programmers_are():
    from app.pipeline.tech_roles import classify
    for title in ("Facility Programmer (Ice Arena)", "Director of Public Affairs Programming",
                  "Manager, Programming and Monitoring", "SEASONAL Recreation Instructor - Adult Programming"):
        assert classify(title) == "other", title
    for title in ("Apps Programmer Analyst", "Programmer", "Director of Software Programming", "Mainframe Programmer III"):
        assert classify(title) == "tech", title
