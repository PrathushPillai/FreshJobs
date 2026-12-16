"""Layoff and closure notices employers file under the WARN Act, from the states' own public lists.

Employers with 100+ staff must give 60 days' notice of a plant closing or mass layoff, and each state publishes the
notices it receives. The job panel's company report shows an employer's notices of the last two years, each with a
link to the state list it came from, and "No WARN notices found in the N states checked" otherwise: a missing
notice proves nothing (smaller layoffs need none, and only some states are read).

Every state publishes its own way; each reader below returns rows of
{company, place, notice_date, effective_date, employees, kind, source_url}. Read with FreshJobsBot's User-Agent,
robots.txt honoured. Refreshed weekly from the hourly upkeep (`step`); a state whose read fails or comes back empty
keeps its previous rows.

    python -m app.warn [--state CA] [--dry-run]     # read now
    python -m app.warn --lookup "Blue Shield of California"
"""

import asyncio
import html
import io
import json
import logging
import csv
import re
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.h1b import name_tokens, names_match
from app.models import ProbeCache, WarnNotice

log = logging.getLogger(__name__)

KEEP_DAYS = 3 * 365  # notices kept; the report shows the last SHOW_DAYS
SHOW_DAYS = 2 * 365
RUN_HOURS_UTC = range(6, 11)  # 1-6 AM Eastern, once a week
TIMEOUT = 120


# --- names -------------------------------------------------------------------------------------------------------

# "Blue Shield of California - Oakland", "Stearns Lending, LLC - Corporate Dr.", "Save Mart Supermarkets LLC dba
# Roseville Distribution", "CareFusion Resources, LLC, a subsidiary of Becton, Dickinson": the employer is the part
# before a site suffix; a "dba" name is kept as a second name.
_SITE_SUFFIX = re.compile(r"\s+[-–—]\s+|\s*\(|,\s*(?:a|an)\s+(?:wholly[- ]owned\s+)?subsidiary\b|\s+/\s+", re.I)
_DBA = re.compile(r"\s+d\.?/?b\.?/?a\.?\s+|\s+doing business as\s+", re.I)


def names_of(company: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the employer's name tokens, its dba name's tokens or ())."""
    company = html.unescape(company or "").replace("\u2019", "'").strip()
    parts = _DBA.split(company, maxsplit=1)
    main = _SITE_SUFFIX.split(parts[0], maxsplit=1)[0]
    alt = _SITE_SUFFIX.split(parts[1], maxsplit=1)[0] if len(parts) > 1 else ""
    return name_tokens(main), name_tokens(alt)


def _date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    m = re.match(r"\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d\d-\d\d|[A-Z][a-z]+\.? \d{1,2}, \d{4}", text)
    if m:
        text = m.group(0).replace(".", "")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _int(value) -> int | None:
    """The first number in a cell: "292", "1,204", "1 (Remote worker in MD)"."""
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"\d[\d,]*", str(value or ""))
    digits = m.group(0).replace(",", "") if m else ""
    return int(digits) if digits and len(digits) < 8 else None


class _Tables(HTMLParser):
    """Every <table> of a page as rows of cell texts (the standard library's parser; no bs4 here)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr" and self.tables:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row and self.tables:
                self.tables[-1].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def html_tables(text: str) -> list[list[list[str]]]:
    p = _Tables()
    p.feed(text)
    return p.tables


def table_rows(text: str, must_have: str) -> list[dict[str, str]]:
    """Rows (header -> cell, headers lower-cased) of every table whose header row has a cell starting with
    `must_have`."""
    out = []
    for table in html_tables(text):
        header = None
        for row in table:
            cells = [c.lower() for c in row]
            if header is None:
                if any(c.startswith(must_have) for c in cells):
                    header = cells
                continue
            if len(row) >= len(header) - 1 and any(row):
                out.append(dict(zip(header, row)))
    return out


def _pick(row: dict[str, str], *starts: str) -> str:
    for s in starts:
        for k, v in row.items():
            if k.startswith(s):
                return v
    return ""


# --- the states --------------------------------------------------------------------------------------------------

CA_PAGE = "https://edd.ca.gov/en/jobs_and_training/layoff_services_warn"
CA_XLSX = "https://edd.ca.gov/siteassets/files/jobs_and_training/warn/warn_report1.xlsx"
TX_DATASET = "https://data.texas.gov/d/8w53-c4f6"
TX_API = "https://data.texas.gov/resource/8w53-c4f6.json"

# A line of EDD's yearly PDF: notice, processed and effective dates, company, county, employees, kind, address.
_D = r"(\d\d/\d\d/\d{4})"
# California's 58 counties by name: a pattern for "any words then County" takes "Inc. Alameda County" as the county.
CA_COUNTIES = ("Alameda|Alpine|Amador|Butte|Calaveras|Colusa|Contra Costa|Del Norte|El Dorado|Fresno|Glenn|Humboldt|"
               "Imperial|Inyo|Kern|Kings|Lake|Lassen|Los Angeles|Madera|Marin|Mariposa|Mendocino|Merced|Modoc|Mono|"
               "Monterey|Napa|Nevada|Orange|Placer|Plumas|Riverside|Sacramento|San Benito|San Bernardino|San Diego|"
               "San Francisco|San Joaquin|San Luis Obispo|San Mateo|Santa Barbara|Santa Clara|Santa Cruz|Shasta|Sierra|"
               "Siskiyou|Solano|Sonoma|Stanislaus|Sutter|Tehama|Trinity|Tulare|Tuolumne|Ventura|Yolo|Yuba")
_CA_ROW = re.compile(
    rf"^{_D} {_D} {_D} (.+?) ((?:{CA_COUNTIES}) County|San Francisco City and County|[A-Z][A-Za-z]+ Parish) "
    r"(\d[\d,]*) ((?:Layoff|Closure|Relocation)[A-Za-z ]*?(?:Permanent|Temporary|Identified|time|known)) ?(.*)$", re.I)
_CA_PDF_END = re.compile(r"to-0?6-30-(\d{2,4})\.pdf$", re.I)


def ca_pdf_rows(text: str, source_url: str) -> list[dict]:
    """Rows of one EDD yearly WARN PDF's text. A long company name wraps onto the next line; such lines are joined."""
    rows, pending = [], ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if re.match(_D, line):
            pending = line
        elif pending:
            pending = f"{pending} {line}"
        else:
            continue
        m = _CA_ROW.match(pending)
        if m:
            notice, _processed, effective, company, county, employees, kind, address = m.groups()
            rows.append({"company": company.strip(), "place": (address.strip() or county), "notice_date": _date(notice),
                         "effective_date": _date(effective), "employees": _int(employees), "kind": kind.strip(),
                         "source_url": source_url})
            pending = ""
        elif len(pending) > 600:
            pending = ""
    return rows


def ca_xlsx_rows(data: bytes, source_url: str) -> list[dict]:
    """Rows of EDD's current-year spreadsheet ("Detailed WARN Report" sheet; the header row names the columns)."""
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    rows = []
    for ws in wb.worksheets:
        if not ws.title.strip().lower().startswith("detailed warn"):
            continue
        cols = None
        for row in ws.iter_rows(values_only=True):
            cells = [re.sub(r"\s+", " ", str(c or "")).strip().lower() for c in row]
            if cols is None:
                if "company" in cells and any(c.startswith("notice") for c in cells):
                    cols = {name: i for i, name in enumerate(cells)}
                continue

            def get(*names):
                for n in names:
                    for key, i in cols.items():
                        if key.startswith(n) and i < len(row):
                            return row[i]
                return None

            company = get("company")
            if not company or str(company).strip().lower() == "company":
                continue
            rows.append({"company": html.unescape(str(company)).strip(), "place": str(get("address") or get("county") or "").strip(),
                         "notice_date": _date(get("notice")), "effective_date": _date(get("effective")),
                         "employees": _int(get("no. of", "employees")), "kind": str(get("layoff") or "").strip(),
                         "source_url": source_url})
    return rows


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    from app.sources.http_util import robots_allows

    parts = httpx.URL(url)
    if not await robots_allows(client, f"{parts.scheme}://{parts.host}", parts.raw_path.decode()):
        raise ValueError(f"robots.txt disallows {url}")
    r = await client.get(url)
    r.raise_for_status()
    return r


async def read_california(client: httpx.AsyncClient, today: date) -> list[dict]:
    """This fiscal year's spreadsheet, and the yearly PDFs of the two years before (EDD posts no older spreadsheets)."""
    import pypdf

    rows = ca_xlsx_rows((await _get(client, CA_XLSX)).content, CA_XLSX)
    page = (await _get(client, CA_PAGE)).text
    for href in sorted(set(re.findall(r'href="([^"]*warn-report-for[^"]*\.pdf)"', page, re.I))):
        m = _CA_PDF_END.search(href)
        if not m:
            continue
        year = int(m.group(1))
        year += 2000 if year < 100 else 0
        if date(year, 6, 30) < today - timedelta(days=KEEP_DAYS):
            continue
        url = urljoin(CA_PAGE, href)
        await asyncio.sleep(1)
        reader = pypdf.PdfReader(io.BytesIO((await _get(client, url)).content))
        rows += ca_pdf_rows("\n".join(p.extract_text() or "" for p in reader.pages), url)
    return rows


async def read_texas(client: httpx.AsyncClient, today: date) -> list[dict]:
    """The Texas Workforce Commission's dataset on data.texas.gov (Socrata)."""
    since = (today - timedelta(days=KEEP_DAYS)).isoformat()
    url = f"{TX_API}?$limit=50000&$where=notice_date>='{since}T00:00:00'"
    data = (await _get(client, url)).json()
    return [{"company": (r.get("job_site_name") or "").strip(),
             "place": ", ".join(x for x in (r.get("city_name"), r.get("county_name") and f"{r['county_name']} County") if x),
             "notice_date": _date(r.get("notice_date")), "effective_date": _date(r.get("layoff_date")),
             "employees": _int(r.get("total_layoff_number")), "kind": "", "source_url": TX_DATASET}
            for r in data if r.get("job_site_name")]


def _cutoff(today: date) -> date:
    return today - timedelta(days=KEEP_DAYS)


VA_PAGE = "https://virginiaworks.gov/im-an-employer/retain-and-grow/warn-notices/"
VA_DELAY = 10  # its robots.txt Crawl-delay


async def read_virginia(client: httpx.AsyncClient, today: date) -> list[dict]:
    """The Virginia Employment Commission's list: its page links a CSV export (?warn_csv=<id>)."""
    page = (await _get(client, VA_PAGE)).text
    m = re.search(r"[?&]warn_csv=(\d+)", page)
    if not m:
        raise ValueError("no CSV link on the Virginia page")
    await asyncio.sleep(VA_DELAY)
    url = f"{VA_PAGE}?warn_csv={m.group(1)}"
    text = (await _get(client, url)).text
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        rows.append({"company": r.get("company", ""), "place": r.get("location", ""),
                     "notice_date": _date(r.get("notice date")), "effective_date": _date(r.get("impact date")),
                     "employees": _int(r.get("employees affected")), "kind": r.get("notice type", ""), "source_url": VA_PAGE})
    return rows


MD_PAGE = "https://www.labor.maryland.gov/employment/warn.shtml"


async def read_maryland(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Maryland's Department of Labor: this year's table, and one page per past year (warn2025.shtml...)."""
    rows = []
    urls = [MD_PAGE] + [MD_PAGE.replace("warn.shtml", f"warn{y}.shtml") for y in range(today.year - 1, _cutoff(today).year - 1, -1)]
    for i, url in enumerate(urls):
        if i:
            await asyncio.sleep(1)
        try:
            page = (await _get(client, url)).text
        except httpx.HTTPStatusError:
            continue  # a year's page not there (yet)
        for r in table_rows(page, "company"):
            rows.append({"company": _pick(r, "company"), "place": _pick(r, "location"),
                         "notice_date": _date(_pick(r, "notice date")), "effective_date": _date(_pick(r, "effective")),
                         "employees": _int(_pick(r, "total employees", "employees")), "kind": _pick(r, "type"),
                         "source_url": url})
    return rows


NC_PAGE = ("https://www.commerce.nc.gov/data-tools-reports/labor-market-data-tools/workforce-warn-reports/"
           "report-workforce-warn-summary-list-{year}")


async def read_north_carolina(client: httpx.AsyncClient, today: date) -> list[dict]:
    """NC Commerce's summary table of the current year (earlier years are PDFs only, not read)."""
    rows = []
    for year in (today.year, today.year - 1):
        url = NC_PAGE.format(year=year)
        try:
            page = (await _get(client, url)).text
        except httpx.HTTPStatusError:
            continue
        for r in table_rows(page, "county"):
            kind = " ".join(x for x in (_pick(r, "warn notice type"), _pick(r, "type of layoff")) if x)
            rows.append({"company": _pick(r, "warn notice: warn notice name", "warn notice name", "name"),
                         "place": ", ".join(x for x in (_pick(r, "address"), _pick(r, "city")) if x),
                         "notice_date": _date(_pick(r, "date of notice")), "effective_date": _date(_pick(r, "effective")),
                         "employees": _int(_pick(r, "number affected")), "kind": kind, "source_url": url})
        await asyncio.sleep(1)
    return rows


IN_PAGE = "https://www.in.gov/dwd/warn-notices/current-warn-notices/"
UT_PAGE = "https://jobs.utah.gov/employer/business/warnnotices.html"


async def read_indiana(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, IN_PAGE)).text
    return [{"company": _pick(r, "company"), "place": _pick(r, "city"), "notice_date": _date(_pick(r, "notice date")),
             "effective_date": _date(_pick(r, "lo/cl")), "employees": _int(_pick(r, "affected")),
             "kind": {"CL": "Closure", "LO": "Layoff"}.get(_pick(r, "notice type").upper(), _pick(r, "notice type")),
             "source_url": IN_PAGE} for r in table_rows(page, "company")]


async def read_utah(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, UT_PAGE)).text
    return [{"company": _pick(r, "company"), "place": _pick(r, "location"), "notice_date": _date(_pick(r, "date of notice")),
             "effective_date": None, "employees": _int(_pick(r, "affected")), "kind": "", "source_url": UT_PAGE}
            for r in table_rows(page, "company")]


NJ_XLSX = "https://www.nj.gov/labor/assets/PDFs/WARN/WARN_Notice_Archive.xlsx"
NJ_PAGE = "https://www.nj.gov/labor/lwdhome/warn/warn-notices.shtml"
_MONTHS = {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"), 1)}


def nj_xlsx_rows(data: bytes, today: date) -> list[dict]:
    """New Jersey's archive: one sheet per year ("2026 WARN Notices"); it gives the month posted, not the day, so the
    notice date is the 1st of that month."""
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    rows = []
    for ws in wb.worksheets:
        m = re.match(r"\s*(\d{4})", ws.title)
        if not m or int(m.group(1)) < _cutoff(today).year:
            continue
        year = int(m.group(1))
        cols = None
        for row in ws.iter_rows(values_only=True):
            cells = [str(c or "").strip().lower() for c in row]
            if cols is None:
                if "company" in cells:
                    cols = {c: i for i, c in enumerate(cells)}
                continue

            def get(name):
                i = next((i for c, i in cols.items() if c.startswith(name)), None)
                return row[i] if i is not None and i < len(row) else None

            company = str(get("company") or "").strip()
            if not company:
                continue
            month = _MONTHS.get(str(get("month") or "").strip().lower())
            rows.append({"company": company, "place": str(get("city") or "").strip(),
                         "notice_date": date(year, month, 1) if month else None, "effective_date": _date(get("effective")),
                         "employees": _int(get("workforce")), "kind": "", "source_url": NJ_XLSX})
    return rows


async def read_new_jersey(client: httpx.AsyncClient, today: date) -> list[dict]:
    return nj_xlsx_rows((await _get(client, NJ_XLSX)).content, today)


GA_PAGE = "https://www.tcsg.edu/warn-public-view/"
GA_AJAX = "https://www.tcsg.edu/wp-admin/admin-ajax.php"
GA_DELAY = 3  # robots.txt Crawl-delay


def ga_form(page: str) -> dict[str, str]:
    """The fields the Technical College System of Georgia's own table sends to load its rows (public, logged out):
    read from the DataTables config next to "gv_datatables_data" in the page."""
    at = page.find("gv_datatables_data")
    if at < 0:
        raise ValueError("no WARN table on the Georgia page")
    window = page[max(0, at - 600):at + 2500]

    def field(name):
        m = re.search(rf'"{name}"\s*:\s*"?([^",}}]*)', window)
        return m.group(1) if m else ""

    state = re.search(r'"embed_state"\s*:\s*"([^"]+)"', page)
    form = {"action": "gv_datatables_data", "view_id": field("view_id"), "post_id": field("post_id"),
            "embed": field("embed"), "nonce": field("nonce"), "getData": "true",
            "shortcode_atts[id]": field("view_id"), "shortcode_atts[embed_state]": state.group(1) if state else ""}
    if not form["nonce"] or not form["view_id"]:
        raise ValueError("the Georgia table's settings weren't found")
    return form


def rfc_allows(robots: str, path: str, agent: str = "freshjobsbot") -> bool:
    """robots.txt as RFC 9309 reads it: of the groups for our agent (else "*"), the longest matching rule wins and
    Allow wins a tie. Python's RobotFileParser takes the first match instead, so WordPress's usual
    "Disallow: /wp-admin/" then "Allow: /wp-admin/admin-ajax.php" came out as disallowed."""
    groups: dict[str, list[tuple[str, str]]] = {}
    agents: list[str] = []
    in_rules = False
    for raw in robots.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (x.strip() for x in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(value.lower())
        elif key in ("allow", "disallow"):
            in_rules = True
            for a in agents:
                groups.setdefault(a, []).append((key, value))
    rules = groups.get(agent) or groups.get("*") or []
    best = ("allow", "")
    for kind, pattern in rules:
        if not pattern:
            continue
        regex = re.escape(pattern).replace(r"\*", ".*")
        if regex.endswith(r"\$"):
            regex = regex[:-2] + "$"
        if re.match(regex, path) and (len(pattern) > len(best[1]) or (len(pattern) == len(best[1]) and kind == "allow")):
            best = (kind, pattern)
    return best[0] == "allow"


async def read_georgia(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, GA_PAGE)).text
    form = ga_form(page)
    robots = await client.get("https://www.tcsg.edu/robots.txt")
    if robots.status_code == 200 and not rfc_allows(robots.text, "/wp-admin/admin-ajax.php"):
        raise ValueError("robots.txt disallows the Georgia table")
    rows, start = [], 0
    while start < 5000:
        await asyncio.sleep(GA_DELAY)
        r = await client.post(GA_AJAX, data={**form, "draw": "1", "start": str(start), "length": "500"})
        r.raise_for_status()
        data = r.json().get("data") or []
        for d in data:
            if isinstance(d, list):  # a big page comes back as plain arrays
                d = {str(i): v for i, v in enumerate(d)}
            link = re.search(r'href="([^"]+)"', str(d.get("0", "")))
            rows.append({"company": html.unescape(re.sub(r"<[^>]+>", "", str(d.get("1", "")))).strip(), "place": "",
                         "notice_date": _date(d.get("2")), "effective_date": None, "employees": _int(d.get("3")),
                         "kind": "", "source_url": link.group(1).replace("\\/", "/") if link else GA_PAGE})
        if len(data) < 500:
            break
        start += 500
    return rows


WA_PAGE = "https://esd.wa.gov/employer-requirements/layoffs-and-closures/warn"
WA_FRAME = "https://fortress.wa.gov/esd/file/WARN/Public/SearchWARN.aspx"
WA_MAX_PAGES = 120


def _hidden_fields(page: str) -> dict[str, str]:
    return {m.group(1): html.unescape(m.group(2)) for m in
            re.finditer(r'<input[^>]*name="(__[A-Z]+)"[^>]*value="([^"]*)"', page)}


async def read_washington(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Washington ESD's public search table (15 rows a page, paged by the form's own postback), read until a page
    holds only notices older than the cutoff."""
    rows, page_no, first_rows = [], 1, set()
    page = (await _get(client, WA_FRAME)).text
    while True:
        got = table_rows(page, "company")
        key = tuple(tuple(r.values()) for r in got[:2])
        if not got or key in first_rows:
            break
        first_rows.add(key)
        recent = False
        for r in got:
            received = _date(_pick(r, "received"))
            recent |= bool(received and received >= _cutoff(today))
            rows.append({"company": _pick(r, "company"), "place": _pick(r, "location"), "notice_date": received,
                         "effective_date": _date(_pick(r, "layoff start")), "employees": _int(_pick(r, "# of workers", "workers")),
                         "kind": " ".join(x for x in (_pick(r, "closure"), _pick(r, "type of layoff")) if x),
                         "source_url": WA_PAGE})
        page_no += 1
        if not recent or page_no > WA_MAX_PAGES:
            break
        await asyncio.sleep(1)
        form = {**_hidden_fields(page), "__EVENTTARGET": "ucPSW$gvMain", "__EVENTARGUMENT": f"Page${page_no}"}
        r = await client.post(WA_FRAME, data=form)
        r.raise_for_status()
        page = r.text
    return rows


GSI_DETAILS_MAX = 400  # notice pages read per state a refresh


async def read_gsi(client: httpx.AsyncClient, today: date, host: str) -> list[dict]:
    """A state job site run on Geographic Solutions ("/search/warn_lookups"): the list newest first, 25 a page, read
    until notices are older than the cutoff; the headcount is only on each notice's own page, read 1 s apart."""
    base = f"https://{host}/search/warn_lookups"
    rows, page_no = [], 1
    while page_no <= 60:
        url = f"{base}?commit=Search&q%5Bnotice_eq%5D=true&q%5Bs%5D=notice_on+desc&page={page_no}"
        page = (await _get(client, url)).text
        found, older = 0, False
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
            link = re.search(r'href="(/search/warn_lookups/\d+)"', tr)
            cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                     for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)]
            if not link or len(cells) < 5:
                continue
            found += 1
            notice = _date(cells[4])
            if notice and notice < _cutoff(today):
                older = True
                continue
            rows.append({"company": cells[0], "place": ", ".join(x for x in (cells[1], cells[2]) if x),
                         "notice_date": notice, "effective_date": None, "employees": None, "kind": cells[5] if len(cells) > 5 else "",
                         "source_url": f"https://{host}{link.group(1)}"})
        if not found or older:
            break
        page_no += 1
        await asyncio.sleep(1)
    for r in rows[:GSI_DETAILS_MAX]:
        await asyncio.sleep(1)
        try:
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", (await _get(client, r["source_url"])).text))
        except httpx.HTTPError:
            continue
        m = re.search(r"Number of Employees Affected\s*(\d[\d,]*)", text)
        r["employees"] = _int(m.group(1)) if m else None
    return rows


async def read_arizona(client: httpx.AsyncClient, today: date) -> list[dict]:
    return await read_gsi(client, today, "www.azjobconnection.gov")


# code -> (state name, the page people can open, reader)
STATES = {
    "CA": ("California", CA_PAGE, read_california),
    "TX": ("Texas", TX_DATASET, read_texas),
    "WA": ("Washington", WA_PAGE, read_washington),
    "VA": ("Virginia", VA_PAGE, read_virginia),
    "NJ": ("New Jersey", NJ_PAGE, read_new_jersey),
    "MD": ("Maryland", MD_PAGE, read_maryland),
    "NC": ("North Carolina", NC_PAGE.format(year=date.today().year), read_north_carolina),
    "GA": ("Georgia", GA_PAGE, read_georgia),
    "IN": ("Indiana", IN_PAGE, read_indiana),
    "UT": ("Utah", UT_PAGE, read_utah),
    "AZ": ("Arizona", "https://www.azjobconnection.gov/search/warn_lookups", read_arizona),
}


# --- saving ------------------------------------------------------------------------------------------------------

def save_state(session: Session, state: str, rows: list[dict], today: date) -> int:
    """Replace a state's notices with these rows (only notices from the last KEEP_DAYS, one per company, date and place)."""
    keep, seen = [], set()
    for r in rows:
        main, alt = names_of(r["company"])
        if not main and not alt:
            continue
        if not r["notice_date"] or r["notice_date"] < today - timedelta(days=KEEP_DAYS):
            continue
        key = (r["company"].lower(), r["notice_date"], r["place"].lower(), r["employees"])
        if key in seen:
            continue
        seen.add(key)
        main = main or alt
        keep.append(WarnNotice(state=state, first_token=main[0], name_key=" ".join(main)[:300],
                               alt_first=alt[0] if alt else "", alt_key=" ".join(alt)[:300],
                               company=r["company"][:300], place=(r["place"] or "")[:300], notice_date=r["notice_date"],
                               effective_date=r["effective_date"], employees=r["employees"], kind=(r["kind"] or "")[:80],
                               source_url=r["source_url"][:500]))
    session.execute(delete(WarnNotice).where(WarnNotice.state == state))
    session.add_all(keep)
    session.commit()
    return len(keep)


async def read_all(states: list[str] | None = None, today: date | None = None) -> dict[str, list[dict] | str]:
    """Each state's rows, or the error that stopped it."""
    from app.sources.http_util import bot_user_agent

    today = today or date.today()
    out: dict[str, list[dict] | str] = {}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True,
                                 headers={"User-Agent": bot_user_agent()}) as client:
        for code in states or list(STATES):
            try:
                out[code] = await STATES[code][2](client, today)
            except Exception as e:  # one state's failure keeps its old rows
                log.warning("WARN %s: %s", code, e)
                out[code] = f"{type(e).__name__}: {e}"[:200]
    return out


def refresh(session: Session, states: list[str] | None = None, today: date | None = None) -> dict:
    today = today or date.today()
    summary = {}
    for code, rows in asyncio.run(read_all(states, today)).items():
        if isinstance(rows, str):
            summary[code] = rows
        elif not rows:
            summary[code] = "read nothing (kept the old rows)"
        else:
            summary[code] = save_state(session, code, rows, today)
    return summary


def step(session: Session, now: datetime | None = None, force: bool = False) -> dict | str:
    """The weekly refresh, from the hourly upkeep (marker warn:<year>-W<week>, summary warn:last)."""
    now = now or datetime.now(timezone.utc)
    year, week, _ = now.isocalendar()
    marker = f"warn:{year}-W{week:02d}"
    if not force:
        if now.hour not in RUN_HOURS_UTC:
            return "not the hour"
        if session.get(ProbeCache, marker):
            return "done this week"
    summary = refresh(session, today=now.date())
    text = json.dumps(summary)[:200]
    session.merge(ProbeCache(company_key=marker, probed_at=now, found=text))
    session.merge(ProbeCache(company_key="warn:last", probed_at=now, found=text))
    session.commit()
    log.info("WARN notices refreshed: %s", summary)
    return summary


# --- lookups -----------------------------------------------------------------------------------------------------

def notices_for(session: Session, company: str, today: date | None = None, days: int = SHOW_DAYS) -> list[dict]:
    """The employer's notices of the last `days`, newest first; one entry per state, notice date and employer
    name, its sites listed together (a chain's notice names each store)."""
    tokens = name_tokens(company)
    if not tokens:
        return []
    today = today or date.today()
    since = today - timedelta(days=days)
    rows = session.scalars(select(WarnNotice).where(
        or_(WarnNotice.first_token == tokens[0], WarnNotice.alt_first == tokens[0]))).all()
    groups: dict[tuple, dict] = {}
    for n in rows:
        if not (names_match(tokens, tuple(n.name_key.split())) or (n.alt_key and names_match(tokens, tuple(n.alt_key.split())))):
            continue
        if n.notice_date and n.notice_date < since:
            continue
        employer = _SITE_SUFFIX.split(html.unescape(n.company), maxsplit=1)[0].strip()
        g = groups.setdefault((n.state, n.notice_date, employer.lower()), {
            "state": n.state, "state_name": STATES.get(n.state, (n.state,))[0], "employer": employer,
            "notice_date": n.notice_date, "effective_date": n.effective_date, "employees": 0, "sites": [],
            "kind": n.kind, "source_url": n.source_url})
        g["employees"] += n.employees or 0
        if n.place and n.place not in g["sites"]:
            g["sites"].append(n.place)
        if n.effective_date and (not g["effective_date"] or n.effective_date < g["effective_date"]):
            g["effective_date"] = n.effective_date
    return sorted(groups.values(), key=lambda g: g["notice_date"] or date.min, reverse=True)


def states_checked(session: Session) -> list[dict]:
    """The states whose notices are loaded: code, name, page link and how many notices."""
    from sqlalchemy import func

    counts = dict(session.execute(select(WarnNotice.state, func.count()).group_by(WarnNotice.state)).all())
    return [{"state": code, "name": name, "url": page, "notices": counts[code]}
            for code, (name, page, _reader) in STATES.items() if counts.get(code)]


def main() -> None:
    import argparse

    from app.db import SessionLocal, init_db

    ap = argparse.ArgumentParser(description="Read the states' WARN layoff notices.")
    ap.add_argument("--state", action="append", help="a state code (default: every state)")
    ap.add_argument("--dry-run", action="store_true", help="read and count, save nothing")
    ap.add_argument("--lookup", help="show an employer's notices instead")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    init_db()
    with SessionLocal() as s:
        if a.lookup:
            print(json.dumps(notices_for(s, a.lookup), indent=1, default=str))
        elif a.dry_run:
            for code, rows in asyncio.run(read_all(a.state)).items():
                print(code, rows if isinstance(rows, str) else f"{len(rows)} rows; e.g. {rows[:2]}")
        else:
            print(json.dumps(refresh(s, a.state), indent=1))


if __name__ == "__main__":
    main()
