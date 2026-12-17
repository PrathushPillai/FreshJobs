"""WARN notices from files saved by hand in a browser (`data/warn/`), for states whose lists our client can't read:
New York's Tableau extract, Massachusetts and Colorado (blocked), Minnesota's list page, Tennessee, Wisconsin and
Rhode Island (Cloudflare), Louisiana (robots.txt), Nevada and West Virginia (PDFs). The user downloaded them on
2026-12-16 (2025-2026 only); refresh the same way when wanted.

A file is named after its state's code: `NY_2025_2026.csv`, `MA_FY26.xlsx`, `WV_3_2026.pdf`... `rows_from_dir` reads
every file of a folder, grouped by state, into the same row dicts `app.warn` saves. Tables and the regular PDFs (NV,
WV's list) are read by rules; PDFs whose rows wrap across lines in two columns (Louisiana) and single notice letters
(West Virginia) are read by the free Groq model, and an answer is kept only when its employer and date can be found
in the file's own text.

CLI (run on the laptop, where the files are; then copy the JSON to the server and `python -m app.warn --from-file`):
    python -m app.warn_files data/warn --save-to warn_files.json [--state NY] [--no-ai]
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
from datetime import date
from pathlib import Path

from app.warn import FILE_STATES, _date, _int, _pick, _s, _v, table_rows, xlsx_rows

log = logging.getLogger(__name__)

# Where each state's list lives, for the report's link (the files came from these pages).
PAGES = {code: page for code, (_name, page) in FILE_STATES.items()}

_UPDATED = re.compile(r"^\s*\*?\s*(?:updated|revised|amended)\s*\*?\s*", re.I)


def _row(company, place, notice, effective=None, employees=None, kind="", url="") -> dict:
    notice = _date(notice)
    if notice and notice > date.today():  # a typo year ("2108") isn't a notice date
        notice = None
    company = re.sub(r"(?<=\w)\ufffd(?=s\b)", "'", _s(company)).replace("\ufffd", "-")  # PDF quotes and dashes
    return {"company": _UPDATED.sub("", company).strip(" ,"), "place": _s(place), "notice_date": notice,
            "effective_date": _date(effective), "employees": _int(employees), "kind": _s(kind), "source_url": url}


# --- tables ------------------------------------------------------------------------------------------------------

def ny_rows(data: bytes, url: str = PAGES["NY"]) -> list[dict]:
    """New York's Tableau "Dash_Table" crosstab: UTF-16, tab-separated, a junk line above the header."""
    text = data.decode("utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else data.decode("utf-8-sig")
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if "Business Legal Name" in line), None)
    if start is None:
        raise ValueError("no header row in the New York file")
    reader = csv.reader(lines[start:], delimiter="\t")
    header = [h.strip().lower() for h in next(reader)]
    out = []
    for cells in reader:
        r = dict(zip(header, (c.strip() for c in cells)))
        out.append(_row(_pick(r, "business legal name"), _pick(r, "impacted site address") or _pick(r, "impacted site county"),
                        _pick(r, "date of warn notice") or _pick(r, "date posted"), _pick(r, "date layoff"),
                        _pick(r, "number of affected"), _pick(r, "layoff or closure"), url))
    return out


def co_rows(data: bytes, url: str = PAGES["CO"]) -> list[dict]:
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig", errors="replace")))
    out = []
    for r in reader:
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        out.append(_row(_pick(r, "company"), _pick(r, "workforce area"), _pick(r, "warn date", "received"),
                        _pick(r, "begin date"), _pick(r, "total notified"), "", url))
    return out


def ma_rows(data: bytes, url: str = PAGES["MA"]) -> list[dict]:
    """Massachusetts' weekly report spreadsheet (one per fiscal year). An "*Updated*" row has no received date and
    repeats an earlier notice; it's skipped by the saving step."""
    return [_row(_v(r, "employer"), _v(r, "city"), _v(r, "received"), _v(r, "date(s) of layoff", "date"),
                 _v(r, "# employees", "employees"), "", url)
            for _, r in xlsx_rows(data, "employer")]


def ri_rows(data: bytes, url: str = PAGES["RI"]) -> list[dict]:
    return [_row(_v(r, "company"), _v(r, "location"), _v(r, "warn date", "date received"), _v(r, "effective"),
                 _v(r, "number affected"), "Closure" if str(_v(r, "closing") or "").lower().startswith("yes") else "", url)
            for _, r in xlsx_rows(data, "company")]


def tn_rows(data: bytes, url: str = PAGES["TN"]) -> list[dict]:
    page = data.decode("utf-8", errors="replace")
    return [_row(_pick(r, "company"), _pick(r, "county"), _pick(r, "date of posting", "notice date"),
                 _pick(r, "closure/layoff date").replace("-", "/"), _pick(r, "affected"), "", url)
            for r in table_rows(page, "company")]


_WI_KINDS = {"CL": "Closure", "ML": "Mass layoff", "WR": "WARN update"}


def wi_rows(data: bytes, url: str = PAGES["WI"]) -> list[dict]:
    """Wisconsin DWD's yearly page: a table per month. The "Company / Reason for Update" tables are updates of
    notices listed in the month tables and are left out (they carry no date)."""
    page = data.decode("utf-8", errors="replace")
    out = []
    for r in table_rows(page, "company"):
        if not _pick(r, "notice received"):
            continue
        kind = _pick(r, "original notice type")
        out.append(_row(_pick(r, "company"), _pick(r, "city"), _pick(r, "notice received"), _pick(r, "layoff begin"),
                        _pick(r, "affected"), _WI_KINDS.get(kind[:2].upper(), kind), url))
    return out


_MN_ITEM = re.compile(r"<li[^>]*>\s*<a [^>]*href=[\"']([^\"']*warn[^\"']*\.pdf)[\"'][^>]*>(.*?)</a>(.*?)</li>", re.S | re.I)


def mn_rows(data: bytes, url: str = "https://mn.gov") -> list[dict]:
    """Minnesota DEED's list: each notice is a link to its letter, "Company - 12/4/25". Monthly summary PDFs
    ("January") name no employer and are left out; the page gives no headcount or place."""
    page = data.decode("utf-8", errors="replace")
    out = []
    for href, company, tail in _MN_ITEM.findall(page):
        when = re.search(r"\d{1,2}/\d{1,2}/\d{2,4}", tail)
        company = re.sub(r"<[^>]+>", "", company)
        if not when or not company.strip():
            continue
        link = href if href.startswith("http") else f"https://mn.gov{href}"
        out.append(_row(company, "", when.group(0), kind="Revised" if "revised" in tail.lower() else "", url=link))
    return out


MI_SITE = "https://www.michigan.gov"
_MI_FIELD = re.compile(r"<strong>\s*([^<:]+?):?\s*</strong>:?\s*(.*?)(?=<br|</li>|</p>|<strong>)", re.S)
_MI_PDF_DATE = re.compile(r"/(\d{4}-\d\d-\d\d)_WARN", re.I)
_MI_PATH_DATE = re.compile(r"/SearchData/(\d{4})/(\d{1,2})/(\d{1,2})/", re.I)


def mi_rows(data: bytes, url: str = PAGES["MI"]) -> list[dict]:
    """Michigan LEO's notice list as its own page loads it (the site's search results JSON, saved in a browser:
    michigan.gov refuses our client). Each result's Html holds the employer (h3), site address, county, action,
    first layoff date and jobs impacted; the notice date is the letter's file date ("2024-11-18_WARN-Notice_...")
    or else the day the notice was posted (its SearchData/2026/12/11 path)."""
    out = []
    for item in json.loads(data.decode("utf-8-sig")).get("Results", []):
        page = item.get("Html") or ""
        name = (re.search(r"<h3[^>]*>(.*?)</h3>", page, re.S)
                or re.search(r'class="content-title-link"[^>]*>(.*?)</a>', page, re.S))
        if not name or not re.sub(r"<[^>]+>", "", name.group(1)).strip():
            continue
        fields = {k.strip().lower(): re.sub(r"<[^>]+>", " ", v).replace("&nbsp;", " ").strip()
                  for k, v in _MI_FIELD.findall(page)}
        link = re.search(r'href="(/[^"]+\.pdf)[^"]*"', page)
        when = _MI_PDF_DATE.search(link.group(1)) if link else None
        notice = when.group(1) if when else None
        if not notice:
            m = _MI_PATH_DATE.search(item.get("Path") or "")
            notice = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None
        address = _pick(fields, "site address")
        city = re.search(r"([A-Z][A-Za-z .'-]+),\s*([A-Z]{2})\b", address)
        place = (f"{city.group(1).strip()}, {city.group(2)}" if city else _pick(fields, "city")
                 or (_pick(fields, "county") + " County" if _pick(fields, "county") else ""))
        out.append(_row(re.sub(r"<[^>]+>", "", name.group(1)), place, notice,
                        _pick(fields, "first layoff date", "commencing date", "layoff date"), _pick(fields, "number of jobs"),
                        _pick(fields, "type of company action"), MI_SITE + link.group(1) if link else url))
    return out


# --- regular PDFs ------------------------------------------------------------------------------------------------

def pdf_text(data: bytes) -> str:
    import pypdf

    return "\n".join((p.extract_text() or "") for p in pypdf.PdfReader(io.BytesIO(data)).pages)


_NV_ROW = re.compile(r"^(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}/\d{1,2}/\d{4}|NR|TBD|unknown)?\s*(Layoff|Closure|Reduction[^\d]*?)\s+"
                     r"(\d[\d,]*|unknown|NR)\s+(.+?)\s+(Non-WARN|WARN)\s*$", re.I)


def nv_rows(data: bytes, url: str = PAGES["NV"]) -> list[dict]:
    """Nevada DETR's yearly PDF: one line a notice, "1/22/2026 3/15/2026 Layoff 1 Spirit Airlines Las Vegas Clark
    WARN". The employer, city and county run together; the last two words are taken as city/county when the
    county is a known one (Clark, Washoe...) or "Remote"."""
    out = []
    for line in pdf_text(data).splitlines():
        m = _NV_ROW.match(line.strip())
        if not m:
            continue
        received, effective, kind, affected, middle, _notification = m.groups()
        company, place = _nv_split(middle)
        out.append(_row(company, place, received, effective, affected, kind, url))
    return out


NV_COUNTIES = ("Carson City", "Churchill", "Clark", "Douglas", "Elko", "Esmeralda", "Eureka", "Humboldt", "Lander",
               "Lincoln", "Lyon", "Mineral", "Nye", "Pershing", "Storey", "Washoe", "White Pine", "Remote", "Statewide",
               "Various", "Multiple")
NV_CITIES = ("North Las Vegas", "Las Vegas", "Henderson", "Boulder City", "Reno", "Sparks", "Carson City", "Elko",
             "Fernley", "Mesquite", "Pahrump", "Winnemucca", "Minden", "Fallon", "Laughlin", "Ely", "McCarran",
             "Stateline", "Incline Village", "Dayton", "Yerington", "Battle Mountain", "Remote", "Statewide", "Various",
             "Multiple")
_NV_TAIL = re.compile(rf"^(.+?)\s+({'|'.join(NV_CITIES)})\s+({'|'.join(NV_COUNTIES)})$", re.I)


def _nv_split(middle: str) -> tuple[str, str]:
    m = _NV_TAIL.match(middle.strip())
    if not m:
        return middle.strip(), ""
    city, county = m.group(2), m.group(3)
    return m.group(1), (city if city.lower() == county.lower() else f"{city}, {county} County")


_WV_BLOCK = re.compile(r"Company\s+(.+?)\s+Address\s+(.+?)\s+Contact Information.*?Date of Notice\s+(\S+)"
                       r"(?:\s+Projected Date\s+(\S+))?.*?Number Affected\s+(\S+)", re.S)


def wv_list_rows(data: bytes, url: str = PAGES["WV"]) -> list[dict]:
    """WorkForce West Virginia's cumulative list PDF (2022 to early 2025): blocks of "Company ... / Address ... /
    ... / Date of Notice ... / Number Affected N"."""
    text = re.sub(r"Note: Entries in bold.*?Organized by notice date\.", " ", pdf_text(data), flags=re.S)
    out = []
    for company, address, notice, projected, affected in _WV_BLOCK.findall(text):
        place = re.search(r"([A-Z][A-Za-z .'-]+, ?[A-Z]{2})\b", address)
        out.append(_row(" ".join(company.split()), place.group(1) if place else "", notice, projected, affected, "", url))
    return out


# --- PDFs read by AI ---------------------------------------------------------------------------------------------

AI_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["notices"],
    "properties": {"notices": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["company", "place", "notice_date", "effective_date", "employees"],
        "properties": {"company": {"type": "string"}, "place": {"type": "string"},
                       "notice_date": {"type": "string", "description": "YYYY-MM-DD, or empty"},
                       "effective_date": {"type": "string", "description": "YYYY-MM-DD, or empty"},
                       "employees": {"type": "integer", "description": "0 when not stated"}}}}},
}
AI_PROMPT = (
    "Below is the text of a US state's WARN (layoff notice) document: either a table of notices, or one notice "
    "letter. List every notice in it: the employer exactly as written (no address), the city and state of the "
    "affected site (empty if not stated), the notice date (for a table: its notice date column; for a letter: the "
    "letter's date or the date it was received), the layoff or closing date (the first one if a range), and the "
    "number of employees affected (0 if not stated). Copy, never guess: leave a field empty when the text doesn't "
    "give it. Ignore page headers, footers and notes about rescinded notices.")
AI_MAX_CHARS = 12000


def _found(company: str, text: str) -> bool:
    words = [w for w in re.findall(r"[a-z0-9&]+", company.lower()) if len(w) > 2 and w not in {"inc", "llc", "the", "company", "corp"}]
    flat = re.sub(r"\s+", " ", text.lower())
    return bool(words) and all(w in flat for w in words[:3])


def _date_found(when: date | None, text: str) -> bool:
    if not when:
        return False
    flat = re.sub(r"\s+", " ", text)
    forms = [f"{when.month}/{when.day}/{when.year % 100:02d}", f"{when.month}/{when.day:02d}/{when.year % 100:02d}",
             f"{when.month}/{when.day}/{when.year}", f"{when.month:02d}/{when.day:02d}/{when.year}",
             f"{when.strftime('%B')} {when.day}, {when.year}", f"{when.strftime('%b').upper()} {when.day} {when.year}",
             f"{when.strftime('%b').upper()} -.{when.day} {when.year}"]
    return any(f.lower() in flat.lower() for f in forms)


def ai_rows(text: str, url: str, ask=None) -> tuple[list[dict], int]:
    """Notices read from a PDF's text by Groq; (rows whose employer and notice date are in the text, rows dropped)."""
    if ask is None:
        from app.resume_ats import _groq

        def ask(t):
            answer, _tokens = _groq([{"role": "system", "content": AI_PROMPT}, {"role": "user", "content": t}],
                                    AI_SCHEMA, "warn_notices", max_tokens=6000, effort="low")
            return answer
    answer = ask(text[:AI_MAX_CHARS]) or {"notices": []}
    rows, dropped = [], 0
    for n in answer.get("notices", []):
        r = _row(n["company"], n["place"], n["notice_date"], n["effective_date"], n["employees"] or None, "", url)
        if r["company"] and _found(r["company"], text) and _date_found(r["notice_date"], text):
            rows.append(r)
        else:
            dropped += 1
    return rows, dropped


# --- a folder of files -------------------------------------------------------------------------------------------

_KIND = re.compile(r"^([A-Z]{2})[_.\-]")


def rows_for_file(path: Path, use_ai: bool = True, ask=None) -> list[dict]:
    m = _KIND.match(path.name)
    if not m:
        return []
    state, ext, data = m.group(1), path.suffix.lower(), path.read_bytes()
    if state == "NY" and ext == ".csv":
        return ny_rows(data)
    if state == "CO" and ext == ".csv":
        return co_rows(data)
    if state == "MA" and ext == ".xlsx":
        return ma_rows(data)
    if state == "RI" and ext == ".xlsx":
        return ri_rows(data)
    if state == "TN" and ext in (".html", ".htm"):
        return tn_rows(data)
    if state == "WI" and ext in (".html", ".htm"):
        return wi_rows(data)
    if state == "MN" and ext in (".html", ".htm"):
        return mn_rows(data)
    if state == "MI" and ext == ".json":
        return mi_rows(data)
    if state == "NV" and ext == ".pdf":
        return nv_rows(data)
    if state == "WV" and ext == ".pdf" and path.stem.upper() == "WV":
        return wv_list_rows(data)
    if ext == ".pdf" and state in ("LA", "WV"):
        text = pdf_text(data)
        if len(text.strip()) < 50:
            log.warning("%s has no text layer (a scan); left out", path.name)
            return []
        if not use_ai:
            return []
        rows, dropped = ai_rows(text, PAGES[state], ask)
        if dropped:
            log.warning("%s: %d AI answers left out (employer or date not in the text)", path.name, dropped)
        return rows
    log.warning("%s: no reader for this file", path.name)
    return []


def rows_from_dir(folder: str | Path, states: list[str] | None = None, use_ai: bool = True) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for path in sorted(Path(folder).iterdir()):
        m = _KIND.match(path.name)
        if not m or (states and m.group(1) not in states):
            continue
        try:
            rows = rows_for_file(path, use_ai)
        except Exception as e:  # one bad file shouldn't stop the rest
            log.warning("%s: %s", path.name, e)
            continue
        out.setdefault(m.group(1), []).extend(rows)
        log.info("%s: %d rows", path.name, len(rows))
    return out


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Read WARN files saved by hand into a --from-file JSON for app.warn.")
    ap.add_argument("folder")
    ap.add_argument("--save-to", required=True)
    ap.add_argument("--state", action="append")
    ap.add_argument("--no-ai", action="store_true", help="skip the PDFs that need the AI reader")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    out = rows_from_dir(a.folder, a.state, not a.no_ai)
    with open(a.save_to, "w", encoding="utf-8") as f:
        json.dump(out, f, default=str)
    print({k: f"{len(v)} rows, {sum(1 for r in v if r['notice_date'])} dated" for k, v in out.items()})


if __name__ == "__main__":
    main()
