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


@pytest.mark.asyncio
@respx.mock
async def test_a_first_word_dot_com_must_name_the_whole_brand():
    """"Upgrade Landscaping, LLC" took upgrade.com, the lender's site, and its Ashby board (2026-12-16)."""
    respx.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
    respx.get(url__regex=r"https://(www\.)?upgrade\.com.*").mock(return_value=httpx.Response(
        200, text=page("Upgrade - personal loans"), headers={"content-type": "text/html"}))
    respx.get(url__regex=r"https://(www\.)?acme\.com.*").mock(return_value=httpx.Response(
        200, text=page("Acme Landscaping - lawns and gardens"), headers={"content-type": "text/html"}))
    respx.get(url__regex=r".*").mock(return_value=httpx.Response(404))
    async with httpx.AsyncClient() as client:
        assert await ad.Finder(client).find_site("Upgrade Landscaping, LLC", startup=False) is None
        r = await ad.Finder(client).find_site("Acme Landscaping, LLC", startup=False)
        assert r is not None and "acme.com" in str(r.url)  # the page names the whole brand: still found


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


@pytest.mark.asyncio
async def test_pass_waits_out_a_locked_database(session, monkeypatch):
    """2026-12-03: one "database is locked" ended both overnight passes. A write now retries."""
    from sqlalchemy.exc import OperationalError

    from app.models import ProbeCache

    monkeypatch.setattr(ad, "startup_domain_names", lambda s, limit, **kw: ["Locked Co"])
    monkeypatch.setattr(ad.asyncio, "sleep", _no_sleep)

    async def no_board(self, name, **kw):
        return None

    monkeypatch.setattr(ad.Finder, "board_for", no_board)
    real = ad.SessionLocal
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:  # the first write (call 1 is the pass's own read)
            raise OperationalError("commit", {}, Exception("database is locked"))
        return real()

    monkeypatch.setattr(ad, "SessionLocal", flaky)
    await ad.startup_domains_pass(5)
    session.expire_all()
    assert session.get(ProbeCache, f"site2:{ad.company_key('Locked Co')}") is not None


async def _no_sleep(*_a, **_k):
    return None


@pytest.mark.asyncio
async def test_pass_skips_a_board_another_pass_just_added(session, monkeypatch):
    """2026-12-03: two passes ran side by side, both found one ADP board, and the second insert ended its pass."""
    from app.models import Company, ProbeCache

    monkeypatch.setattr(ad, "startup_domain_names", lambda s, limit, **kw: ["Twice Co"])
    board = ("adp", "11111111-2222-3333-4444-555555555555")

    async def found(self, name, **kw):
        # the other pass adds it while this one is looking
        with ad.SessionLocal() as s:
            s.add(Company(name="Twice Co", ats=board[0], slug=board[1]))
            s.commit()
        return board

    monkeypatch.setattr(ad.Finder, "board_for", found)
    import app.pipeline.board_lists as bl

    monkeypatch.setattr(bl, "SUPPORTED", ())
    out = await ad.startup_domains_pass(5, marker="site3", com=True, startup=False, only_ats=ad.OPAQUE_SLUG_ATS)
    session.expire_all()
    assert out["added"] == 0
    assert session.get(ProbeCache, f"site3:{ad.company_key('Twice Co')}") is not None


def test_everify_first_look_takes_only_never_looked_employers_of_the_size_asked(session):
    from datetime import datetime, timezone

    from app.models import EVerifyAccount, ProbeCache

    now = datetime.now(timezone.utc)
    accounts = [("Looked Small Co", "looked small", "100 to 499", True), ("New Small Co", "new small", "100 to 499", True),
                ("New Big Co", "new big", "10,000 and over", True), ("Acme Staffing", "acme staffing", "100 to 499", True)]
    for name, key, size, open_ in accounts:
        session.add(EVerifyAccount(first_token=key.split()[0], name_key=key, name=name, open=open_, workforce=size))
    session.add(ProbeCache(company_key=f"site:{ad.company_key('Looked Small Co')}", probed_at=now))
    session.commit()
    assert ad.startup_domain_names(session, 10, marker="site", source="everify", sizes=("100 to 499",)) == ["New Small Co"]


@pytest.mark.asyncio
async def test_first_look_probes_greenhouse_lever_ashby_by_name_and_adds_only_with_us_it_jobs(session, monkeypatch):
    from sqlalchemy import select

    from app.models import Company
    from app.pipeline import board_lists, discovery

    monkeypatch.setattr(ad, "startup_domain_names", lambda s, limit, **kw: ["Small Robotics Co", "Small Bakery Co"])

    async def no_board(self, name, **kw):
        return None

    async def by_name(client, name):
        return ("ashby", "smallrobotics") if "Robotics" in name else ("lever", "smallbakery")

    async def vet(client, ats, slug):
        return (5, 4, 2) if slug == "smallrobotics" else (5, 4, 0)

    monkeypatch.setattr(ad.Finder, "board_for", no_board)
    monkeypatch.setattr(discovery, "find_board", by_name)
    monkeypatch.setattr(board_lists, "vet", vet)
    out = await ad.startup_domains_pass(5, marker="site", source="everify", by_name=True)
    assert out["added"] == 1
    assert [c.slug for c in session.scalars(select(Company))] == ["smallrobotics"]


@pytest.mark.asyncio
async def test_first_look_checks_career_pages_and_adp_boards_for_it_jobs(session, monkeypatch):
    """The E-Verify first look added restaurants and salons through their own career pages and ADP boards, which
    went in unchecked (2026-12-11). Both are now checked for a US IT job like any list board."""
    from sqlalchemy import select

    from app.models import Company
    from app.pipeline import board_lists

    sites = {"Lola Restaurant": ("website", "https://lola.example/jobs/"), "Greens Cleaning": ("adp", "guid-1"),
             "Data Shop": ("website", "https://datashop.example/careers")}
    monkeypatch.setattr(ad, "startup_domain_names", lambda s, limit, **kw: list(sites))

    async def board_for(self, name, **kw):
        return sites[name]

    async def vet(client, ats, slug):
        return (3, 3, 1) if "datashop" in slug else (3, 3, 0)

    monkeypatch.setattr(ad.Finder, "board_for", board_for)
    monkeypatch.setattr(board_lists, "vet", vet)
    out = await ad.startup_domains_pass(5, marker="site", source="everify")
    assert out["added"] == 1
    assert [c.name for c in session.scalars(select(Company))] == ["Data Shop"]
