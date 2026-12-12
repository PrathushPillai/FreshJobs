"""respx-mocked tests for the Comeet careers-API adapter.

Fixtures are trimmed-down copies of Nimble's real positions list (captured 2026-12-12).
"""

import asyncio
import time
from datetime import datetime, timezone

import httpx
import pytest
import respx

from app.pipeline import detect as detect_mod
from app.pipeline.board_lists import SUPPORTED, vet
from app.pipeline.filters import is_us_location
from app.sources import ADAPTERS, comeet, http_util
from app.sources.comeet import ComeetAdapter

UID = "09.00F"
TOKEN = "90F365A5187121E2D4B121E1B2D90F365A365A"
SLUG = f"{UID}|{TOKEN}"
LIST = f"https://www.comeet.co/careers-api/2.0/company/{UID}/positions"
ROBOTS = "https://www.comeet.com/robots.txt"
ROBOTS_TXT = "User-agent: *\nDisallow: /wp-admin/\nDisallow: *?s=*\nAllow: /wp-admin/admin-ajax.php\n"


def position(uid: str, name: str, city: str | None, state: str | None, country: str, workplace: str,
             loc_name: str | None = None, details: bool = False, **extra) -> dict:
    p = {
        "uid": uid,
        "name": name,
        "department": "R&D",
        "email": f"nimbleway.{uid}@comeetapply.com",
        "location": {"name": loc_name or city, "country": country, "city": city, "state": state,
                     "is_remote": workplace != "On-site", "location_uid": "EE.605"},
        "url_comeet_hosted_page": f"https://www.comeet.com/jobs/nimbleway/{UID}/x/{uid}",
        "url_active_page": f"https://www.nimbleway.com/open-position?uid={uid}",
        "employment_type": "Full-time",
        "experience_level": "Senior",
        "time_updated": "2026-12-12T15:19:29Z",
        "company_name": "NimbleWay",
        "workplace_type": workplace,
        "position_url": f"{LIST}/{uid}?token={TOKEN}",
        **extra,
    }
    if details:
        p["details"] = [
            {"name": "Requirements", "value": "<ul><li>Python and Go</li></ul>", "order": 3},
            {"name": "Description", "value": "<p>Build <b>web data</b> agents. We sponsor visas.</p>", "order": 1},
            {"name": "Responsibilities", "value": "<ul><li>Ship integrations</li></ul>", "order": 2},
        ]
    return p


def positions(details: bool = False) -> list[dict]:
    return [
        position("E3.27C", "AI Ecosystem Engineer", "San Francisco", "CA", "US", "On-site", details=details),
        position("37.36F", "Account Executive,  Digital Natives", "New York", "NY", "US", "Remote",
                 loc_name="United States", details=details),
        position("A3.27B", "Head of DevOps & Cloud Infrastructure", "Tel Aviv-Yafo", "Tel Aviv District", "IL",
                 "Hybrid", loc_name="Tel Aviv", details=details),
        position("80.076", "Forward Deployed Engineer", "New York", "NY", "US", "Hybrid", details=details),
    ]


@pytest.fixture(autouse=True)
def fresh_robots(monkeypatch):
    monkeypatch.setattr(http_util, "_robots", {})


def mock_api():
    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text=ROBOTS_TXT))

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("token") != TOKEN:
            return httpx.Response(400, json={"status": 400, "message": "Account uid or token are not valid"})
        return httpx.Response(200, json=positions(details=request.url.params.get("details") == "true"))

    return respx.get(LIST).mock(side_effect=answer)


async def run(slug: str = SLUG, **kwargs):
    async with httpx.AsyncClient() as client:
        return await ComeetAdapter().fetch(client, slug, **kwargs)


def test_registered_as_a_fast_complete_board():
    adapter = ADAPTERS["comeet"]
    assert isinstance(adapter, ComeetAdapter)
    assert adapter.complete_feed and adapter.lane == "fast" and adapter.max_concurrency
    assert "comeet" in detect_mod.PLUGIN_SOURCES and "comeet" in SUPPORTED


@pytest.mark.asyncio
@respx.mock
async def test_first_scan_reads_every_position_with_descriptions():
    route = mock_api()
    jobs = await run(first_scan=True)

    assert len(route.calls) == 2  # the list, then the same list with details (every position is new)
    first, second = route.calls
    assert "details" not in first.request.url.params and second.request.url.params["details"] == "true"
    assert all(c.request.headers["user-agent"].startswith("FreshJobsBot/") for c in route.calls)

    by_id = {j.external_id: j for j in jobs}
    assert set(by_id) == {"E3.27C", "37.36F", "A3.27B", "80.076"}

    eng = by_id["E3.27C"]
    assert eng.title == "AI Ecosystem Engineer"
    assert eng.locations == ["San Francisco, CA, United States"]
    assert eng.url == f"https://www.comeet.com/jobs/nimbleway/{UID}/x/E3.27C"
    assert eng.department == "R&D" and eng.company_name == "" and not eng.remote
    # Sections in Comeet's order, as plain text, with their headings (the "Description" one needs none).
    assert eng.description.startswith("Build web data agents. We sponsor visas.")
    assert eng.description.index("Responsibilities") < eng.description.index("Requirements")
    assert "Python and Go" in eng.description and "<" not in eng.description
    # time_updated is bumped often, so a first scan's baseline gets no date from it.
    assert eng.posted_at is None

    ae = by_id["37.36F"]
    assert ae.title == "Account Executive, Digital Natives" and ae.remote
    assert by_id["80.076"].remote is False  # hybrid: location.is_remote is true, but it isn't a remote job

    tlv = by_id["A3.27B"]
    assert tlv.locations == ["Tel Aviv-Yafo, Tel Aviv District, Israel"]

    assert [is_us_location(j.location, j.remote) for j in (eng, ae, tlv, by_id["80.076"])] == [True, True, False, True]


@pytest.mark.asyncio
@respx.mock
async def test_a_poll_with_nothing_new_takes_one_small_request():
    route = mock_api()
    jobs = await run(known_ids={"E3.27C", "37.36F", "A3.27B", "80.076"})
    assert len(route.calls) == 1 and "details" not in route.calls[0].request.url.params
    assert len(jobs) == 4 and all(j.description == "" and j.posted_at is None for j in jobs)


@pytest.mark.asyncio
@respx.mock
async def test_a_new_position_is_described_and_dated():
    route = mock_api()
    jobs = await run(known_ids={"E3.27C", "37.36F", "A3.27B"})
    assert len(route.calls) == 2
    new = next(j for j in jobs if j.external_id == "80.076")
    assert new.posted_at == datetime(2026, 12, 12, 15, 19, 29, tzinfo=timezone.utc)
    assert "Build web data agents" in new.description
    assert next(j for j in jobs if j.external_id == "E3.27C").posted_at is None


@pytest.mark.asyncio
@respx.mock
async def test_wrong_token_is_an_error_and_robots_disallow_stops_reading():
    mock_api()
    with pytest.raises(httpx.HTTPStatusError):
        await run(f"{UID}|{'A' * 38}")

    http_util._robots.clear()
    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text="User-agent: *\nDisallow: /careers-api/\n"))
    with pytest.raises(ValueError, match="robots.txt"):
        await run()


@pytest.mark.asyncio
async def test_a_bad_slug_is_refused_without_a_request():
    with pytest.raises(ValueError, match="uid|token"):
        await run("nimbleway")


@respx.mock
def test_vet_reads_one_list_request():
    route = mock_api()

    async def go():
        async with httpx.AsyncClient() as client:
            return await vet(client, "comeet", SLUG)

    assert asyncio.run(go()) == (4, 3, 2)  # seen, US, US IT (the account executive is not IT)
    assert len(route.calls) == 1


# --- Detection -------------------------------------------------------------------------------------

NIMBLE_PAGE = (
    "<html><body><div class='comeet_empty-state'></div><script>"
    "const url = `https://www.comeet.co/careers-api/2.0/company/09.00F/positions?token="
    "90F365A5187121E2D4B121E1B2D90F365A365A`;</script></body></html>"
)
WIDGET_PAGE = (
    '<script src="https://www.comeet.co/careers-api/api.js"></script><script>window.comeetInit = function() {'
    'COMEET.init({"token": "1A2B3C4D5E6F70811A2B3C4D5E6F7081", "company-uid": "4E.00A", "color": "278fe6"});};'
    "</script>"
)
HOSTED_PAGE = ('<script>var COMPANY_DATA = {"careers_website_group_positions_by": 1, "company_uid": "09.00F", '
               '"token": "90F365A5187121E2D4B121E1B2D90F365A365A", "slug": "nimbleway"};</script>'
               '<a href="https://www.comeet.com/jobs/nimbleway/09.00F/x/37.36F">Apply</a>')


def test_detects_the_careers_api_url():
    url = f"https://www.comeet.co/careers-api/2.0/company/09.00f/positions?token={TOKEN.lower()}&details=true"
    assert comeet.detect(url) == SLUG
    assert detect_mod.detect_board(url) == ("comeet", SLUG)
    assert comeet.detect("https://www.comeet.com/jobs/nimbleway/09.00F") is None  # no token in a hosted page URL
    assert comeet.detect("https://www.comeet.co/careers-api/2.0/company/09.00F/positions") is None


def test_finds_the_board_on_careers_pages():
    assert comeet.PAGE_MARKER.search(NIMBLE_PAGE)
    assert comeet.slug_from_page("https://www.nimbleway.com/careers", NIMBLE_PAGE) == SLUG
    assert comeet.PAGE_MARKER.search(WIDGET_PAGE)
    assert comeet.slug_from_page("https://x.com/careers", WIDGET_PAGE) == "4E.00A|1A2B3C4D5E6F70811A2B3C4D5E6F7081"
    assert comeet.PAGE_MARKER.search(HOSTED_PAGE)
    assert comeet.slug_from_page("https://www.comeet.com/jobs/nimbleway/09.00F", HOSTED_PAGE) == SLUG
    assert detect_mod.detect_in_html(NIMBLE_PAGE, "https://www.nimbleway.com/careers") == ("comeet", SLUG)
    assert comeet.slug_from_page("https://x.com", "<a href='https://www.comeet.com/jobs/acme/11.22A'>Jobs</a>") is None


def test_page_patterns_stay_linear_on_long_runs():
    run_of_chars = "a9" * 150_000
    page = f"<p>{run_of_chars}</p>comeet.co/careers-api/2.0/company/09.00F/positions{run_of_chars}"
    start = time.perf_counter()
    comeet.PAGE_MARKER.search(run_of_chars)
    comeet.slug_from_page("https://x.com", page)
    comeet.slug_from_page("https://x.com", "token" * 60_000 + "company_uid" * 30_000)
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize("loc, place, us", [
    ({"name": "New York", "city": "New York", "state": "NY", "country": "US"}, "New York, NY, United States", True),
    # only a label, no city or country (VAST Data, Reco)
    ({"name": "Florida", "city": None, "state": None, "country": ""}, "Florida", True),
    ({"name": "Philadelphia, Pennsylvania", "country": ""}, "Philadelphia, Pennsylvania", True),
    ({"name": "East, US", "city": None, "country": ""}, "East, US", True),
    ({"name": "Montreal, Canada", "city": None, "country": "CA"}, "Montreal, Canada", False),
    ({"name": "Toronto", "city": "Toronto", "state": None, "country": "CA"}, "Toronto, Canada", False),
    # VAST Data's garbled city: the state still places it
    ({"name": "California", "city": "בשךןכםרמןש", "state": "CA", "country": "US"}, "California, United States", True),
    # a country code that is also a US state's
    ({"name": "Chisinau", "city": "Chisinau", "state": None, "country": "MD"}, "Chisinau, Moldova", False),
    ({"name": "Tbilisi", "city": "Tbilisi", "country": "GE"}, "Tbilisi, GE", False),
    ({"name": "United States", "city": None, "state": None, "country": "US"}, "United States", True),
])
def test_places(loc, place, us):
    assert comeet._place(loc) == place
    assert is_us_location(place, False) is us
