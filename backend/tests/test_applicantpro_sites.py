"""New ApplicantPro sites from the platform's sitemap index, hourly (app/pipeline/applicantpro_sites.py)."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import Company, ProbeCache
from app.pipeline import applicantpro_sites
from app.pipeline.applicantpro_sites import sites_in, step

INDEX = """<?xml version='1.0' encoding='UTF-8'?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>https://NewTech.applicantpro.com/job_site_map.xml</loc><lastmod>2026-12-20</lastmod></sitemap>
<sitemap><loc>https://diner.applicantpro.com/job_site_map.xml</loc></sitemap>
<sitemap><loc>https://acmestaffing.applicantpro.com/job_site_map.xml</loc></sitemap>
<sitemap><loc>https://tracked.applicantpro.com/job_site_map.xml</loc></sitemap>
<sitemap><loc>https://seen.applicantpro.com/job_site_map.xml</loc></sitemap>
<sitemap><loc>https://www.applicantpro.com/job_site_map.xml</loc></sitemap>
<sitemap><loc>https://newtech.applicantpro.com/job_site_map.xml</loc></sitemap>
</sitemapindex>"""
NOW = datetime(2026, 12, 20, 21, 0, tzinfo=timezone.utc)


def test_the_index_gives_each_site_once_in_lowercase():
    assert sites_in(INDEX) == ["newtech", "diner", "acmestaffing", "tracked", "seen"]


def test_new_sites_with_us_it_jobs_are_added_under_their_own_name(session):
    session.add(Company(name="Tracked Co", ats="applicantpro", slug="tracked", enabled=True))
    session.add(ProbeCache(company_key="bl:applicantpro:seen", probed_at=NOW - timedelta(hours=3), found="no"))
    session.add(ProbeCache(company_key="bl:applicantpro:diner", probed_at=NOW - timedelta(days=8), found="no"))
    session.commit()
    asked = []

    def checked(subs):
        asked.extend(subs)
        return [("newtech", (12, 10, 3), "New Tech Systems"), ("diner", (8, 8, 0), "Joe's Diner"),
                ("acmestaffing", (20, 20, 5), "Acme Staffing Solutions")]

    out = step(session, now=NOW, index_text=INDEX, checked=checked(applicantpro_sites._due(session, sites_in(INDEX), NOW)))
    assert asked == ["newtech", "acmestaffing", "diner"]  # never-checked first; tracked and recently checked not read
    assert out["added"] == 1 and out["names"] == ["New Tech Systems"] and out["skipped"] == ["Acme Staffing Solutions"]
    added = session.scalars(select(Company).where(Company.ats == "applicantpro", Company.slug == "newtech")).one()
    assert added.name == "New Tech Systems" and added.enabled
    assert session.get(ProbeCache, "bl:applicantpro:diner").found == "us:8 it:0"
    assert session.get(ProbeCache, "bl:applicantpro:newtech").found == "us:10 it:3"
    # The next hour nothing is due: every listed site is tracked or was just checked; a week later the ones
    # without IT jobs are looked at again, the oldest verdict first.
    assert step(session, now=NOW + timedelta(hours=1), index_text=INDEX, checked=[]) == {
        "listed": 5, "checked": 0, "added": 0}
    assert applicantpro_sites._due(session, sites_in(INDEX), NOW + timedelta(days=8)) == ["seen", "acmestaffing", "diner"]


def test_the_isolved_directory_gives_full_hosts():
    xml = INDEX + """<sitemapindex><sitemap><loc>https://LearnBaker.isolvedhire.com/job_site_map.xml</loc></sitemap>
<sitemap><loc>https://newtech.applicantpro.com/job_site_map.xml</loc></sitemap></sitemapindex>"""
    assert sites_in(xml)[-1] == "learnbaker.isolvedhire.com"
    assert sites_in(xml).count("newtech") == 1


def test_a_dry_run_saves_nothing(session):
    out = step(session, now=NOW, index_text=INDEX, dry_run=True,
               checked=[("newtech", (12, 10, 3), "New Tech Systems")])
    assert out["added"] == 1
    assert session.scalars(select(Company).where(Company.ats == "applicantpro")).first() is None
    assert session.get(ProbeCache, "bl:applicantpro:newtech") is None
