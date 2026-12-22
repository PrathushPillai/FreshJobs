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
    monkeypatch.setattr(greenhouse, "_pace", {"ok": 0})


@pytest.mark.asyncio
@respx.mock
async def test_greenhouse_429_slows_the_pace_retries_once_and_pauses_every_request(fresh_pause, monkeypatch):
    monkeypatch.setattr(greenhouse, "PAUSE_AFTER_429", 0.0)  # the pause itself is checked below, not waited for
    route = respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs")
    route.side_effect = [httpx.Response(429), httpx.Response(200, json={"jobs": []})]
    async with httpx.AsyncClient() as client:
        assert await greenhouse.GreenhouseAdapter().fetch(client, "acme", known_ids={"1"}) == []  # retried, saved
        assert route.call_count == 2
        assert greenhouse._PAUSE.seconds == greenhouse.MIN_SPACING_AFTER_429
        route.side_effect = [httpx.Response(429), httpx.Response(429)]
        with pytest.raises(httpx.HTTPStatusError):  # refused twice: this board fails this poll
            await greenhouse.GreenhouseAdapter().fetch(client, "acme", known_ids={"1"})
        assert greenhouse._PAUSE.seconds == pytest.approx(greenhouse.MIN_SPACING_AFTER_429 * greenhouse.SLOWER_FACTOR ** 2)
    monkeypatch.setattr(greenhouse, "PAUSE_AFTER_429", 20.0)
    greenhouse._slower()
    assert greenhouse._PAUSE._paused_until > time.monotonic() + 15  # the whole lane waits


def test_greenhouse_pace_relaxes_after_a_run_of_successes(fresh_pause, monkeypatch):
    monkeypatch.setattr(greenhouse, "RELAX_AFTER", 3)
    greenhouse._PAUSE.seconds = 0.1
    for _ in range(3):
        greenhouse._faster()
    assert greenhouse._PAUSE.seconds == pytest.approx(0.09)
    greenhouse._PAUSE.seconds = greenhouse.FLOOR_SPACING
    for _ in range(3):
        greenhouse._faster()
    assert greenhouse._PAUSE.seconds == greenhouse.FLOOR_SPACING  # never faster than the floor


@pytest.mark.asyncio
@respx.mock
async def test_workable_429_is_not_retried_and_slows_the_whole_lane(monkeypatch):
    """2026-11-30: a 429 was retried three times at once, outside the spacing, so Workable kept the server's
    address throttled for days. Now one refusal sends one request and slows every later request in the lane."""
    from app.sources.workable import WorkableAdapter as W

    monkeypatch.setattr(W, "_spacer", http_util.Spacer(0.0))
    monkeypatch.setattr(W, "_pace", {"seconds": W.REQUEST_SPACING, "ok": 0})
    route = respx.get("https://apply.workable.com/api/v1/widget/accounts/acme")
    route.mock(return_value=httpx.Response(429, headers={"Retry-After": "0"}))
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.HTTPStatusError):
            await W().fetch(client, "acme")
    assert route.call_count == 1  # not retried
    assert W._spacer._paused_until > time.monotonic() + 30  # a short pause, Retry-After: 0 or not
    assert W._spacer.seconds == W.SLOWER_SPACING  # then a slower pace


@pytest.mark.asyncio
@respx.mock
async def test_workable_pace_slows_with_each_refusal_and_relaxes_after_a_run_of_successes(monkeypatch):
    from app.sources.workable import WorkableAdapter as W

    monkeypatch.setattr(W, "_spacer", http_util.Spacer(0.0))
    monkeypatch.setattr(W, "_pace", {"seconds": W.REQUEST_SPACING, "ok": 0})
    monkeypatch.setattr(W, "RELAX_AFTER", 3)
    route = respx.get("https://apply.workable.com/api/v1/widget/accounts/acme")

    def skip_waits():
        W._spacer._paused_until = 0.0
        W._spacer.seconds = 0.0

    async with httpx.AsyncClient() as client:
        route.mock(return_value=httpx.Response(429))
        for expected in (6.0, 9.0, 13.5, 20.25, 30.375, 45.5625, 60.0, 60.0):  # up to MAX_SPACING
            skip_waits()
            with pytest.raises(httpx.HTTPStatusError):
                await W().fetch(client, "acme")
            assert W._pace["seconds"] == expected and W._spacer.seconds == expected
        route.mock(return_value=httpx.Response(200, json={"jobs": []}))
        for _ in range(3):
            skip_waits()
            await W().fetch(client, "acme")
    assert W._pace["seconds"] == 48.0 and W._spacer.seconds == 48.0  # three in a row: 20% faster


@pytest.mark.asyncio
@respx.mock
async def test_workable_pace_relaxes_after_fifteen_minutes_of_successes(monkeypatch):
    from app.sources.workable import WorkableAdapter as W

    monkeypatch.setattr(W, "_spacer", http_util.Spacer(0.0))
    monkeypatch.setattr(W, "_pace", {"seconds": 60.0, "ok": 0})
    respx.get("https://apply.workable.com/api/v1/widget/accounts/acme").mock(
        return_value=httpx.Response(200, json={"jobs": []}))
    async with httpx.AsyncClient() as client:
        for _ in range(14):
            W._spacer.seconds = 0.0
            await W().fetch(client, "acme")
        assert W._pace["seconds"] == 60.0  # 14 minutes of successes at one a minute
        W._spacer.seconds = 0.0
        await W().fetch(client, "acme")
    assert W._pace["seconds"] == 48.0  # the 15th: a step faster, not after 100


@pytest.mark.asyncio
async def test_spacer_pause_set_while_waiting_holds_the_waiting_request():
    """2026-12-02: a request already waiting in the spacer went out despite a pause set meanwhile."""
    import asyncio

    spacer = http_util.Spacer(0.05)
    sent = []

    async def one(name):
        await spacer.wait()
        sent.append((name, time.monotonic()))
        if name == "first":  # the refusal comes back while "second" is already waiting its turn
            await asyncio.sleep(0.01)
            spacer.pause(0.3)

    t = time.monotonic()
    await asyncio.gather(one("first"), one("second"))
    assert sent[1][1] - t >= 0.3
