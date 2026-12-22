"""Board-slug lists: slugs normalized, each board checked once for US jobs, only those added."""

import asyncio
import json

import httpx
import pytest
import respx

from app.models import Company, ProbeCache
from app.pipeline import board_lists
from app.pipeline.board_lists import ALL_KNOWN, normalize_slug, parse_lists, parse_storesignal, vet


def test_slugs_are_put_in_our_form():
    assert normalize_slug("icims", "careers-bancorpbank") == "bancorpbank"
    assert normalize_slug("icims", "us-erac") == "us-erac.icims.com"
    assert normalize_slug("workday", "23andme|wd5|23") == "23andme|wd5|23"
    assert normalize_slug("workday", "slr|wd103|robots.txt") is None
    assert normalize_slug("workday", "acme|wd5") is None
    assert normalize_slug("greenhouse", "a|b") is None
    assert normalize_slug("greenhouse", "  stripe/ ") == "stripe"
    assert normalize_slug("lever", "") is None


def test_lists_are_merged_without_duplicates():
    riley = {"greenhouse": ["Stripe", "stripe", "acme"], "icims": ["careers-peraton"]}
    open_ats = {"providers": {"greenhouse": {"live": [["stripe", 50], ["newco", 3]]},
                              "teamtailor": {"live": [["eu-co", 4]]}, "breezy": {"live": [["shop", 2]]}}}
    got = parse_lists(riley, open_ats)
    assert sorted(got) == [("breezy", "shop"), ("greenhouse", "Stripe"), ("greenhouse", "acme"),
                           ("greenhouse", "newco"), ("icims", "peraton")]


def test_all_known_skips_details_but_is_truthy():
    assert "anything" in ALL_KNOWN and bool(ALL_KNOWN)


@respx.mock
def test_vet_counts_us_jobs_from_one_list_request():
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs").mock(return_value=httpx.Response(200, json={
        "jobs": [{"id": 1, "title": "Software Engineer", "absolute_url": "https://x/1", "location": {"name": "Austin, TX"},
                  "updated_at": "2026-11-01T00:00:00Z"},
                 {"id": 3, "title": "Engineer", "absolute_url": "https://x/3", "location": {"name": "Dallas, TX"},
                  "updated_at": "2026-11-01T00:00:00Z"},
                 {"id": 2, "title": "Engineer", "absolute_url": "https://x/2", "location": {"name": "Berlin, Germany"},
                  "updated_at": "2026-11-01T00:00:00Z"}]}))
    detail = respx.get(url__regex=r"https://boards-api.greenhouse.io/v1/boards/acme/jobs/\d+").mock(
        return_value=httpx.Response(500))

    async def run():
        async with httpx.AsyncClient() as client:
            return await vet(client, "greenhouse", "acme")

    # only clearly IT titles count: a bare "Engineer" (a hotel's maintenance engineer) doesn't add an employer
    assert asyncio.run(run()) == (3, 2, 1)
    assert not detail.called


@respx.mock
def test_vet_workday_takes_one_list_call_and_ignores_location_counts():
    respx.post("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs").mock(
        return_value=httpx.Response(200, json={"total": 3, "jobPostings": [
            {"title": "A", "externalPath": "/job/a", "locationsText": "3 Locations"},
            {"title": "B", "externalPath": "/job/b", "locationsText": "Toronto, Ontario, Canada"},
            {"title": "C", "externalPath": "/job/c", "locationsText": "Chicago, IL"}]}))

    async def run():
        async with httpx.AsyncClient() as client:
            return await vet(client, "workday", "acme|wd5|External")

    assert asyncio.run(run()) == (2, 1, 0)


@respx.mock
def test_vet_returns_none_for_a_dead_board():
    respx.get("https://api.lever.co/v0/postings/gone").mock(return_value=httpx.Response(404))

    async def run():
        async with httpx.AsyncClient() as client:
            return await vet(client, "lever", "gone")

    assert asyncio.run(run()) is None


def test_only_boards_with_us_jobs_are_added_and_verdicts_are_kept(session, monkeypatch):
    session.add(Company(name="Tracked", ats="greenhouse", slug="tracked"))
    session.commit()
    candidates = [("greenhouse", "tracked"), ("greenhouse", "usco"), ("greenhouse", "euco"), ("lever", "dead")]
    checked = []

    async def fake_lists(client):
        return candidates

    async def fake_vet(client, ats, slug):
        checked.append(slug)
        return {"usco": (5, 2), "euco": (4, 0), "dead": None}[slug]

    monkeypatch.setattr(board_lists, "fetch_lists", fake_lists)
    monkeypatch.setattr(board_lists, "vet", fake_vet)

    async def run(**kw):
        async with httpx.AsyncClient() as client:
            return await board_lists.from_board_lists(client, **kw)

    assert asyncio.run(run(dry_run=True)) == 1
    assert sorted(checked) == ["dead", "euco", "usco"]  # the tracked board isn't checked
    assert session.query(Company).count() == 1  # a dry run adds nothing
    found = {p.company_key: p.found for p in session.query(ProbeCache)}
    assert found == {"bl:greenhouse:usco": "us:2", "bl:greenhouse:euco": "no", "bl:lever:dead": "no"}

    checked.clear()
    assert asyncio.run(run()) == 1  # the dry run's verdicts stand: nothing is checked again
    assert checked == []
    session.expire_all()
    assert sorted(c.slug for c in session.query(Company)) == ["tracked", "usco"]


def test_max_add_adds_the_biggest_boards_first_and_leaves_the_rest_for_later(session, monkeypatch):
    checked = []

    async def fake_lists(client):
        return [("greenhouse", "small"), ("lever", "big"), ("ashby", "mid")]

    async def fake_vet(client, ats, slug):
        checked.append(slug)
        return {"small": (3, 1), "big": (90, 40), "mid": (10, 7)}[slug]

    monkeypatch.setattr(board_lists, "fetch_lists", fake_lists)
    monkeypatch.setattr(board_lists, "vet", fake_vet)

    async def run(**kw):
        async with httpx.AsyncClient() as client:
            return await board_lists.from_board_lists(client, **kw)

    assert asyncio.run(run(max_add=1)) == 1
    assert [c.slug for c in session.query(Company)] == ["big"]
    assert asyncio.run(run(max_add=1)) == 1  # the next batch comes from the saved verdicts
    session.expire_all()
    assert sorted(c.slug for c in session.query(Company)) == ["big", "mid"]
    assert sorted(checked) == ["big", "mid", "small"]  # each board was checked once
    assert asyncio.run(run(max_add=5)) == 1
    session.expire_all()
    assert session.query(Company).count() == 3


def test_it_only_adds_boards_with_us_it_jobs_most_first_and_rechecks_old_verdicts(session, monkeypatch):
    """2026-11-30: the feed is for IT job seekers, so a board of store jobs isn't worth its polls."""
    from datetime import datetime, timezone

    session.add(ProbeCache(company_key="bl:lever:oldus", probed_at=datetime.now(timezone.utc), found="us:9"))
    session.commit()
    checked = []

    async def fake_lists(client):
        return [("greenhouse", "stores"), ("lever", "devshop"), ("ashby", "aico"), ("lever", "oldus")]

    async def fake_vet(client, ats, slug):
        checked.append(slug)
        return {"stores": (300, 300, 0), "devshop": (10, 8, 3), "aico": (20, 15, 12), "oldus": (9, 9, 1)}[slug]

    monkeypatch.setattr(board_lists, "fetch_lists", fake_lists)
    monkeypatch.setattr(board_lists, "vet", fake_vet)

    async def run(**kw):
        async with httpx.AsyncClient() as client:
            return await board_lists.from_board_lists(client, it_only=True, **kw)

    assert asyncio.run(run(max_add=1)) == 1
    assert sorted(checked) == ["aico", "devshop", "oldus", "stores"]  # "us:9" had no IT count: checked again
    assert [c.slug for c in session.query(Company)] == ["aico"]
    found = {p.company_key: p.found for p in session.query(ProbeCache)}
    assert found["bl:greenhouse:stores"] == "us:300 it:0" and found["bl:ashby:aico"] == "us:15 it:12"
    checked.clear()
    assert asyncio.run(run()) == 2  # the next ones come from the saved verdicts; the store board never
    assert checked == []
    session.expire_all()
    assert sorted(c.slug for c in session.query(Company)) == ["aico", "devshop", "oldus"]


def test_parse_storesignal_csv():
    text = chr(10).join([
        "ats,slug,company_name,open_jobs,board_url,api_url",
        "greenhouse,acme,Acme Robotics,12,https://boards.greenhouse.io/acme,x",
        "workable,foo,Foo,3,https://apply.workable.com/foo,x",  # Workable: not checked here
        "lever,bad|slug,Bad,1,x,x",
    ])
    assert parse_storesignal(text) == [("greenhouse", "acme", "Acme Robotics")]


@respx.mock
def test_common_crawl_boards_are_checked_not_added_blind(session, monkeypatch):
    """2026-12-05: Common Crawl's board links go through the same US IT check as the lists."""
    from app.pipeline import bulk_discovery

    session.add(Company(name="Tracked", ats="greenhouse", slug="tracked"))
    session.commit()
    respx.get("https://index.commoncrawl.org/collinfo.json").mock(
        return_value=httpx.Response(200, json=[{"id": "CC-MAIN-2026-47"}]))
    respx.get(url__regex=r".*showNumPages=true").mock(return_value=httpx.Response(200, json={"pages": 1}))
    lines = [json.dumps({"url": u}) for u in (
        "https://jobs.ashbyhq.com/aico/123", "https://jobs.ashbyhq.com/aico/456", "https://jobs.ashbyhq.com/stores",
        "https://boards.greenhouse.io/tracked/jobs/1", "https://acme.jibeapply.com/jobs/1")]
    respx.get(url__regex=r".*&page=0").mock(return_value=httpx.Response(200, text=chr(10).join(lines)))
    checked = []

    async def fake_vet(client, ats, slug):
        checked.append((ats, slug))
        return {"aico": (5, 5, 3), "stores": (90, 90, 0)}[slug]

    monkeypatch.setattr(board_lists, "vet", fake_vet)

    async def run():
        async with httpx.AsyncClient() as client:
            return await bulk_discovery.from_commoncrawl(client, 1, ["jobs.ashbyhq.com/*"], it_only=True)

    assert asyncio.run(run()) == 1
    assert sorted(checked) == [("ashby", "aico"), ("ashby", "stores")]  # each board once; tracked and Jibe never
    session.expire_all()
    assert sorted(c.slug for c in session.query(Company)) == ["aico", "tracked"]


def test_vet_judges_a_list_with_no_places_by_its_titles(monkeypatch):
    """Avature's search pages carry no places (they're on the job pages a check never reads): St. Jude's 219 jobs
    read "0 in the US" (2026-12-11)."""
    from types import SimpleNamespace

    from app import sources

    class NoPlaces:
        async def fetch(self, client, slug, **kw):
            return [SimpleNamespace(locations=[], remote=False, title=t)
                    for t in ("Software Engineer", "Registered Nurse")]

    monkeypatch.setitem(sources.ADAPTERS, "avature", NoPlaces())
    assert asyncio.run(vet(None, "avature", "talent.example.org/careers")) == (2, 2, 1)


def test_refresh_step_runs_once_a_night_without_workday(session, monkeypatch):
    from datetime import datetime, timezone

    calls = []

    async def fake(client, **kw):
        calls.append(kw)
        return 7

    monkeypatch.setattr(board_lists, "from_board_lists", fake)
    day = datetime(2026, 12, 12, 15, tzinfo=timezone.utc)  # 10 AM Eastern: not the night window
    assert board_lists.refresh_step(session, now=day) == "not in the night window"
    night = datetime(2026, 12, 12, 7, tzinfo=timezone.utc)
    assert board_lists.refresh_step(session, now=night) == {"added": 7}
    assert board_lists.refresh_step(session, now=night.replace(hour=8)) == "done today"
    assert len(calls) == 1
    kw = calls[0]
    assert "workday" not in kw["only"] and "smartrecruiters" in kw["only"]
    assert kw["it_only"] and kw["limit"] == board_lists.REFRESH_CHECKS and kw["max_add"] == board_lists.REFRESH_MAX_ADD
    assert session.get(ProbeCache, "boardlists:2026-12-12").found == "added:7"


def test_test_and_sandbox_boards_are_never_added():
    from app.pipeline.board_lists import is_test_board
    assert is_test_board("smartrecruiters", "RhaegalSandbox", "Rhaegal - Arago Sandbox")
    assert is_test_board("rippling", "dunder-mifflin2b318e3b-60f0-4d80-98c0-8f70fa8cccf6")
    assert is_test_board("gem", "vercel-ats-sandbox")
    assert is_test_board("greenhouse", "acme-test")
    assert not is_test_board("bamboohr", "altiustestprep1")
    assert not is_test_board("greenhouse", "testrail")
    assert not is_test_board("rippling", "latentai-careers")
    assert not is_test_board("paylocity", "c1f736ba-2df6-4f47-95f4-117e45c82e0d")
    assert not is_test_board("ukg", "recruiting.ultipro.com/ACA1001/41d54527-f11d-4be9-8896-86dc27e2f71c")


@pytest.mark.asyncio
async def test_a_place_less_list_counts_as_us_only_on_avature(monkeypatch):
    """Bull's French SuccessFactors site listed no places in a check and went in on its titles alone
    (2026-12-13); only Avature's place-less search pages are judged by title, and never European-tagged ones."""
    from app.sources.base import NormalizedJob
    jobs = [NormalizedJob(external_id="1", title="Machine Learning Engineer", url="https://x/1", locations=[]),
            NormalizedJob(external_id="2", title="Ingénieur DevOps (F/H)", url="https://x/2", locations=[]),
            NormalizedJob(external_id="3", title="Software Developer (all genders)", url="https://x/3", locations=[])]

    class Fake:
        async def fetch(self, *a, **k):
            return jobs
    from app.sources import ADAPTERS
    monkeypatch.setitem(ADAPTERS, "successfactors", Fake())
    monkeypatch.setitem(ADAPTERS, "avature", Fake())
    async with httpx.AsyncClient() as client:
        assert await board_lists.vet(client, "successfactors", "jobs.bull.com") == (3, 0, 0)
        assert await board_lists.vet(client, "avature", "x.avature.net/careers") == (3, 1, 1)
