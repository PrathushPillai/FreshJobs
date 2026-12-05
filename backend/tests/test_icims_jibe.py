"""iCIMS portals that moved to a Jibe site (pipeline/icims_jibe.py), and Jibe never being added on its own."""

import httpx
import respx
from sqlalchemy import select

from app.models import Company, ProbeCache
from app.pipeline import icims_jibe
from app.pipeline.harvest import harvest
from app.sources import auto_addable

REDIRECT = "<script>location.href = 'https:\\/\\/careers.garmin.com\\/careers-home\\/jobs';</script>"


def _portal(session, slug="garmin", name="Garmin", status="ok (0 open)"):
    c = Company(name=name, ats="icims", slug=slug, enabled=True, poll_count=5, last_status=status)
    session.add(c)
    session.commit()
    return c


def test_jibe_is_never_added_by_harvesting(session):
    assert auto_addable("greenhouse") and not auto_addable("jibe") and not auto_addable("simplify")
    url = "https://acme.jibeapply.com/jobs/123"
    assert harvest(session, [("Acme", url)], 10) == []


@respx.mock
def test_an_empty_portal_moves_to_its_jibe_site(session, monkeypatch):
    monkeypatch.setattr(icims_jibe, "PAUSE", 0)
    portal = _portal(session)
    _portal(session, slug="working", name="Working Co", status="ok (40 open)")
    respx.get("https://careers-garmin.icims.com/jobs/search").mock(return_value=httpx.Response(200, text=REDIRECT))
    respx.get("https://careers.garmin.com/api/jobs").mock(
        return_value=httpx.Response(200, json={"totalCount": 412, "jobs": []}))

    out = icims_jibe.step(session)

    assert out["checked"] == 1  # the portal that lists jobs is left alone
    site = session.scalars(select(Company).where(Company.ats == "jibe")).one()
    assert (site.name, site.slug, site.enabled) == ("Garmin", "careers.garmin.com/careers-home", True)
    session.refresh(portal)
    assert not portal.enabled and "careers.garmin.com" in portal.last_status
    assert session.get(ProbeCache, f"jibe:{portal.id}") is not None
    assert icims_jibe.step(session) == {"checked": 0}  # checked once per RECHECK_DAYS


@respx.mock
def test_a_portal_without_a_jibe_site_or_jobs_stays(session, monkeypatch):
    monkeypatch.setattr(icims_jibe, "PAUSE", 0)
    quiet = _portal(session, slug="quiet")
    empty = _portal(session, slug="emptyjibe", name="Empty")
    respx.get("https://careers-quiet.icims.com/jobs/search").mock(return_value=httpx.Response(200, text="<p>No jobs</p>"))
    respx.get("https://careers-emptyjibe.icims.com/jobs/search").mock(return_value=httpx.Response(
        200, text="<script>location.href = 'https://jobs.empty.com/careers-home/jobs';</script>"))
    respx.get("https://jobs.empty.com/api/jobs").mock(return_value=httpx.Response(200, json={"totalCount": 0, "jobs": []}))

    out = icims_jibe.step(session)

    assert out["checked"] == 2 and out["added"] == [] and out["switched_off"] == []
    session.refresh(quiet)
    session.refresh(empty)
    assert quiet.enabled and empty.enabled
    assert not session.scalars(select(Company).where(Company.ats == "jibe")).all()


@respx.mock
def test_jibe_robots_disallow_keeps_the_portal(session, monkeypatch):
    monkeypatch.setattr(icims_jibe, "PAUSE", 0)
    portal = _portal(session)
    respx.get("https://careers-garmin.icims.com/jobs/search").mock(return_value=httpx.Response(200, text=REDIRECT))
    respx.get("https://careers.garmin.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /api/\n"))
    api = respx.get("https://careers.garmin.com/api/jobs").mock(return_value=httpx.Response(200, json={"totalCount": 9}))

    icims_jibe.http_util._robots.clear()
    out = icims_jibe.step(session)

    assert out["added"] == [] and not api.called
    session.refresh(portal)
    assert portal.enabled


def test_site_name_for_a_portal_named_after_its_host():
    assert icims_jibe.site_name("www.osfcareers.org") == "Osfcareers"
    assert icims_jibe.site_name("careers.garmin.com/careers-home") == "Garmin"


@respx.mock
def test_a_big_mostly_non_it_site_is_added_switched_off(session, monkeypatch):
    monkeypatch.setattr(icims_jibe, "PAUSE", 0)
    portal = _portal(session, slug="costco", name="Costco Wholesale Corporation")
    respx.get("https://careers-costco.icims.com/jobs/search").mock(return_value=httpx.Response(
        200, text="<script>location.href = 'https://careers.costco.com/careers-home/jobs';</script>"))
    jobs = [{"data": {"title": "Cashier"}}] * 99 + [{"data": {"title": "Software Engineer"}}]
    respx.get("https://careers.costco.com/api/jobs").mock(
        return_value=httpx.Response(200, json={"totalCount": 18000, "jobs": jobs}))

    icims_jibe.step(session)

    site = session.scalars(select(Company).where(Company.ats == "jibe")).one()
    assert not site.enabled and "1 of its 100" in site.last_status
    session.refresh(portal)
    assert not portal.enabled  # the empty portal is off either way
