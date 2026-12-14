"""The weekly look for employers whose IT jobs reach us only through aggregators (pipeline/coverage.py)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models import Company, Job, ProbeCache
from app.pipeline import coverage
from app.pipeline.autodiscover import Finder
from app.pipeline.normalize import company_key
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob


def agg_job(ext, title, employer, url="", location="Austin, TX"):
    return NormalizedJob(external_id=ext, title=title, url=url or f"https://simplify.jobs/p/{ext}",
                         locations=[location], description="", company_name=employer)


def seed(session):
    now = datetime.now(timezone.utc)
    simplify = Company(name="SimplifyJobs", ats="simplify", slug="new-grad")
    own = Company(name="Tracked Co", ats="greenhouse", slug="trackedco")
    session.add_all([simplify, own])
    session.flush()
    prefs = get_prefs(session)
    process_company(session, simplify, [], prefs, now - timedelta(hours=2))  # baseline poll
    process_company(session, simplify, [
        agg_job("1", "Software Engineer", "Acme Robotics"),
        agg_job("2", "Data Engineer", "Acme Robotics"),
        agg_job("3", "Backend Engineer", "Beta Labs", url="https://jobs.lever.co/betalabs/123"),
        agg_job("4", "Software Engineer", "Tracked Co"),       # has its own board: left out
        agg_job("5", "Line Cook", "Diner Inc"),               # not IT: left out
        agg_job("6", "Software Engineer", "Gamma Consulting"),  # a services name: left out
        agg_job("7", "Software Engineer", "Delta Corp", location="Berlin, Germany"),  # not US: left out
        agg_job("8", "Software Engineer", "TikTok"),  # off limits: left out
    ], prefs, now - timedelta(minutes=5))
    session.commit()


def test_missing_employers_are_aggregator_only_it_employers(session):
    seed(session)
    got = coverage.missing_employers(session)
    assert [e["name"] for e in got] == ["Acme Robotics", "Beta Labs"]
    assert got[0]["it_jobs"] == 2
    session.add(ProbeCache(company_key="agg:" + company_key("Acme Robotics"), probed_at=datetime.now(timezone.utc)))
    session.commit()
    assert [e["name"] for e in coverage.missing_employers(session)] == ["Beta Labs"]  # looked for lately


@pytest.mark.asyncio
async def test_run_adds_boards_with_us_it_jobs_only(session, monkeypatch):
    seed(session)

    async def fake_board_for(self, name):
        return ("ashby", "acmerobotics") if name.startswith("Acme") else None

    async def vet(client, ats, slug):
        return (5, 5, 2) if slug == "betalabs" else (5, 5, 0)  # Acme's board lists no US IT job

    monkeypatch.setattr(Finder, "board_for", fake_board_for)
    monkeypatch.setattr("app.pipeline.board_lists.vet", vet)
    summary = await coverage.run()
    assert summary["looked_for"] == 2 and summary["found"] == 2 and summary["added"] == 1
    assert summary["no_us_it_jobs"] == 1
    session.expire_all()
    # Beta Labs' own board came from the ATS link in its aggregator apply URL
    assert session.query(Company).filter_by(ats="lever", slug="betalabs").one().name == "Beta Labs"
    assert session.query(Company).filter_by(slug="acmerobotics").count() == 0
    assert session.get(ProbeCache, "agg:" + company_key("Acme Robotics")).found == "ashby/acmerobotics"
    assert coverage.missing_employers(session) == []  # both looked for (Beta Labs is now tracked too)


def test_step_runs_once_a_week_at_night(session, monkeypatch):
    calls = []

    async def fake_run(limit=coverage.PER_RUN, dry_run=False):
        calls.append(1)
        return {"looked_for": 0, "found": 0, "added": 0}

    monkeypatch.setattr(coverage, "run", fake_run)
    day = datetime(2026, 12, 15, 8, tzinfo=timezone.utc)
    assert coverage.step(session, day.replace(hour=15)) == "not in the night window"
    assert coverage.step(session, day)["added"] == 0
    assert coverage.step(session, day + timedelta(days=1)) == "done this week"
    assert coverage.step(session, day + timedelta(days=7))["added"] == 0
    assert len(calls) == 2
