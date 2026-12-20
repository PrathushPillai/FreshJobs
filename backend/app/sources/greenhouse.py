"""Greenhouse job boards (boards.greenhouse.io/{slug}).

The list with `content=true` includes every description, which is ~12x the size of the plain list
(5.8 MB vs 0.5 MB for Stripe). So a board's first scan makes that one big request, and later polls
fetch the plain list plus one detail request per job not seen before.
"""

import asyncio
import html
from collections.abc import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso

API = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
DETAIL_CONCURRENCY = 4

# Greenhouse rate-limits by volume (2026-11-23, from 16:00 UTC: ~13,000 HTTP 429s an hour and ~3,900 of 6,000
# boards refused, while a single request from the server still got 200). We kept sending 25 at a time through every
# refusal. Now a 429 pauses every Greenhouse request in the lane for PAUSE_AFTER_429 seconds, then requests go out
# one at a time GENTLE_SPACING apart until GENTLE_SUCCESSES in a row succeed (as Workday does, sources/workday.py).
# A steady pace instead of bursts (2026-12-06): with the pause above, Greenhouse still refused us in ~21 bursts
# an hour (8-23 boards each, ~275 failed board checks an hour), so every Greenhouse request in the fast lane sat
# stalled ~28 minutes of every hour and fast polls ran into their deadline. Now requests go out `_pace` seconds
# apart: a 429 makes the pace SLOWER_FACTOR slower (at least MIN_SPACING_AFTER_429) after a PAUSE_AFTER_429 and
# the refused request is tried once more; RELAX_AFTER successes in a row make it RELAX_FACTOR faster, down to
# FLOOR_SPACING. The pace settles just under the rate Greenhouse accepts (as Workable's does, sources/workable.py).
PAUSE_AFTER_429 = 20.0
START_SPACING = 0.05  # ~20 requests a second: every fast-lane board each 5 minutes, if Greenhouse allows it
FLOOR_SPACING = 0.02
MIN_SPACING_AFTER_429 = 0.05
SLOWER_FACTOR = 1.5
MAX_SPACING = 2.0
RELAX_AFTER = 300
RELAX_FACTOR = 0.9
_PAUSE = http_util.Spacer(START_SPACING)
_pace = {"ok": 0}


def _slower() -> None:
    _PAUSE.seconds = min(MAX_SPACING, max(MIN_SPACING_AFTER_429, _PAUSE.seconds * SLOWER_FACTOR))
    _pace["ok"] = 0
    _PAUSE.pause(PAUSE_AFTER_429)


def _faster() -> None:
    _pace["ok"] += 1
    if _pace["ok"] >= RELAX_AFTER and _PAUSE.seconds > FLOOR_SPACING:
        _PAUSE.seconds = max(FLOOR_SPACING, _PAUSE.seconds * RELAX_FACTOR)
        _pace["ok"] = 0


async def _get(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    """A Greenhouse request at the lane's pace: a 429 slows the pace, pauses every request, and is tried once more."""
    for attempt in range(2):
        await _PAUSE.wait()
        resp = await client.get(url, **kwargs)
        if resp.status_code != 429:
            if resp.status_code < 400:
                _faster()
            return resp
        _slower()
    return resp


_PERIOD_WORDS = (("hour", "hour"), ("daily", "day"), ("week", "week"), ("month", "month"), ("annual", "year"),
                 ("year", "year"), ("salary", "year"))


def greenhouse_pay(ranges: list | None) -> dict:
    """Pay from Greenhouse's pay_input_ranges (asked with pay_transparency=true): one range per region or currency,
    "US Base Salary Range", "Germany Annual Base Pay Hiring Range", "Hourly Pay Range". US dollars only: the
    lowest minimum to the highest maximum of the USD ranges, in the period the first one's title names (a year
    when it names none)."""
    usd = [r for r in ranges or [] if (r.get("currency_type") or "USD").upper() == "USD"
           and isinstance(r.get("min_cents"), (int, float)) and r["min_cents"] > 0]
    if not usd:
        return {}
    title = (usd[0].get("title") or "").lower()
    period = next((p for word, p in _PERIOD_WORDS if word in title), "year")
    same = [r for r in usd if next((p for word, p in _PERIOD_WORDS if word in (r.get("title") or "").lower()), "year") == period]
    low = min(r["min_cents"] for r in same) / 100
    high = max((r.get("max_cents") or r["min_cents"]) for r in same) / 100
    if period == "year" and high < 1000:  # an hourly figure under an annual-sounding title
        period = "hour"
    return {"pay_min": low, "pay_max": max(high, low), "pay_period": period, "pay_currency": "USD"}


def _job(j: dict, content: dict | None = None) -> NormalizedJob:
    content = content or j
    # Some boards send "location": {"name": null} (Veracode, Podium, Built: they never loaded until 2026-11-10).
    location = (j.get("location") or {}).get("name") or ""
    departments = content.get("departments") or []
    return NormalizedJob(
        external_id=str(j["id"]),
        title=(j.get("title") or "").strip(),
        url=j.get("absolute_url", ""),
        locations=[location] if location else [],
        remote="remote" in location.lower(),
        # Greenhouse returns the description HTML-escaped, so unescape before stripping tags.
        description=html_to_text(html.unescape(content.get("content") or "")),
        department=(departments[0].get("name") or "") if departments else "",
        posted_at=parse_iso(j.get("first_published") or j.get("updated_at")),
        valid_through=parse_deadline(j.get("application_deadline")),
        **greenhouse_pay(content.get("pay_input_ranges")),
    )


class GreenhouseAdapter(Adapter):
    ats = "greenhouse"
    # 10 at once made a pass over ~2,700 boards take ~30 min (2026-11); 25 drew rate limits once there were ~6,000
    # boards (2026-11-23). A pass over 6,000 at 12 is a couple of minutes.
    # 20 (was 12, 2026-12-19): no 429 in three days and the fast worker ~98% idle, while 809 Greenhouse boards waited
    # 30+ minutes; the pace above still slows down on the first refusal.
    max_concurrency = 20
    # Greenhouse accepts ~10 requests a second, so a 5-minute fast poll can't reach all ~6,200 boards: on
    # 2026-12-11 3,821 waited over 15 minutes (mean 11.6, other platforms ~4). Boards that posted today stay at
    # every poll, this week every 10 minutes, quiet ones every 20 (poller.QUIET_FACTORS).
    paced_by_activity = True
    # Quiet boards every 30 minutes, not 20 (2026-12-20): with the fast lane's saving as the limit, ~3,100 of
    # ~6,250 boards still waited past 20 minutes each poll; boards that posted this week keep their pace.
    quiet_factor = 6

    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(), **_
    ) -> list[NormalizedJob]:
        if not known_ids:  # first scan: one request with every description
            resp = await _get(client, API.format(slug=slug), params={"content": "true", "pay_transparency": "true"})
            resp.raise_for_status()
            return [_job(j) for j in resp.json().get("jobs", [])]

        resp = await _get(client, API.format(slug=slug))
        resp.raise_for_status()
        listed = resp.json().get("jobs", [])
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def build(j: dict) -> NormalizedJob | None:
            if str(j["id"]) in known_ids:
                return _job(j, {})
            async with sem:
                try:
                    r = await _get(client, f"{API.format(slug=slug)}/{j['id']}", params={"pay_transparency": "true"})
                    r.raise_for_status()
                except httpx.HTTPError:
                    return None  # taken down since the list call, or transient: it's still new next poll
            return _job(j, r.json())

        return [job for job in await asyncio.gather(*(build(j) for j in listed)) if job is not None]
