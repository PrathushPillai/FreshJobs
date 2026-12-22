"""Workable, through the public job-widget API.

slug: the account name in apply.workable.com/{slug}, e.g. "huggingface".

`?details=true` returns every published job with its full description (requirements and benefits
included) in one request, so no per-job calls are needed. Workable rate-limits hard (HTTP 429 after
roughly 100 quick requests from one IP, and a lasting throttle of the address under steady volume), hence the
long poll interval, the spacing and the pause after a 429.
"""


import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_iso


def _place(loc: dict) -> str:
    parts = [loc.get("city"), loc.get("region") or loc.get("state"), loc.get("country")]
    return ", ".join(p for p in parts if p)


class WorkableAdapter(Adapter):
    ats = "workable"
    # New jobs come in within minutes through Workable's own job search (workable_search.py); polling
    # each board, for closings and full listings, every 4 hours keeps under Workable's rate limit.
    min_interval_minutes = 240
    max_concurrency = 2  # thousands of discovered Workable boards at 10 at once got HTTP 429 for most
    # At 2 at a time, ~4,400 boards take hours: in their own lane, so they never hold up the fast boards.
    lane = "bulk"

    # Requests are spaced out instead of sent two at a time as fast as possible: bursts got HTTP 429 for 3,254
    # of the 4,424 boards. One every 3 s is a full pass of ~4,300 boards in about 3.6 h, inside the interval above.
    REQUEST_SPACING = 3.0
    _spacer = http_util.Spacer(REQUEST_SPACING)
    # Workable throttles the server's address by volume (2026-11-28 to 11-30: 3,960 of 4,278 boards refused with
    # "You are temporarily throttled", even single requests seconds apart, while the laptop got 200 for the same
    # boards). A 429 used to be retried three times at once, outside the spacing, so every refusal became a burst
    # that kept the throttle on; it is not retried now (the board fails this poll and is retried later).
    # What Workable allows is a rate, roughly 100 requests an hour from one address (2026-12-02): after a pause of
    # 5 or 10 minutes requests were refused again within ~2 minutes even at one per 10 s, so pausing saved nothing
    # up and only cut throughput (110, then 65 good checks an hour). So the pace adapts to that rate instead: each
    # 429 makes the spacing SLOWER_FACTOR slower (at least SLOWER_SPACING, at most MAX_SPACING) after a short
    # PAUSE_AFTER_429, and RELAX_AFTER successes in a row make it RELAX_FACTOR faster, down to REQUEST_SPACING.
    PAUSE_AFTER_429 = 60.0
    SLOWER_SPACING = 6.0
    SLOWER_FACTOR = 1.5
    MAX_SPACING = 60.0
    RELAX_AFTER = 100
    RELAX_FACTOR = 0.8
    # Relax after RELAX_AFTER successes or RELAX_AFTER_SECONDS of them, whichever comes first (2026-12-22): at the
    # 60 s floor, 100 successes took 100 minutes a step and a return to 3 s about 16 hours (one night's refusals
    # left ~2,300 boards with jobs 11 h unchecked, ~80 checks an hour). Now 60 s -> 3 s takes about 3 hours.
    RELAX_AFTER_SECONDS = 900
    _pace = {"seconds": REQUEST_SPACING, "ok": 0}
    # Workable's own job search (workable_search.py) finds a new US job at any Workable employer within minutes,
    # so a board with no open jobs needs only an occasional check, and the hourly budget goes to boards whose
    # jobs may close: 1,749 of 4,282 boards were empty (2026-12-02).
    empty_interval_minutes = 3 * 24 * 60

    async def fetch(self, client: httpx.AsyncClient, slug: str, **_) -> list[NormalizedJob]:
        cls = type(self)
        pace = cls._pace
        await cls._spacer.wait()
        try:
            resp = await http_util.get(client, f"https://apply.workable.com/api/v1/widget/accounts/{slug}",
                                       params={"details": "true"}, retry_statuses=(503,))
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                pace["seconds"] = min(cls.MAX_SPACING, max(cls.SLOWER_SPACING, pace["seconds"] * cls.SLOWER_FACTOR))
                pace["ok"] = 0
                cls._spacer.seconds = pace["seconds"]
                cls._spacer.pause(cls.PAUSE_AFTER_429)
            raise
        pace["ok"] += 1
        if (pace["ok"] >= cls.RELAX_AFTER or pace["ok"] * pace["seconds"] >= cls.RELAX_AFTER_SECONDS) \
                and pace["seconds"] > cls.REQUEST_SPACING:
            pace["seconds"] = max(cls.REQUEST_SPACING, pace["seconds"] * cls.RELAX_FACTOR)
            pace["ok"] = 0
            cls._spacer.seconds = pace["seconds"]
        jobs = []
        for j in resp.json().get("jobs") or []:
            locs = j.get("locations") or []
            locations = [_place(loc) for loc in locs if not loc.get("hidden")] or [_place(j)]
            locations = list(dict.fromkeys(loc for loc in locations if loc))
            remote = bool(j.get("telecommuting")) or any("remote" in loc.lower() for loc in locations)
            jobs.append(
                NormalizedJob(
                    external_id=j["shortcode"],
                    title=(j.get("title") or "").strip(),
                    url=j.get("url") or j.get("shortlink") or f"https://apply.workable.com/{slug}/j/{j['shortcode']}/",
                    locations=locations,
                    remote=remote,
                    description=html_to_text(j.get("description") or ""),
                    department=j.get("department") or j.get("function") or "",
                    posted_at=parse_iso(j.get("published_on") or j.get("created_at")),
                )
            )
        return jobs
