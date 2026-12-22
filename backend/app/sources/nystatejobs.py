"""New York State Jobs (statejobs.ny.gov), 2026-12-22: every NY State agency's open vacancies in one public table.

`GET /public/vacancyTable.cfm` is one HTML table of every open vacancy (~1,860): item number, title, salary grade,
posted and deadline dates (mm/dd/yy), agency and county. Each vacancy's page (`vacancyDetailsView.cfm?id=N`) is a
list of labelled fields (`<span class="leftCol">Label</span><span class="rightCol">value</span>`): salary range,
street address and city, telecommuting, duties, minimum qualifications, additional comments, notes on applying.
The site has no robots.txt and no terms page.

IT only: titles that tech_roles.classify calls "other" are never saved (~90% of the table). New vacancies get their
page read (REQUEST_SPACING apart, at most DETAILS_PER_FETCH a fetch, a first scan all); known ones are listed from
the table without a request. The table is the whole list, so a vacancy that leaves it is closed (complete feed).
Each agency is the employer ("Health, Department of" -> "NYS Department of Health").

slug: "statejobs.ny.gov".
"""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline

BASE = "https://statejobs.ny.gov/public/"
TABLE = BASE + "vacancyTable.cfm"
DETAILS_PER_FETCH = 60
FIRST_SCAN_MAX = 400
REQUEST_SPACING = 1.0
_ROW = re.compile(
    r"<tr[^>]*>\s*<td>(\d+)</td>\s*<td><a title=\"([^\"]*)\"[^>]*>.*?</a></td>\s*<td>([^<]*)</td>\s*"
    r"<td>([^<]*)</td>\s*<td>([^<]*)</td>\s*<td>([^<]*)</td>\s*<td>([^<]*)</td>", re.S)
_FIELD = re.compile(r'<span class="leftCol">(?:<a[^>]*>\s*</a>)?\s*([^<]*?)\s*</span>\s*'
                    r'<span class="rightCol">(.*?)</span>', re.S)
_PAY = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*to\s*\$\s*([\d,]+(?:\.\d+)?)\s*(Annually|Hourly|Bi-?weekly|Monthly)?", re.I)
_PERIOD = {"annually": "year", "hourly": "hour", "monthly": "month", "biweekly": "week", "bi-weekly": "week"}
_SECTIONS = ("Duties Description", "Minimum Qualifications", "Additional Comments", "Notes on Applying")


def _date(text: str) -> datetime | None:
    try:
        return datetime.strptime(html.unescape(text).strip(), "%m/%d/%y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def agency_name(raw: str) -> str:
    """ "Health, Department of" -> "NYS Department of Health"; "Insurance Fund, State" -> "NYS Insurance Fund" (a
    "State" moved to the front is dropped); names that already say New York, SUNY or CUNY are kept."""
    name = re.sub(r"\s+", " ", html.unescape(raw)).strip()
    if ", " in name:
        head, _, tail = name.rpartition(", ")
        name = re.sub(r"^State\s+", "", f"{tail} {head}")
    if re.search(r"\b(New York|NYS|SUNY|CUNY)\b", name, re.I):
        return name
    return f"NYS {name}"


def table_rows(text: str) -> list[dict]:
    rows = []
    for item, title, _grade, posted, deadline, agency, county in _ROW.findall(text):
        rows.append({"id": item, "title": re.sub(r"\s+", " ", html.unescape(title)).strip(),
                     "posted": _date(posted), "deadline": _date(deadline),
                     "agency": agency_name(agency), "county": html.unescape(county).strip()})
    return rows


def fields(text: str) -> dict[str, str]:
    """The page's labelled fields, first occurrence of each (the contact block repeats City/State)."""
    out: dict[str, str] = {}
    for label, value in _FIELD.findall(text):
        label = html.unescape(label).strip()
        if label and label not in out:
            out[label] = value
    return out


def _plain(value: str) -> str:
    return html_to_text(value or "").strip()


def job_from(row: dict, page: str | None = None) -> NormalizedJob:
    job = NormalizedJob(
        external_id=row["id"],
        title=row["title"],
        url=f"{BASE}vacancyDetailsView.cfm?id={row['id']}",
        locations=["NY, United States"],  # the state until the page gives the city (the table has the county)
        posted_at=row["posted"],
        valid_through=parse_deadline(row["deadline"]),
        company_name=row["agency"],
    )
    if page is None:
        return job
    f = fields(page)
    city, state = _plain(f.get("City", "")), _plain(f.get("State", "")) or "NY"
    if city:
        job.locations = [f"{city}, {state}, United States"]
    parts = [f"{s}\n{_plain(f[s])}" for s in _SECTIONS if _plain(f.get(s, ""))]
    facts = [f"{k}: {_plain(f[k])}" for k in ("Occupational Category", "Salary Grade", "Employment Type",
                                               "Appointment Type", "Jurisdictional Class", "Telecommuting allowed?")
             if _plain(f.get(k, ""))]
    job.description = "\n\n".join(parts + (["\n".join(facts)] if facts else []))
    job.department = _plain(f.get("Occupational Category", ""))
    if m := _PAY.search(_plain(f.get("Salary Range", ""))):
        low, high = (float(x.replace(",", "")) for x in m.group(1, 2))
        period = _PERIOD.get((m.group(3) or "annually").lower(), "year")
        if period == "week":  # bi-weekly pay: two weeks
            low, high, period = low / 2, high / 2, "week"
        if low > 0 and high >= low:
            job.pay_min, job.pay_max, job.pay_period, job.pay_currency = low, high, period, "USD"
    return job


class NYStateJobsAdapter(Adapter):
    ats = "nystatejobs"
    aggregator = True  # each agency is its own employer
    max_concurrency = 1
    min_interval_minutes = 60

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        headers = {"User-Agent": http_util.bot_user_agent()}
        resp = await http_util.get(client, TABLE, headers=headers)
        resp.raise_for_status()
        rows = table_rows(resp.text)
        if not rows:
            raise ValueError("NY State Jobs' vacancy table listed nothing")  # never read as "no jobs"
        kept = {r["id"]: r for r in rows if classify(r["title"]) != "other"}
        jobs = [job_from(r) for i, r in kept.items() if i in known_ids]
        pace = http_util.Spacer(REQUEST_SPACING)
        limit = FIRST_SCAN_MAX if first_scan else DETAILS_PER_FETCH
        for row in [r for i, r in kept.items() if i not in known_ids][:limit]:
            await pace.wait()
            try:
                page = await http_util.get(client, f"{BASE}vacancyDetailsView.cfm?id={row['id']}", headers=headers)
            except httpx.HTTPError:
                continue
            if page.status_code == 200:
                jobs.append(job_from(row, page.text))
        return jobs
