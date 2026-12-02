"""Guards for two failures found on the live server on 2026-11-23.

- A page pattern that retried from every position of a long run of letters and digits (Zoho's PAGE_MARKER on
  wmu.com's 224,591-character run) froze the discovery worker on every hourly run.
- Greenhouse rate-limited us by volume, and we kept sending 25 requests at a time through every refusal.
- (2026-11-30) Workable throttled the server for days while each 429 was retried at once.
"""

import time

import httpx
import pytest
import respx

from app.pipeline.detect import detect_in_html, plugins
from app.sources import greenhouse, http_util

LONG_RUN = "<html><body><img src=\"data:image/png;base64," + "aB3-" * 75_000 + "\"></body></html>"


def test_every_page_marker_is_fast_on_a_long_run_of_letters_and_digits():
    for mod in plugins():
        marker = getattr(mod, "PAGE_MARKER", None)
        if marker is None:
            continue
        t = time.monotonic()
        marker.search(LONG_RUN)
        assert time.monotonic() - t < 0.5, mod.__name__


def test_detect_in_html_is_fast_on_a_long_run_of_letters_and_digits():
    t = time.monotonic()
    assert detect_in_html(LONG_RUN, "https://wmu.com/") is None
    assert time.monotonic() - t < 2


def test_zoho_marker_still_finds_a_portal():
    from app.sources import zoho

    assert zoho.PAGE_MARKER.search('<a href="https://acme-staffing.zohorecruit.com/jobs/Careers">Jobs</a>')
    assert zoho.PAGE_MARKER.search('<script src="https://static.zohocdn.com/recruit/embed.js"></script>')


@pytest.fixture
def fresh_pause(monkeypatch):
    monkeypatch.setattr(greenhouse, "_PAUSE", http_util.Spacer(0.0))
    monkeypatch.setattr(greenhouse, "_gentle", {"left": 0})


@pytest.mark.asyncio
@respx.mock
async def test_greenhouse_429_pauses_every_request_then_comes_back_gently(fresh_pause, monkeypatch):
    monkeypatch.setattr(greenhouse, "GENTLE_SUCCESSES", 2)
    route = respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs")
    route.mock(return_value=httpx.Response(429))
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.HTTPStatusError):
            await greenhouse.GreenhouseAdapter().fetch(client, "acme", known_ids={"1"})
        assert greenhouse._PAUSE._paused_until > time.monotonic() + 30  # the whole lane waits
        assert greenhouse._PAUSE.seconds == greenhouse.GENTLE_SPACING
        greenhouse._PAUSE._paused_until = 0.0  # skip the wait in the test
        greenhouse._PAUSE.seconds = 0.0  # and the spacing; the counter is what's checked below
        route.mock(return_value=httpx.Response(200, json={"jobs": []}))
        await greenhouse.GreenhouseAdapter().fetch(client, "acme", known_ids={"1"})
        assert greenhouse._gentle["left"] == 1
        await greenhouse.GreenhouseAdapter().fetch(client, "acme", known_ids={"1"})
    assert greenhouse._gentle["left"] == 0 and greenhouse._PAUSE.seconds == 0.0


@pytest.mark.asyncio
@respx.mock
async def test_workable_429_is_not_retried_and_pauses_every_request(monkeypatch):
    """2026-11-30: a 429 was retried three times at once, outside the spacing, so Workable kept the server's
    address throttled for days. Now one refusal sends one request, pauses the lane, then comes back gently."""
    from app.sources.workable import WorkableAdapter

    monkeypatch.setattr(WorkableAdapter, "_spacer", http_util.Spacer(0.0))
    monkeypatch.setattr(WorkableAdapter, "_gentle", {"left": 0})
    monkeypatch.setattr(WorkableAdapter, "GENTLE_SUCCESSES", 2)
    monkeypatch.setattr(WorkableAdapter, "_pace", {"seconds": WorkableAdapter.REQUEST_SPACING, "ok": 0})
    route = respx.get("https://apply.workable.com/api/v1/widget/accounts/acme")
    route.mock(return_value=httpx.Response(429, headers={"Retry-After": "0"}))
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.HTTPStatusError):
            await WorkableAdapter().fetch(client, "acme")
        assert route.call_count == 1  # not retried
        spacer = WorkableAdapter._spacer
        assert spacer._paused_until > time.monotonic() + 200  # the whole lane waits, Retry-After: 0 or not
        assert spacer.seconds == WorkableAdapter.GENTLE_SPACING
        spacer._paused_until = 0.0  # skip the wait in the test
        spacer.seconds = 0.0
        route.mock(return_value=httpx.Response(200, json={"jobs": []}))
        await WorkableAdapter().fetch(client, "acme")
        assert WorkableAdapter._gentle["left"] == 1
        await WorkableAdapter().fetch(client, "acme")
    # back to a slower pace than before the refusal, not straight to REQUEST_SPACING
    assert WorkableAdapter._gentle["left"] == 0 and spacer.seconds == WorkableAdapter.SLOWER_SPACING


@pytest.mark.asyncio
@respx.mock
async def test_workable_pace_slows_with_each_refusal_and_relaxes_after_a_long_run_of_successes(monkeypatch):
    from app.sources.workable import WorkableAdapter as W

    monkeypatch.setattr(W, "_spacer", http_util.Spacer(0.0))
    monkeypatch.setattr(W, "_gentle", {"left": 0})
    monkeypatch.setattr(W, "_pace", {"seconds": W.REQUEST_SPACING, "ok": 0})
    monkeypatch.setattr(W, "GENTLE_SUCCESSES", 1)
    monkeypatch.setattr(W, "RELAX_AFTER", 3)
    route = respx.get("https://apply.workable.com/api/v1/widget/accounts/acme")
    async with httpx.AsyncClient() as client:
        for expected in (6.0, 9.0, 13.5, 15.0, 15.0):  # each refusal slows the pace, up to MAX_SPACING
            route.mock(return_value=httpx.Response(429))
            W._spacer._paused_until = 0.0
            W._spacer.seconds = 0.0
            with pytest.raises(httpx.HTTPStatusError):
                await W().fetch(client, "acme")
            assert W._pace["seconds"] == expected
        route.mock(return_value=httpx.Response(200, json={"jobs": []}))
        W._spacer._paused_until = 0.0
        W._spacer.seconds = 0.0
        await W().fetch(client, "acme")  # ends the gentle restart at the learned pace
        assert W._spacer.seconds == 15.0
        for _ in range(3):
            W._spacer.seconds = 0.0  # skip the wait in the test
            await W().fetch(client, "acme")
    assert W._pace["seconds"] == 14.5  # three successes in a row: one step back toward REQUEST_SPACING
