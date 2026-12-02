"""Startup domains (.ai, .io, ...) in employer discovery (2026-12-02)."""

import httpx
import pytest
import respx

from app.pipeline import autodiscover as ad


def page(title):
    return f"<html><head><title>{title}</title></head><body>hello</body></html>"


def test_strict_name_check_rejects_other_companies_sharing_a_word():
    assert not ad.names_employer(page("Chalk - AI for logistics"), "Chalk Mountain Services of Texas, LLC", strict=True)
    assert not ad.names_employer(page("Endeavor AI"), "Endeavor Health Clinical Operations", strict=True)
    assert not ad.names_employer(page("CAST AI - Kubernetes automation"), "CAST Software, Inc.", strict=True)
    # the loose check (used for .com) still takes them, as before
    assert ad.names_employer(page("Chalk - AI for logistics"), "Chalk Mountain Services of Texas, LLC")


def test_strict_name_check_keeps_the_real_startup():
    assert ad.names_employer(page("Simile AI | simile.ai"), "Simile AI, Inc.", strict=True)
    assert ad.names_employer(page("Heron Power - grid electronics"), "Heron Power Electronics Co.", strict=True)
    assert ad.names_employer(page("Judgment Labs"), "Judgment, Inc", strict=True)


@pytest.mark.asyncio
@respx.mock
async def test_find_site_tries_startup_domains_after_com():
    respx.get(url__regex=r"https://(www\.)?simile\.com.*").mock(return_value=httpx.Response(404))
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    respx.get("https://simile.ai").mock(return_value=httpx.Response(200, text=page("Simile AI"),
                                                                    headers={"content-type": "text/html"}))
    respx.get(url__regex=r".*").mock(return_value=httpx.Response(404))  # every other domain tried
    async with httpx.AsyncClient() as client:
        r = await ad.Finder(client).find_site("Simile AI, Inc.")
        assert r is not None and str(r.url) == "https://simile.ai"
        assert await ad.Finder(client).find_site("Simile AI, Inc.", startup=False) is None


def test_startup_domain_pass_picks_missed_tech_filers_biggest_first(session):
    from datetime import datetime, timezone

    from app.models import Company, H1BRole, H1BSponsor, ProbeCache

    now = datetime.now(timezone.utc)
    for name, key, filings in [("Big Robotics Inc", "big robotics", 9), ("Small Health AI", "small health ai", 3),
                               ("Never Looked Labs", "never looked labs", 50), ("Tracked Co", "tracked co", 40),
                               ("Done Already Inc", "done already", 30), ("Acme Consulting LLC", "acme consulting", 20)]:
        session.add_all([H1BSponsor(name=name, name_key=key, filings=filings),
                         H1BRole(name_key=key, soc_code="15-1252", soc_title="Software Developers", filings=filings)])
    session.add(Company(name="Tracked Co", ats="greenhouse", slug="trackedco"))
    for n in ["Big Robotics Inc", "Small Health AI", "Tracked Co", "Done Already Inc", "Acme Consulting LLC"]:
        session.add(ProbeCache(company_key=f"site:{ad.company_key(n)}", probed_at=now))
    session.add(ProbeCache(company_key=f"site2:{ad.company_key('Done Already Inc')}", probed_at=now))
    session.commit()
    # looked for on .com and not found, not tracked, not yet tried, not a services firm; most filings first
    assert ad.startup_domain_names(session, 10) == ["Big Robotics Inc", "Small Health AI"]


def test_adp_and_paylocity_boards_on_the_employers_own_site_are_accepted():
    """Their ids never name the employer, so before 2026-12-02 every one was thrown away."""
    assert ad.plausible_board(("adp", "e5c1259f-5711-4223-b8df-0930c864a3f1"), "PSM (Hanwha)", "psm.com")
    assert ad.plausible_board(("paylocity", "4a1b2c3d-1111-2222-3333-444455556666"), "Acme Corp", "acme.com")
    # other platforms still need the employer's name in the slug
    assert not ad.plausible_board(("greenhouse", "someoneelse"), "Acme Corp", "acme.com")


def test_opaque_pass_uses_its_own_marker(session):
    from datetime import datetime, timezone

    from app.models import H1BRole, H1BSponsor, ProbeCache

    now = datetime.now(timezone.utc)
    session.add_all([H1BSponsor(name="Mid Size Co", name_key="mid size co", filings=5),
                     H1BRole(name_key="mid size co", soc_code="15-1252", soc_title="Software Developers", filings=5),
                     ProbeCache(company_key=f"site:{ad.company_key('Mid Size Co')}", probed_at=now),
                     ProbeCache(company_key=f"site2:{ad.company_key('Mid Size Co')}", probed_at=now)])
    session.commit()
    assert ad.startup_domain_names(session, 10) == []  # done in the startup-domain pass
    assert ad.startup_domain_names(session, 10, marker="site3") == ["Mid Size Co"]  # not yet in the ADP pass


def test_opaque_pass_can_take_everify_employers_biggest_first(session):
    from datetime import datetime, timezone

    from app.models import EVerifyAccount, ProbeCache

    now = datetime.now(timezone.utc)
    accounts = [("Mid Bank", "mid bank", "500 to 999", True), ("Huge Retailer Inc", "huge retailer", "10,000 and over", True),
                ("Closed Co", "closed co", "10,000 and over", False), ("Tiny Cafe", "tiny cafe", "5 to 9", True),
                ("Never Looked Inc", "never looked", "1,000 to 2,499", True)]
    for name, key, size, open_ in accounts:
        session.add(EVerifyAccount(first_token=key.split()[0], name_key=key, name=name, open=open_, workforce=size))
        if name != "Never Looked Inc":
            session.add(ProbeCache(company_key=f"site:{ad.company_key(name)}", probed_at=now))
    session.commit()
    # open accounts of 100+ people that the .com search already looked for, biggest workforce first
    assert ad.startup_domain_names(session, 10, marker="site3", source="everify") == ["Huge Retailer Inc", "Mid Bank"]
