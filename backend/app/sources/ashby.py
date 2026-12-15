from collections.abc import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources.base import Adapter, NormalizedJob, parse_iso


_PERIODS = {"1 YEAR": "year", "1 HOUR": "hour", "1 MONTH": "month", "1 WEEK": "week", "1 DAY": "day",
            "2 WEEK": None, "6 MONTH": None}


def ashby_pay(compensation: dict | None) -> dict:
    """pay_min/max/period/currency from Ashby's compensation (the salary component of its summary), or {}.
    Equity and bonus components aren't pay ranges; a component without a usable period is left out."""
    for c in (compensation or {}).get("summaryComponents") or []:
        if (c.get("compensationType") or "").lower() != "salary":
            continue
        period = _PERIODS.get((c.get("interval") or "").upper())
        lo, hi = c.get("minValue"), c.get("maxValue")
        if period and (lo or hi):
            return {"pay_min": float(lo or hi), "pay_max": float(hi or lo), "pay_period": period,
                    "pay_currency": (c.get("currencyCode") or "USD")[:3]}
    return {}


class AshbyAdapter(Adapter):
    ats = "ashby"
    max_concurrency = 25  # public posting API, one request per board

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(), **_) -> list[NormalizedJob]:
        # Known jobs skip their description: only new ones (and those missing one, left out of known_ids) use it,
        # and converting every job's HTML every poll was about a fifth of the fast lane's CPU (cloud server, 2026-11-12).
        # includeCompensation: the pay Ashby shows beside the description (OpenAI: "$266K – $385K"), which the
        # description itself often doesn't carry (2026-12-14).
        resp = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                                params={"includeCompensation": "true"})
        resp.raise_for_status()
        jobs = []
        for j in resp.json().get("jobs", []):
            if j.get("isListed") is False:
                continue
            locations = [j.get("location") or ""]
            locations += [s.get("location", "") for s in j.get("secondaryLocations") or []]
            locations = [loc for loc in locations if loc]
            workplace = (j.get("workplaceType") or "").lower()
            jobs.append(
                NormalizedJob(
                    external_id=j["id"],
                    title=j.get("title", "").strip(),
                    url=j.get("jobUrl") or j.get("applyUrl") or "",
                    locations=locations,
                    remote=bool(j.get("isRemote")) or workplace == "remote",
                    description="" if j["id"] in known_ids else (
                        j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml") or "")),
                    department=j.get("department") or j.get("team") or "",
                    posted_at=parse_iso(j.get("publishedAt")),
                    **ashby_pay(j.get("compensation")),
                )
            )
        return jobs
