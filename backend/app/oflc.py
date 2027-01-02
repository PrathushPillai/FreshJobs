"""H-1B prevailing wage levels from OFLC's wage tables (2026-12-19, the user's request after a LinkedIn post of a county
wage-level tool).

The FY2027 H-1B lottery is weighted by wage level: a registration gets one entry per level the offered wage reaches in
OFLC's tables for its occupation and worksite area (Level IV four entries ... Level I one; below Level I an H-1B can't
be filed at that pay). So for a job that states its pay we can estimate the level in each of its places, the entries,
and the raise to the next level.

Inputs, all downloaded once by the user in a browser (flag.dol.gov refuses scripted downloads), one folder per wage
year under data/oflc/ (the folder name carries the year, "OFLC_Wages_2026-27"):
  ALC_Export.csv  All Industries wages: Area, SocCode, Level1..Level4 (hourly, or yearly when Label is "Annual Wage")
  EDC_Export.csv  ACWIA wages (colleges and affiliated research employers), same layout
  Geography.csv   which wage area each county is in
  oes_soc_occs.csv occupation titles
Jobs give a city and state, the tables counties, so city -> county is learned from the worksite city and county of
the H-1B LCA disclosure files we already import (`counties`). Everything is an estimate: the employer picks the
occupation and worksite when it files.

CLI (run on the laptop, where the files are, then copy the JSON to the server):
  python -m app.oflc import data/oflc                     # wage tables of every year folder under it
  python -m app.oflc counties data/h1b/LCA_*.xlsx --save-to counties.json
  python -m app.oflc counties --from-file counties.json
  python -m app.oflc eval data/h1b/LCA_Disclosure_Data_FY2026_Q3.xlsx   # tables + county mapping vs filed wages
  python -m app.oflc lookup --salary 120000 --title "data engineer" --place "Austin, TX"
"""

import argparse
import csv
import json
import logging
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.models import CityCounty, OflcCounty, OflcOccupation, OflcTitleSoc, OflcWage

log = logging.getLogger(__name__)

HOURS_A_YEAR = 2080
LEVELS = ("I", "II", "III", "IV")
_YEAR_IN_NAME = re.compile(r"(20\d\d)-(\d\d)")
_COUNTY_SUFFIX = re.compile(r"\s+(?:county|parish|borough|census area|municipality|municipio|city and borough|"
                            r"planning region|region)$")

# Lookups, cleared on import. Small: a page asks for a few dozen (area, occupation) pairs.
_areas: dict[tuple, tuple | None] = {}
_wages: dict[tuple, tuple | None] = {}
_years: list[str] | None = None
_years_at = 0.0
YEARS_FOR_SECONDS = 3600  # an import in another process (a new July table) shows up within the hour


def clear_caches() -> None:
    global _years, _years_at
    _areas.clear()
    _wages.clear()
    _years = None
    _years_at = 0.0


def county_key(name: str) -> str:
    """"Santa Clara County" and LCA's "SANTA CLARA" -> "santa clara"; "St. Louis city" -> "st louis city"."""
    s = re.sub(r"[.'’]", "", (name or "").lower()).replace("saint ", "st ").replace("-", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return _COUNTY_SUFFIX.sub("", s)


def city_key(name: str) -> str:
    s = re.sub(r"[.'’]", "", (name or "").lower()).replace("saint ", "st ").replace("-", " ")
    s = re.sub(r"^(?:ft)\s", "fort ", s)
    return re.sub(r"\s+", " ", s).strip()


def wage_year(day: date | None = None) -> str:
    """OFLC wage years run July 1 to June 30: 2026-12-19 is in "2026-27"."""
    day = day or datetime.now(timezone.utc).date()
    start = day.year if day.month >= 7 else day.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def previous_year(year: str) -> str:
    start = int(year[:4]) - 1
    return f"{start}-{(start + 1) % 100:02d}"


def years(session: Session) -> list[str]:
    """Wage years in the database, newest first."""
    global _years, _years_at
    if _years is None or time.monotonic() - _years_at > YEARS_FOR_SECONDS:
        # From the county table (~6,500 rows a year), never oflc_wages: DISTINCT over its 1.5M rows took 8 s cold and
        # held up the first page after every restart (2026-12-19). import_year loads both together.
        found = sorted((r[0] for r in session.execute(text("SELECT DISTINCT year FROM oflc_counties"))), reverse=True)
        if found != (_years or []):
            _areas.clear()
            _wages.clear()
        # Nothing loaded yet: ask again next time (the tables may be imported while the backend runs).
        _years, _years_at = (found, time.monotonic()) if found else (None, 0.0)
        return found
    return _years


def current_year(session: Session) -> str | None:
    """Today's wage year, else the newest one loaded (the tables for July come out in spring)."""
    have = years(session)
    want = wage_year()
    if want in have:
        return want
    older = [y for y in have if y <= want]
    return older[0] if older else (have[-1] if have else None)


# ---------------------------------------------------------------------------------------------------- import


def _float(v: str) -> float | None:
    try:
        return float(v) if v not in ("", None) else None
    except ValueError:
        return None


def read_wages(path: Path) -> list[dict]:
    """One wage table's rows as yearly wages."""
    out = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            soc = (r.get("SocCode") or "").strip()[:7]
            area = (r.get("Area") or "").strip()
            if not re.fullmatch(r"\d\d-\d{4}", soc) or not area:
                continue
            per = 1 if (r.get("Label") or "").strip().lower() == "annual wage" else HOURS_A_YEAR
            levels = [_float(r.get(f"Level{i}")) for i in range(1, 5)]
            out.append({"area": area, "soc": soc,
                        **{f"l{i + 1}": round(v * per, 2) if v is not None else None for i, v in enumerate(levels)}})
    return out


def import_year(session: Session, folder: Path) -> dict:
    """Replace one wage year's tables from its folder (ALC_Export.csv and friends)."""
    m = _YEAR_IN_NAME.search(folder.name) or _YEAR_IN_NAME.search(str(folder))
    if not m:
        raise ValueError(f"no wage year (2026-27) in the folder name {folder}")
    year = f"{m.group(1)}-{m.group(2)}"
    counts = {}
    session.execute(delete(OflcWage).where(OflcWage.year == year))
    for kind, name in (("alc", "ALC_Export.csv"), ("edc", "EDC_Export.csv")):
        path = folder / name
        if not path.exists():
            continue
        rows = read_wages(path)
        for i in range(0, len(rows), 5000):
            session.execute(OflcWage.__table__.insert(), [{"year": year, "kind": kind, **r} for r in rows[i:i + 5000]])
        counts[kind] = len(rows)
    geo = folder / "Geography.csv"
    if geo.exists():
        session.execute(delete(OflcCounty).where(OflcCounty.year == year))
        seen = {}
        with open(geo, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                key = (r["StateAb"].strip().upper(), county_key(r["CountyTownName"]))
                seen[key] = {"year": year, "state": key[0], "county": key[1], "area": r["Area"].strip(),
                             "area_name": r["AreaName"].strip()[:160]}
        session.execute(OflcCounty.__table__.insert(), list(seen.values()))
        counts["counties"] = len(seen)
    occ = folder / "oes_soc_occs.csv"
    if occ.exists():
        with open(occ, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                soc = (r.get("soccode") or "").strip()[:7]
                if re.fullmatch(r"\d\d-\d{4}", soc):
                    session.merge(OflcOccupation(soc=soc, title=(r.get("Title") or "").strip()[:200]))
    session.commit()
    clear_caches()
    return {"year": year, **counts}


def import_all(session: Session, root: Path) -> list[dict]:
    folders = sorted({p.parent for p in root.rglob("ALC_Export.csv")})
    return [import_year(session, f) for f in folders]


def _lca_rows(paths: list[Path]):
    from app.h1b import _rows

    for p in paths:
        yield from _rows(p)


def learn_counties(paths: list[Path]) -> dict[str, dict[str, int]]:
    """{"TX|austin": {"travis": 950, "williamson": 12}} from the LCA files' worksites."""
    seen: dict[str, Counter] = defaultdict(Counter)
    for i, r in enumerate(_lca_rows(paths), 1):
        if i % 200_000 == 0:
            log.info("read %d rows", i)
        state = str(r.get("WORKSITE_STATE") or "").strip().upper()
        city = city_key(str(r.get("WORKSITE_CITY") or ""))
        county = county_key(str(r.get("WORKSITE_COUNTY") or ""))
        if len(state) == 2 and city and county:
            seen[f"{state}|{city}"][county] += 1
    return {k: dict(v) for k, v in seen.items()}


# Level and other words that don't change the occupation: "Sr. Software Engineer II (Remote)" -> "software engineer".
_TITLE_NOISE = re.compile(
    r"\b(?:senior|sr|junior|jr|lead|staff|principal|associate|assoc|entry level|mid level|intern|level|"
    r"i{1,3}|iv|v|[1-5]|remote|hybrid|onsite|contract|full time|part time|new grad|graduate)\b")
TITLE_MIN_FILINGS = 5


def title_key(title: str) -> str:
    s = (title or "").lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.split(r"\s[-|–—:]\s|,", s)[0]  # "Data Engineer - Payments", "Engineer, Backend" keep the first part
    s = re.sub(r"[^a-z0-9+#/ ]", " ", s)
    s = _TITLE_NOISE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()[:120]


def learn_title_socs(paths: list[Path]) -> dict[str, dict[str, int]]:
    """{"data engineer": {"15-1252": 900, "15-1243": 700}} from LCA job titles and the SOC filed."""
    seen: dict[str, Counter] = defaultdict(Counter)
    for i, r in enumerate(_lca_rows(paths), 1):
        if i % 200_000 == 0:
            log.info("read %d rows", i)
        soc = str(r.get("SOC_CODE") or "").strip()[:7]
        key = title_key(str(r.get("JOB_TITLE") or ""))
        if key and re.fullmatch(r"\d\d-\d{4}", soc):
            seen[key][soc] += 1
    return {k: dict(v) for k, v in seen.items() if sum(v.values()) >= TITLE_MIN_FILINGS}


def import_title_socs(session: Session, learned: dict[str, dict[str, int]]) -> int:
    session.execute(delete(OflcTitleSoc))
    rows = []
    for key, socs in learned.items():
        total = sum(socs.values())
        if total < TITLE_MIN_FILINGS:
            continue
        soc, n = max(socs.items(), key=lambda kv: kv[1])
        rows.append({"title": key, "soc": soc, "filings": total, "share": round(n / total, 3)})
    for i in range(0, len(rows), 5000):
        session.execute(OflcTitleSoc.__table__.insert(), rows[i:i + 5000])
    session.commit()
    return len(rows)


def import_counties(session: Session, learned: dict[str, dict[str, int]]) -> int:
    session.execute(delete(CityCounty))
    rows = []
    for key, counties in learned.items():
        state, city = key.split("|", 1)
        county, n = max(counties.items(), key=lambda kv: kv[1])
        rows.append({"state": state, "city": city[:80], "county": county[:80], "filings": sum(counties.values())})
    for i in range(0, len(rows), 5000):
        session.execute(CityCounty.__table__.insert(), rows[i:i + 5000])
    session.commit()
    clear_caches()
    return len(rows)


# ---------------------------------------------------------------------------------------------------- lookups


def area_for(session: Session, year: str, state: str, city: str | None = None, county: str | None = None) -> tuple | None:
    """(area code, area name, county) for a city or county in a state in that wage year, or None."""
    state = (state or "").upper()
    key = (year, state, city_key(city or ""), county_key(county or ""))
    if key in _areas:
        return _areas[key]
    found = None
    names = []
    if county:
        names.append(key[3])
    elif state == "DC":  # one county: "DC, USA" names no city
        names.append("district of columbia")
    elif city:
        row = session.get(CityCounty, (state, key[2]))
        if row is not None:
            names.append(row.county)
        names.append(key[2])  # a city that is its own county (Virginia's independent cities, San Francisco)
    for name in names:
        for candidate in (name, f"{name} city"):
            row = session.get(OflcCounty, (year, state, candidate))
            if row is not None:
                found = (row.area, row.area_name, candidate)
                break
        if found:
            break
    if len(_areas) > 20_000:
        _areas.clear()
    _areas[key] = found
    return found


def thresholds(session: Session, year: str, area: str, soc: str, kind: str = "alc") -> tuple | None:
    """The four levels' yearly wages, or None (no row, or OFLC gives no levels for it)."""
    key = (year, kind, area, soc)
    if key not in _wages:
        row = session.get(OflcWage, key)
        if row is None and kind == "edc":
            row = session.get(OflcWage, (year, "alc", area, soc))
        levels = (row.l1, row.l2, row.l3, row.l4) if row is not None else None
        if len(_wages) > 50_000:
            _wages.clear()
        _wages[key] = levels if levels and all(v is not None for v in levels) else None
    return _wages[key]


def level_of(wage: float | None, levels: tuple | None) -> int | None:
    """0 below Level I, else the highest level (1-4) the wage reaches; None when unknown."""
    if wage is None or not levels:
        return None
    reached = 0
    for i, t in enumerate(levels, 1):
        if wage >= t:
            reached = i
    return reached


# Title -> occupation for wage levels, checked in order before the H-1B history's looser list (whose "account" rule
# made "Product Management - Card Account" an accountant). IT titles first; the codes are the ones employers file.
_LEVEL_SOC = [
    (r"engineering manager|manager,? (?:software |data |platform )?engineering|director,? (?:of )?(?:software |data )?"
     r"engineering|head of (?:engineering|data|platform|infrastructure)|vp,? (?:of )?engineering|\bcto\b|"
     r"\bit (?:manager|director)|(?:manager|director),? (?:it|information technology|technology)\b", "11-3021"),
    (r"product (?:manag|owner|lead|director)|head of product|technical program manager|\btpm\b", "11-3021"),
    (r"(?:solutions?|software|cloud|data|enterprise|technical|security|network|systems?) architect", "15-1299"),
    (r"help ?desk|desktop support|it support|technical support|service desk|support (?:engineer|specialist|technician)|"
     r"it technician", "15-1232"),
    (r"database administrator|\bdba\b", "15-1242"),
    (r"product designer|ux designer|ui designer|ui/ux|ux/ui|interaction designer", "15-1255"),
    (r"technical writer|documentation (?:writer|specialist)", "27-3042"),
    (r"\barchitect\b", "15-1299"),
    (r"(?:sap|salesforce|servicenow|workday|oracle|erp|crm|dynamics|netsuite|peoplesoft)\b.*(?:consultant|analyst|"
     r"developer|engineer|administrator|architect)", "15-1299"),
    (r"(?:it|systems?|technical|technology) (?:analyst|consultant)", "15-1211"),
]


def soc_for(session: Session, company: str, title: str) -> tuple[str, str] | None:
    """(SOC code, how) for a job: the employer's own LCA occupation for a similar title, else the title's usual one."""
    from app.h1b import _TITLE_SOC, role_history

    try:
        hist = role_history(session, company, title)
    except Exception:
        hist = None
    match = (hist or {}).get("match")
    if match and match.get("soc_code"):
        return match["soc_code"], "employer"
    key = title_key(title)
    if key:
        row = session.get(OflcTitleSoc, key)
        if row is not None:
            return row.soc, "filings"
    lowered = (title or "").lower()
    for pattern, soc in _LEVEL_SOC:
        if re.search(pattern, lowered):
            return soc, "title"
    for pattern, socs in _TITLE_SOC:
        if socs[0].startswith("13-2"):  # accounting and finance: too loose a match on titles ("Card Account")
            continue
        if re.search(pattern, lowered):
            return socs[0], "title"
    return None


def occupation_title(session: Session, soc: str) -> str:
    row = session.get(OflcOccupation, soc)
    return row.title if row else soc


def per_year(amount: float | None, period: str | None) -> float | None:
    from app.pipeline.pay import PER_YEAR

    if amount is None:
        return None
    return round(amount * PER_YEAR.get(period or "year", 1), 2)


def place_level(session: Session, year: str, state: str, city: str | None, soc: str, low: float | None,
                high: float | None, kind: str = "alc") -> dict | None:
    """The level a pay range reaches in one place, with the thresholds and the raise to the next level."""
    area = area_for(session, year, state, city)
    if area is None:
        return None
    t = thresholds(session, year, area[0], soc, kind)
    if t is None:
        return None
    lo = level_of(low, t)
    hi = level_of(high, t) if high is not None else lo
    nxt = None
    if lo is not None and lo < 4:
        nxt = {"level": LEVELS[lo], "raise": round(t[lo] - low, 0), "at": round(t[lo], 0)}
    return {"place": f"{city}, {state}" if city else state, "area": area[0], "area_name": area[1],
            "level": lo, "level_top": hi, "entries": lo or 0, "thresholds": [round(v, 0) for v in t], "next": nxt}


WORKSITES = 3  # a remote job is judged at up to this many of the employer's own filed worksites


def worksites(session: Session, company: str, title: str, soc: str) -> list[tuple[str | None, str]]:
    """Where this employer files H-1Bs for the occupation (its DOL worksite cities, most filings first), else for
    its biggest occupation: the places a remote job's registration would most likely name."""
    from app.h1b import role_history

    try:
        hist = role_history(session, company, title, limit=50)
    except Exception:
        return []
    if not hist:
        return []
    roles = hist.get("roles") or []
    match = hist.get("match")
    role = match if match and match.get("soc_code") == soc else next(
        (r for r in roles if r.get("soc_code") == soc), roles[0] if roles else None)
    out = []
    for c in (role or {}).get("top_cities") or []:
        city, _, state = str(c).rpartition(", ")
        if len(state) == 2 and state.isalpha():
            out.append((city or None, state.upper()))
        if len(out) >= WORKSITES:
            break
    return out


def job_levels(session: Session, *, company: str, title: str, pay_min: float | None, pay_max: float | None,
               period: str | None, currency: str | None, places: list[tuple[str | None, str]],
               education: bool = False, detail: bool = False, remote: bool = False) -> dict | None:
    """The estimate for a job that states pay, in its US places (up to 5): the level at the low end of the range (what
    a registration would most likely carry), the top end's, last wage year's, per place in `detail`. A remote job with
    no US state is judged at the employer's own filed worksites for the occupation (`place_by` "employer")."""
    if pay_min is None or (currency or "USD").upper() != "USD" or not (places or remote):
        return None
    year = current_year(session)
    if year is None:
        return None
    soc = soc_for(session, company, title)
    if soc is None:
        return None
    place_by = "posting"
    if not places:
        places = worksites(session, company, title, soc[0])
        place_by = "employer"
        if not places:
            return None
    low, high = per_year(pay_min, period), per_year(pay_max, period)
    if low is None or low < 10_000:
        return None
    kind = "edc" if education else "alc"
    rows = []
    for city, state in places[:5]:
        r = place_level(session, year, state, city, soc[0], low, high, kind)
        if r is not None:
            rows.append(r)
    if not rows:
        return None
    best = max(rows, key=lambda r: (r["level"], r["level_top"] or 0))
    out = {"year": year, "soc": soc[0], "soc_by": soc[1], "level": best["level"], "level_top": best["level_top"],
           "entries": best["entries"], "place": best["place"], "pay_low": low, "pay_high": high,
           "place_by": place_by}
    if detail:
        out["soc_title"] = occupation_title(session, soc[0])
        out["places"] = rows
        out["next"] = best["next"]
        out["thresholds"] = best["thresholds"]
        out["area_name"] = best["area_name"]
        before = previous_year(year)
        if before in years(session):
            city, _, state = best["place"].rpartition(", ")
            prev = place_level(session, before, state or best["place"], city or None, soc[0], low, high, kind)
            out["last_year"] = {"year": before, "level": prev["level"]} if prev else None
    return out


def calculator(session: Session, salary: float, soc: str, places: list[str], education: bool = False) -> dict:
    """The wage-level calculator: one salary and occupation in up to 6 places, this year and last."""
    year = current_year(session)
    out = {"year": year, "soc": soc, "soc_title": occupation_title(session, soc), "places": []}
    if year is None:
        return out
    before = previous_year(year)
    kind = "edc" if education else "alc"
    for raw in places[:6]:
        city, _, state = raw.rpartition(",")
        city, state = city.strip(), state.strip().upper()
        if not city:
            city, state = None, state
        row = place_level(session, year, state, city, soc, salary, None, kind)
        if row is None:
            out["places"].append({"place": raw.strip(), "found": False})
            continue
        prev = place_level(session, before, state, city, soc, salary, None, kind) if before in years(session) else None
        out["places"].append({**row, "found": True, "last_year": prev["level"] if prev else None})
    return out


def search_occupations(session: Session, q: str, limit: int = 12) -> list[dict]:
    """Occupations whose title or code matches, IT ones (15-) first; a job title gives its usual occupation first."""
    from app.h1b import _TITLE_SOC

    q = (q or "").strip()
    out: list[dict] = []
    lowered = q.lower()
    for pattern, socs in _TITLE_SOC:
        if lowered and re.search(pattern, lowered):
            for s in socs[:3]:
                out.append({"soc": s, "title": occupation_title(session, s)})
            break
    if q:
        like = f"%{q}%"
        rows = session.execute(select(OflcOccupation.soc, OflcOccupation.title).where(
            (OflcOccupation.title.ilike(like)) | (OflcOccupation.soc.like(like))).limit(60)).all()
        rows = sorted(rows, key=lambda r: (not r[0].startswith("15-"), r[1]))
        out += [{"soc": s, "title": t} for s, t in rows]
    seen, unique = set(), []
    for o in out:
        if o["soc"] not in seen:
            seen.add(o["soc"])
            unique.append(o)
    return unique[:limit]


# ---------------------------------------------------------------------------------------------------- eval


def evaluate(session: Session, paths: list[Path], limit: int = 200_000) -> dict:
    """Check the tables and the county mapping against real filings: for LCAs whose prevailing wage came from OFLC's
    tables (PW_WAGE_LEVEL I-IV, no other source), does our lookup of (worksite city -> county -> area, SOC, that level)
    give the prevailing wage the employer filed? Also by the filed county alone, to tell the two steps apart."""
    from app.h1b import annual_wage

    stats = Counter()
    misses = Counter()
    for r in _lca_rows(paths):
        if stats["read"] >= limit:
            break
        level = str(r.get("PW_WAGE_LEVEL") or "").strip().upper()
        if level not in LEVELS or str(r.get("PW_OTHER_SOURCE") or "").strip():
            continue
        received = r.get("RECEIVED_DATE")
        day = received.date() if isinstance(received, datetime) else received if isinstance(received, date) else None
        if day is None:
            continue
        year = wage_year(day)
        if year not in years(session):
            continue
        soc = str(r.get("SOC_CODE") or "").strip()[:7]
        state = str(r.get("WORKSITE_STATE") or "").strip().upper()
        pw = annual_wage(r.get("PREVAILING_WAGE"), r.get("PW_UNIT_OF_PAY"))
        if not pw:
            continue
        stats["read"] += 1
        i = LEVELS.index(level)
        by_county = area_for(session, year, state, county=str(r.get("WORKSITE_COUNTY") or ""))
        if by_county:
            t = thresholds(session, year, by_county[0], soc)
            if t and abs(t[i] - pw) <= max(2.0, pw * 0.005):
                stats["county_match"] += 1
            elif t:
                stats["county_differs"] += 1
            else:
                stats["county_no_wage"] += 1
        else:
            stats["county_unknown"] += 1
            misses[f"{state}|{county_key(str(r.get('WORKSITE_COUNTY') or ''))}"] += 1
        by_city = area_for(session, year, state, str(r.get("WORKSITE_CITY") or ""))
        if by_city:
            t = thresholds(session, year, by_city[0], soc)
            if t and abs(t[i] - pw) <= max(2.0, pw * 0.005):
                stats["city_match"] += 1
            else:
                stats["city_differs"] += 1
        else:
            stats["city_unknown"] += 1
        offered = annual_wage(r.get("WAGE_RATE_OF_PAY_FROM"), r.get("WAGE_UNIT_OF_PAY"))
        if by_county and offered:
            t = thresholds(session, year, by_county[0], soc)
            reached = level_of(offered, t)
            if reached is not None:
                stats[f"offer_reaches_{reached}_filed_{i + 1}"] += 1
    return {"stats": dict(stats), "unknown_counties": misses.most_common(15)}


# ---------------------------------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> None:
    from app.db import SessionLocal, init_db

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m app.oflc")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("import")
    s.add_argument("folder")
    s = sub.add_parser("counties")
    s.add_argument("files", nargs="*")
    s.add_argument("--save-to")
    s.add_argument("--from-file")
    s = sub.add_parser("titles")
    s.add_argument("files", nargs="*")
    s.add_argument("--save-to")
    s.add_argument("--from-file")
    s = sub.add_parser("eval")
    s.add_argument("files", nargs="+")
    s.add_argument("--limit", type=int, default=200_000)
    s = sub.add_parser("lookup")
    s.add_argument("--salary", type=float, required=True)
    s.add_argument("--title", default="software engineer")
    s.add_argument("--soc")
    s.add_argument("--place", action="append", default=[])
    a = p.parse_args(argv)
    init_db()
    with SessionLocal() as session:
        if a.cmd == "import":
            print(json.dumps(import_all(session, Path(a.folder)), indent=1))
        elif a.cmd == "counties":
            if a.from_file:
                learned = json.loads(Path(a.from_file).read_text(encoding="utf-8"))
            else:
                learned = learn_counties([Path(f) for f in a.files])
            if a.save_to:
                Path(a.save_to).write_text(json.dumps(learned), encoding="utf-8")
                print(f"saved {len(learned):,} cities to {a.save_to}")
            else:
                print(f"imported {import_counties(session, learned):,} cities")
        elif a.cmd == "titles":
            if a.from_file:
                learned = json.loads(Path(a.from_file).read_text(encoding="utf-8"))
            else:
                learned = learn_title_socs([Path(f) for f in a.files])
            if a.save_to:
                Path(a.save_to).write_text(json.dumps(learned), encoding="utf-8")
                print(f"saved {len(learned):,} titles to {a.save_to}")
            else:
                print(f"imported {import_title_socs(session, learned):,} titles")
        elif a.cmd == "eval":
            print(json.dumps(evaluate(session, [Path(f) for f in a.files], a.limit), indent=1))
        elif a.cmd == "lookup":
            soc = a.soc or (search_occupations(session, a.title, 1) or [{"soc": "15-1252"}])[0]["soc"]
            print(json.dumps(calculator(session, a.salary, soc, a.place or ["Austin, TX"]), indent=1))


if __name__ == "__main__":
    main(sys.argv[1:])
