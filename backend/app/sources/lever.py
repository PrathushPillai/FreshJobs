from collections.abc import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.sources.base import Adapter, NormalizedJob, from_epoch_ms


def lever_description(j: dict) -> str:
    """A Lever posting's full text: opening, description, every list ("Your mission", "Requirements"…) and
    the closing part. Some postings leave descriptionPlain empty and put everything in the lists, so
    reading only descriptionPlain saved 1,310 jobs with a blank description."""
    parts = [j.get("openingPlain") or "", j.get("descriptionPlain") or "", j.get("descriptionBodyPlain") or ""]
    for item in j.get("lists") or []:
        body = html_to_text(item.get("content") or "")
        if body.strip():
            parts.append(f"{(item.get('text') or '').strip()}\n{body}".strip())
    parts.append(j.get("additionalPlain") or "")
    seen, out = set(), []
    for part in (p.strip() for p in parts):
        if part and part not in seen:  # openingPlain and descriptionPlain can repeat each other
            seen.add(part)
            out.append(part)
    return "\n\n".join(out)


_LEVER_PERIODS = {"per-year-salary": "year", "per-hour-wage": "hour", "per-month-salary": "month",
                  "per-week-salary": "week", "per-day-wage": "day"}


def lever_pay(salary: dict | None) -> dict:
    """pay_min/max/period/currency from a Lever posting's salaryRange, or {} (2026-12-14)."""
    salary = salary or {}
    period = _LEVER_PERIODS.get(salary.get("interval") or "")
    lo, hi = salary.get("min"), salary.get("max")
    if not period or not (lo or hi):
        return {}
    return {"pay_min": float(lo or hi), "pay_max": float(hi or lo), "pay_period": period,
            "pay_currency": (salary.get("currency") or "USD")[:3]}


US_API = "https://api.lever.co"
EU_API = "https://api.eu.lever.co"  # boards hosted in Lever's EU region answer only here (jobs.eu.lever.co)
_EU_SLUGS: set[str] = set()  # boards found on the EU host this process


async def lever_get(client: httpx.AsyncClient, slug: str, params: dict | None = None, path: str = "") -> httpx.Response:
    """A Lever postings request for a board, on whichever region hosts it: the US API first, the EU one
    after a 404 (remembered for the process, so an EU board costs one request a poll)."""
    tail = f"/v0/postings/{slug}{path}"
    if slug.lower() in _EU_SLUGS:
        return await client.get(EU_API + tail, params=params)
    resp = await client.get(US_API + tail, params=params)
    if resp.status_code == 404:
        eu = await client.get(EU_API + tail, params=params)
        if eu.status_code == 200:
            _EU_SLUGS.add(slug.lower())
            return eu
    return resp


class LeverAdapter(Adapter):
    ats = "lever"
    max_concurrency = 25  # public postings API, one request per board

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(), **_) -> list[NormalizedJob]:
        # Known jobs skip their description (see AshbyAdapter.fetch).
        resp = await lever_get(client, slug, {"mode": "json"})
        resp.raise_for_status()
        jobs = []
        for j in resp.json():
            cats = j.get("categories") or {}
            locations = cats.get("allLocations") or ([cats["location"]] if cats.get("location") else [])
            workplace = (j.get("workplaceType") or "").lower()
            jobs.append(
                NormalizedJob(
                    external_id=j["id"],
                    title=j.get("text", "").strip(),
                    url=j.get("hostedUrl", ""),
                    locations=locations,
                    remote=workplace == "remote" or any("remote" in loc.lower() for loc in locations),
                    description="" if j["id"] in known_ids else lever_description(j),
                    department=cats.get("team") or cats.get("department") or "",
                    posted_at=from_epoch_ms(j.get("createdAt")),
                    **lever_pay(j.get("salaryRange")),
                )
            )
        return jobs
