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
    # that kept the throttle on. Now a 429 is not retried: it pauses every Workable request in the lane for
    # PAUSE_AFTER_429 seconds (Workable sends Retry-After: 0), then requests go out GENTLE_SPACING apart until
    # GENTLE_SUCCESSES in a row succeed. The refused board fails this poll and the poller retries it later.
    PAUSE_AFTER_429 = 300.0
    GENTLE_SPACING = 10.0
    GENTLE_SUCCESSES = 20
    _gentle = {"left": 0}
    # After the gentle restart, requests don't go back to REQUEST_SPACING at once (2026-12-02: they did, and were
    # refused again within ~15 minutes, about 8 times an hour; with a 10-minute pause each, only ~110 boards were
    # checked an hour, a full pass every ~36 h). Each 429 raises the normal pace by SLOWER_FACTOR (at least
    # SLOWER_SPACING, at most MAX_SPACING); RELAX_AFTER successes in a row bring it RELAX_STEP back toward
    # REQUEST_SPACING.
    SLOWER_SPACING = 6.0
    SLOWER_FACTOR = 1.5
    MAX_SPACING = 15.0
    RELAX_AFTER = 300
    RELAX_STEP = 0.5
    _pace = {"seconds": REQUEST_SPACING, "ok": 0}

    async def fetch(self, client: httpx.AsyncClient, slug: str, **_) -> list[NormalizedJob]:
        cls = type(self)
        await cls._spacer.wait()
        try:
            resp = await http_util.get(client, f"https://apply.workable.com/api/v1/widget/accounts/{slug}",
                                       params={"details": "true"}, retry_statuses=(503,))
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                cls._spacer.pause(cls.PAUSE_AFTER_429)
                cls._spacer.seconds = cls.GENTLE_SPACING
                cls._gentle["left"] = cls.GENTLE_SUCCESSES
                pace = cls._pace
                pace["seconds"] = min(cls.MAX_SPACING, max(cls.SLOWER_SPACING, pace["seconds"] * cls.SLOWER_FACTOR))
                pace["ok"] = 0
            raise
        pace = cls._pace
        if cls._gentle["left"]:
            cls._gentle["left"] -= 1
            if not cls._gentle["left"]:
                cls._spacer.seconds = pace["seconds"]  # answering again: the pace learned from the refusals
        else:
            pace["ok"] += 1
            if pace["ok"] >= cls.RELAX_AFTER and pace["seconds"] > cls.REQUEST_SPACING:
                pace["seconds"] = max(cls.REQUEST_SPACING, pace["seconds"] - cls.RELAX_STEP)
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
