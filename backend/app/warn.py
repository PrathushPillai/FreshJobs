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
from urllib.parse import unquote, urljoin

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
    if isinstance(value, (int, float)) and 20000 < value < 80000:  # an Excel serial day number
        return date(1899, 12, 30) + timedelta(days=int(value))
    text = str(value).strip()
    m = re.match(r"\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d\d-\d\d|\d\d-\d\d-\d\d(?!\d)|[A-Z][a-z]+\.? \d{1,2}, \d{4}", text)
    if m:
        text = m.group(0).replace(".", "")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%y", "%B %d, %Y", "%b %d, %Y"):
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
        # Every search key must be sent, even empty (Delaware, Kansas and Maine answer 400 otherwise).
        url = (f"{base}?utf8=%E2%9C%93&q%5Bemployer_name_cont%5D=&q%5Bmain_contact_contact_info_addresses_full_location_city_matches%5D="
               f"&q%5Bzipcode_code_start%5D=&q%5Bservice_delivery_area_id_eq%5D=&q%5Bnotice_on_gteq%5D={_cutoff(today).isoformat()}"
               f"&q%5Bnotice_on_lteq%5D=&q%5Bnotice_eq%5D=&q%5Bs%5D=notice_on+desc&commit=Search&page={page_no}")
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


def _gsi(host: str):
    async def read(client: httpx.AsyncClient, today: date) -> list[dict]:
        return await read_gsi(client, today, host)
    return read


def xlsx_rows(data: bytes, header_has: str, sheets=None) -> list[tuple[str, dict]]:
    """(sheet title, {lower-cased header: value}) for the rows under each sheet's first row that has a cell
    starting with `header_has` (title blocks above it are skipped)."""
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        if sheets and not sheets(ws.title):
            continue
        header = None
        for row in ws.iter_rows(values_only=True):
            cells = [re.sub(r"\s+", " ", str(c or "")).strip().lower() for c in row]
            if header is None:
                if any(c.startswith(header_has) for c in cells):
                    header = cells
                continue
            if any(v not in (None, "") for v in row):
                out.append((ws.title, {h: v for h, v in zip(header, row) if h}))
    return out


def _v(row: dict, *starts: str):
    for st in starts:
        for k, v in row.items():
            if k.startswith(st) and v not in (None, ""):
                return v
    return None


def _s(value) -> str:
    return html.unescape(str(value or "")).strip()


AL_PAGE = "https://workforce.alabama.gov/warn-list/"
AK_PAGE = "https://jobs.alaska.gov/RR/WARN_notices.htm"
NE_PAGE = "https://dol.nebraska.gov/ReemploymentServices/LayoffServices/LayoffsAndDownsizingWARN"


async def read_alabama(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, AL_PAGE)).text
    return [{"company": _pick(r, "company"), "place": _pick(r, "city"), "notice_date": _date(_pick(r, "initial report")),
             "effective_date": _date(_pick(r, "planned starting")), "employees": _int(_pick(r, "planned #", "planned")),
             "kind": _pick(r, "closing or layoff").rstrip(" *"), "source_url": AL_PAGE} for r in table_rows(page, "company")]


async def read_alaska(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, AK_PAGE)).text
    return [{"company": _pick(r, "company"), "place": _pick(r, "location"), "notice_date": _date(_pick(r, "notice date")),
             "effective_date": _date(_pick(r, "layoff date")), "employees": _int(_pick(r, "employees")), "kind": "",
             "source_url": AK_PAGE} for r in table_rows(page, "company")]


async def read_nebraska(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, NE_PAGE)).text
    return [{"company": _pick(r, "company"), "place": _pick(r, "location"), "notice_date": _date(_pick(r, "date")),
             "effective_date": None, "employees": _int(_pick(r, "jobs affected")), "kind": "", "source_url": NE_PAGE}
            for r in table_rows(page, "company")]


IA_PAGE = "https://workforce.iowa.gov/employers/resources/warn/notices"
IA_XLSX = "https://workforce.iowa.gov/media/3276/download?inline"


async def read_iowa(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Iowa Workforce Development's WARN log spreadsheet (since October 2021)."""
    return [{"company": _s(_v(r, "company")), "place": ", ".join(_s(x) for x in (_v(r, "city"), _v(r, "state")) if x),
             "notice_date": _date(_v(r, "notice date")), "effective_date": _date(_v(r, "layoff date")),
             "employees": _int(_v(r, "number of employees")), "kind": _s(_v(r, "notice type")), "source_url": IA_PAGE}
            for _, r in xlsx_rows((await _get(client, IA_XLSX)).content, "company")]


KY_PAGE = "https://kcc.ky.gov/Pages/News.aspx"


async def read_kentucky(client: httpx.AsyncClient, today: date) -> list[dict]:
    """The Kentucky Career Center's current CSV and its prior-years workbook (a sheet per year), both linked from
    its news page (the CSV's name carries its date)."""
    page = (await _get(client, KY_PAGE)).text
    links = [urljoin(KY_PAGE, h) for h in re.findall(r'href="([^"]*WARN%20Notices%20\d{4}/[^"]+)"', page, re.I)]
    csvs = sorted((u for u in links if u.lower().endswith(".csv")), reverse=True)
    prior = next((u for u in links if "prior" in u.lower() and u.lower().endswith(".xlsx")), None)
    rows = []
    if csvs:
        await asyncio.sleep(1)
        text = (await _get(client, csvs[0])).content.decode("utf-8-sig", errors="replace")
        for r in csv.DictReader(io.StringIO(text)):
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
            rows.append({"company": _v(r, "company: company name", "company") or "", "place": _v(r, "county") or "",
                         "notice_date": _date(_v(r, "date received")), "effective_date": _date(_v(r, "projected date")),
                         "employees": _int(_v(r, "number of employees")), "kind": _v(r, "closure or layoff") or "",
                         "source_url": KY_PAGE})
    if prior:
        await asyncio.sleep(1)
        keep_from = _cutoff(today).year
        for _, r in xlsx_rows((await _get(client, prior)).content, "date received",
                              sheets=lambda t: t.strip().isdigit() and int(t.strip()) >= keep_from):
            rows.append({"company": _s(_v(r, "company")), "place": _s(_v(r, "region")),
                         "notice_date": _date(_v(r, "date received")), "effective_date": _date(_v(r, "projected")),
                         "employees": _int(_v(r, "employees", "number of employees")), "kind": _s(_v(r, "closure")),
                         "source_url": KY_PAGE})
    if not csvs and not prior:
        raise ValueError("no WARN files linked on the Kentucky page")
    return rows


MT_PAGE = "https://wsd.dli.mt.gov/wioa/related-links/warn-notice-page"


async def read_montana(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, MT_PAGE)).text
    link = re.search(r'href="([^"]*warn[^"]*\.xlsx)"', page, re.I)
    if not link:
        raise ValueError("no spreadsheet linked on the Montana page")
    await asyncio.sleep(1)
    return [{"company": _s(_v(r, "name of company", "company")), "place": _s(_v(r, "county")),
             "notice_date": _date(_v(r, "date of notice")), "effective_date": _date(_v(r, "date of impact")),
             "employees": _int(_v(r, "number of employees")), "kind": "", "source_url": MT_PAGE}
            for _, r in xlsx_rows((await _get(client, urljoin(MT_PAGE, link.group(1)))).content, "name of company")]


HI_PAGE = "https://labor.hawaii.gov/wdc/{year}-warn-notices/"
_HI_NOTICE = re.compile(r"<p>\s*([A-Z][a-z]+\.? \d{1,2}, \d{4})\s*(?:&#8211;|\u2013|-|&ndash;)\s*<a href=\"([^\"]+)\"[^>]*>(.*?)</a>", re.S)


async def read_hawaii(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Hawaii's Workforce Development Council: a page per year listing each notice's date and its letter (the
    headcount is only in the letter, not read)."""
    rows = []
    for year in range(today.year, _cutoff(today).year - 1, -1):
        url = HI_PAGE.format(year=year)
        try:
            page = (await _get(client, url)).text
        except httpx.HTTPStatusError:
            continue
        for when, link, company in _HI_NOTICE.findall(page):
            rows.append({"company": _s(re.sub(r"<[^>]+>", "", company)), "place": "", "notice_date": _date(when),
                         "effective_date": None, "employees": None, "kind": "", "source_url": link})
        await asyncio.sleep(1)
    return rows


ID_PAGE = "https://www.labor.idaho.gov/businesses/layoff-assistance/"
_ID_ROW = re.compile(r"^(\d{1,2}/\d{1,2}/\d{4})(?:\s+(?:received|revised|updated)\s+\d{1,2}/\d{1,2}/\d{4})*\s+(.+?)\s+(\d+\s.*?)"
                     r"\s+([A-Z]{2})\s+(\d{5})\s+(?:(\d[\d,]*)\s*)?(?:\([^)]*\)\s*)?(\d{1,2}/\d{1,2}/\d{2,4})?", re.I)


def idaho_rows(text: str, source_url: str) -> list[dict]:
    """Idaho's WARN PDF: date, company, street address, city, state, ZIP, headcount, effective date on a line;
    the company is what comes before the street number."""
    rows = []
    for line in text.splitlines():
        m = _ID_ROW.match(line.strip())
        if not m:
            continue
        notice, company, address, _st, _zip, employees, effective = m.groups()
        rows.append({"company": company.strip(), "place": address.strip(), "notice_date": _date(notice),
                     "effective_date": _date(effective), "employees": _int(employees), "kind": "", "source_url": source_url})
    return rows


async def read_idaho(client: httpx.AsyncClient, today: date) -> list[dict]:
    import pypdf

    page = (await _get(client, ID_PAGE)).text
    link = re.search(r'href="([^"]*idaho[^"]*WARN[^"]*\.pdf)"', page, re.I)  # not DOL's employer guide
    if not link:
        raise ValueError("no WARN PDF linked on the Idaho page")
    url = urljoin(ID_PAGE, link.group(1))
    await asyncio.sleep(1)
    reader = pypdf.PdfReader(io.BytesIO((await _get(client, url)).content))
    return idaho_rows("\n".join(p.extract_text() or "" for p in reader.pages), url)


DC_PAGE = "https://does.dc.gov/page/industry-closings-and-layoffs-warn-notifications-{year}"


async def read_dc(client: httpx.AsyncClient, today: date) -> list[dict]:
    """DC's Department of Employment Services: a table per year ("Code Type" 1 = layoff, 2 = closure)."""
    rows = []
    for year in range(today.year, _cutoff(today).year - 1, -1):
        url = DC_PAGE.format(year=year)
        try:
            page = (await _get(client, url)).text
        except httpx.HTTPStatusError:
            continue
        for r in table_rows(page, "organization"):
            rows.append({"company": _pick(r, "organization"), "place": "Washington, DC",
                         "notice_date": _date(_pick(r, "notice date")), "effective_date": _date(_pick(r, "effective")),
                         "employees": _int(_pick(r, "number")), "kind": {"1": "Layoff", "2": "Closure"}.get(_pick(r, "code"), ""),
                         "source_url": url})
        await asyncio.sleep(1)
    return rows


RI_PAGE = "https://dlt.ri.gov/employers/worker-adjustment-and-retraining-notification-warn"


async def read_rhode_island(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, RI_PAGE)).text
    link = re.search(r'href="([^"]+\.xlsx)"', page, re.I)
    if not link:
        raise ValueError("no spreadsheet linked on the Rhode Island page")
    await asyncio.sleep(1)
    return [{"company": _s(_v(r, "company")), "place": _s(_v(r, "location")),
             "notice_date": _date(_v(r, "warn date", "date received")), "effective_date": _date(_v(r, "effective")),
             "employees": _int(_v(r, "number affected")), "kind": "Closure" if str(_v(r, "closing") or "").lower().startswith("yes") else "",
             "source_url": RI_PAGE}
            for _, r in xlsx_rows((await _get(client, urljoin(RI_PAGE, link.group(1)))).content, "company")]


SD_PAGE = "https://dlr.sd.gov/workforce_services/businesses/warn_notices.aspx"


async def read_south_dakota(client: httpx.AsyncClient, today: date) -> list[dict]:
    page = (await _get(client, SD_PAGE)).text
    return [{"company": _pick(r, "company"), "place": _pick(r, "location"), "notice_date": _date(_pick(r, "date received")),
             "effective_date": None, "employees": _int(_pick(r, "employees")), "kind": "", "source_url": SD_PAGE}
            for r in table_rows(page, "company")]


WI_PAGE = "https://dwd.wisconsin.gov/dislocatedworker/layoff-notices"


async def read_wisconsin(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Wisconsin DWD: this year's page and one per past year (/2025...), a table per month."""
    rows = []
    for i, year in enumerate(range(today.year, _cutoff(today).year - 1, -1)):
        url = WI_PAGE if i == 0 else f"{WI_PAGE}/{year}"
        try:
            page = (await _get(client, url)).text
        except httpx.HTTPStatusError:
            continue
        for r in table_rows(page, "company"):
            kind = _pick(r, "original notice type")
            rows.append({"company": _pick(r, "company"), "place": _pick(r, "city"), "notice_date": _date(_pick(r, "notice received")),
                         "effective_date": _date(_pick(r, "layoff begin")), "employees": _int(_pick(r, "affected")),
                         "kind": {"CL": "Closure", "ML": "Mass layoff", "WR": "WARN update"}.get(kind[:2].upper(), kind),
                         "source_url": url})
        await asyncio.sleep(1)
    return rows


WV_PAGE = "https://workforcewv.org/businesses/layoffs-downsizing/warn-listing/"
_WV_LINK = re.compile(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>\s*([^<]+?)\s+WARN\s+(\d{1,2})-(?:(\d{1,2})-)?(\d{2,4})\s*</a>', re.I)


async def read_west_virginia(client: httpx.AsyncClient, today: date) -> list[dict]:
    """WorkForce West Virginia lists each notice as a link "Company WARN 12-1-26" to its letter (the headcount is
    only in the scanned letter, not read)."""
    page = (await _get(client, WV_PAGE)).text
    rows = []
    for link, company, month, day, year in _WV_LINK.findall(page):
        y = int(year) + (2000 if len(year) == 2 else 0)
        try:
            when = date(y, int(month), int(day or 1))
        except ValueError:
            continue
        rows.append({"company": _s(company), "place": "", "notice_date": when, "effective_date": None, "employees": None,
                     "kind": "", "source_url": urljoin(WV_PAGE, link)})
    return rows


ND_PAGE = "https://www.jobsnd.com/sites/www/files/documents/jsnd-documents/WARN%20Notices%202015%20to%20present.pdf"
_ND_ROW = re.compile(r"^(.+?) ((?:[A-Z][a-z.'-]+ City|[A-Z][a-z.'-]+), ND|Statewide|Multiple(?: Locations)?) "
                     r"(\d{1,2}/\d{1,2}/\d{4})\s+(?:[A-Za-z]+\s+)?(\d{1,2}/\d{1,2}/\d{4})?\s*(\d[\d,]*)?")


def north_dakota_rows(text: str, source_url: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        m = _ND_ROW.match(line.strip())
        if m:
            company, place, notice, effective, employees = m.groups()
            rows.append({"company": company.strip(), "place": place, "notice_date": _date(notice),
                         "effective_date": _date(effective), "employees": _int(employees), "kind": "", "source_url": source_url})
    return rows


async def read_north_dakota(client: httpx.AsyncClient, today: date) -> list[dict]:
    import pypdf

    reader = pypdf.PdfReader(io.BytesIO((await _get(client, ND_PAGE)).content))
    return north_dakota_rows("\n".join(p.extract_text() or "" for p in reader.pages), ND_PAGE)


SC_PAGE = "https://scworks.org/employer/employer-programs/worker-adjustment-and-retraining-notification-warn-act"
SC_COUNTIES = ("Abbeville|Aiken|Allendale|Anderson|Bamberg|Barnwell|Beaufort|Berkeley|Calhoun|Charleston|Cherokee|Chester|"
               "Chesterfield|Clarendon|Colleton|Darlington|Dillon|Dorchester|Edgefield|Fairfield|Florence|Georgetown|"
               "Greenville|Greenwood|Hampton|Horry|Jasper|Kershaw|Lancaster|Laurens|Lee|Lexington|McCormick|Marion|"
               "Marlboro|Newberry|Oconee|Orangeburg|Pickens|Richland|Saluda|Spartanburg|Sumter|Union|Williamsburg|York")
_SC_ROW = re.compile(rf"^(.+?) ?((?:{SC_COUNTIES})(?:,? (?:{SC_COUNTIES}))*|Statewide[^\d]*?)\s*(\d{{1,2}}/\d{{1,2}}/\d{{4}}) "
                     r"(\d{1,2}/\d{1,2}/\d{4})? ?(\d[\d,]*)? ?(.*?(?:Layoff|Closure|Closing))? ?(.*)$")


def south_carolina_rows(text: str, source_url: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        m = _SC_ROW.match(line.strip())
        if m:
            company, county, notice, effective, employees, kind, address = m.groups()
            rows.append({"company": company.strip(), "place": (address or county or "").strip(), "notice_date": _date(notice),
                         "effective_date": _date(effective), "employees": _int(employees), "kind": (kind or "").strip(),
                         "source_url": source_url})
    return rows


async def read_south_carolina(client: httpx.AsyncClient, today: date) -> list[dict]:
    """SC Works' "Latest South Carolina WARN report", a year-to-date PDF (earlier years aren't linked)."""
    import pypdf

    page = (await _get(client, SC_PAGE)).text
    link = re.search(r'href="([^"]+\.pdf)"[^>]*>\s*Latest South Carolina WARN', page, re.I) or \
        re.search(r'href="([^"]*WARN[^"]*\.pdf)"', page, re.I)
    if not link:
        raise ValueError("no WARN report linked on the South Carolina page")
    url = urljoin(SC_PAGE, link.group(1))
    await asyncio.sleep(1)
    reader = pypdf.PdfReader(io.BytesIO((await _get(client, url)).content))
    return south_carolina_rows("\n".join(p.extract_text() or "" for p in reader.pages), url)


IL_PAGE = "https://www.illinoisworknet.com/LayoffRecovery/Pages/ArchivedWARNReports.aspx"


async def read_illinois(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Illinois workNet's monthly WARN reports: a spreadsheet a month since 2022, linked from its archive page."""
    page = (await _get(client, IL_PAGE)).text
    links = list(dict.fromkeys(urljoin(IL_PAGE, h) for h in re.findall(r'href="([^"]+\.xlsx)"', page, re.I)))
    keep = []
    for url in links:
        m = re.search(r"(20\d\d)", unquote(url).rsplit("/", 1)[-1])  # "Dec%202025": not 2020
        if not m or int(m.group(1)) >= _cutoff(today).year:
            keep.append(url)
    rows = []
    for url in keep[:48]:
        await asyncio.sleep(1)
        try:
            data = (await _get(client, url)).content
        except httpx.HTTPError:
            continue
        for _, r in xlsx_rows(data, "company name"):
            rows.append({"company": _s(_v(r, "company name")), "place": _s(_v(r, "city, state")),
                         "notice_date": _date(_v(r, "warn received")), "effective_date": _date(_v(r, "first layoff")),
                         "employees": _int(_v(r, "workers affected")), "kind": _s(_v(r, "type of event")), "source_url": url})
    if not keep:
        raise ValueError("no monthly reports linked on the Illinois page")
    return rows


FL_PAGE = "https://reactwarn.floridajobs.org/WarnList/Records?year={year}"
_FL_ROW = re.compile(r"<tr>\s*<td><b>(.*?)</b>(.*?)</td>\s*<td>(.*?)</td>\s*<td>(.*?)</td>\s*<td>(.*?)</td>", re.S)


async def read_florida(client: httpx.AsyncClient, today: date) -> list[dict]:
    """FloridaCommerce's WARN list, a table per year (100 rows a page); older years are PDFs, not read."""
    rows = []
    for year in range(today.year, _cutoff(today).year - 1, -1):
        for page_no in range(1, 30):
            url = FL_PAGE.format(year=year) + (f"&page={page_no}" if page_no > 1 else "")
            try:
                page = (await _get(client, url)).text
            except httpx.HTTPStatusError:
                break
            found = _FL_ROW.findall(page)
            for company, address, notice, layoff, employees in found:
                place = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", address))).strip()
                rows.append({"company": _s(re.sub(r"<[^>]+>", "", company)), "place": place, "notice_date": _date(notice.strip()),
                             "effective_date": _date(re.sub(r"<[^>]+>", " ", layoff).strip()), "employees": _int(employees),
                             "kind": "", "source_url": FL_PAGE.format(year=year)})
            await asyncio.sleep(1)
            if len(found) < 100 or f"page={page_no + 1}" not in page:
                break
    return rows


CT_PAGE = "https://portal.ct.gov/dol/knowledge-base/articles/employment-and-training/rapid-response/warn-notices"
CT_API = ("https://dolpublicdocumentlibrary.ct.gov/CsblrCategory/GetSpecializedData?pageSize=5000&pageIndex=1"
          "&prefix=%2Frapid_response%2Fwarn_documents%2F{year}&sortedCol=warn_document_date&module=WARN")


async def read_connecticut(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Connecticut DOL's public document library: a JSON list per year, one entry per notice letter."""
    rows = []
    for year in range(today.year, _cutoff(today).year - 1, -1):
        try:
            items = (await _get(client, CT_API.format(year=year))).json().get("blobItems") or []
        except (httpx.HTTPError, ValueError):
            continue
        for b in items:
            p = b.get("blobProperties") or {}
            rows.append({"company": _s(p.get("affected_company")), "place": _s(p.get("layoff_locations__")),
                         "notice_date": _date(p.get("warn_document_date") or p.get("warn_document_received_date")),
                         "effective_date": _date(p.get("layoff_dates") or p.get("closing_dates_")),
                         "employees": _int(p.get("number_of_impacted_workers")),
                         "kind": "Closure" if p.get("closing_dates_") else "", "source_url": CT_PAGE})
        await asyncio.sleep(1)
    return rows


OR_PAGE = "https://ccwd.hecc.oregon.gov/Layoff/WARN"
OR_DOWNLOAD = "https://ccwd.hecc.oregon.gov/Layoff/WARN/Download"


async def read_oregon(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Oregon HECC's WARN list as a spreadsheet: its download form (anti-forgery token and session cookie from the
    form page) answers with a page linking the freshly made file."""
    form_page = await _get(client, OR_DOWNLOAD)
    token = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', form_page.text)
    if not token:
        raise ValueError("no form token on the Oregon download page")
    await asyncio.sleep(1)
    r = await client.post(OR_DOWNLOAD, data={"__RequestVerificationToken": token.group(1), "WARNFormat": "xlsx",
                                             "WARNSort": "NoticeDate"}, headers={"Referer": OR_DOWNLOAD})
    r.raise_for_status()
    link = re.search(r'href="([^"]+\.xlsx)"', r.text)
    if not link:
        raise ValueError("the Oregon form gave no file link")
    await asyncio.sleep(1)
    data = (await _get(client, urljoin(OR_DOWNLOAD, link.group(1)))).content
    return [{"company": _s(_v(r, "company")), "place": _s(_v(r, "location")), "notice_date": _date(_v(r, "received")),
             "effective_date": _date(_v(r, "layoff date")), "employees": _int(_v(r, "laid off")), "kind": _s(_v(r, "layoff type")),
             "source_url": OR_PAGE} for _, r in xlsx_rows(data, "company name")]


PA_PAGE = ("https://www.pa.gov/agencies/dli/programs-services/workforce-development-home/warn-requirements/warn-notices")


def pennsylvania_rows(page: str, source_url: str = PA_PAGE) -> list[dict]:
    """PA L&I's page: years as headings, months and then notices as nested accordions; each notice's text holds
    "COUNTY:", "# AFFECTED:", "EFFECTIVE DATE:" and "CLOSURE OR LAYOFF:" lines. The notice date is the month's 1st."""
    page = re.sub(r'data-cmp-data-layer="[^"]*"', "", page)  # a second copy of the text
    years = [(m.start(), int(m.group(1))) for m in re.finditer(r"main-heading--large[^>]*>\s*(20\d\d)\s*<", page)]
    rows, month = [], None
    parts = page.split('<span class="cmp-accordion__title">')
    pos = len(parts[0])
    for part in parts[1:]:
        title = html.unescape(part.split("</span>", 1)[0]).strip()
        at = pos
        pos += len('<span class="cmp-accordion__title">') + len(part)
        if title.lower() in _MONTHS:
            month = _MONTHS[title.lower()]
            continue
        year = next((y for start, y in reversed(years) if start < at), None)
        body = re.sub(r"<br\s*/?>", "\n", part)
        text = html.unescape(re.sub(r"<[^>]+>", "\n", body)).replace("\xa0", " ")
        if "AFFECTED" not in text.upper() or not (year and month):
            continue

        def field(label):
            m = re.search(label + r"[^:\n]*:\s*([^\n]+)", text, re.I)
            return m.group(1).strip() if m else ""

        lines = [ln.strip() for ln in text.splitlines() if ln.strip() and ln.strip() != title]
        rows.append({"company": title, "place": lines[0] if lines and ":" not in lines[0] else field("COUNT"),
                     "notice_date": date(year, month, 1), "effective_date": _date(field("EFFECTIVE DATE")),
                     "employees": _int(field(r"#?\s*AFFECTED")), "kind": field("CLOSURE OR LAYOFF"), "source_url": source_url})
    return rows


async def read_pennsylvania(client: httpx.AsyncClient, today: date) -> list[dict]:
    return pennsylvania_rows((await _get(client, PA_PAGE)).text)


# code -> (state name, the page people can open, reader)
OH_CSV = "https://dam.assets.ohio.gov/raw/upload/jfs.ohio.gov/warn/WARN%20{year}/{year}-warn-notice.csv"
OH_PAGE = ("https://jfs.ohio.gov/job-workforce-services/job-programs-and-services/submit-a-warn-notice/"
           "current-public-notices-of-layoffs-and-closures")


def ohio_rows(text: str, source_url: str) -> list[dict]:
    """Ohio's yearly CSV (the table its page draws in the browser): a type line and a blank line above the
    header "Company, Date Received, URL, City/County, Layoff/Closure, Potential Number Affected, Layoff Date..."."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.lower().startswith("company,")), None)
    if start is None:
        raise ValueError("no header row in the Ohio CSV")
    rows = []
    for r in csv.DictReader(lines[start:]):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        rows.append({"company": _pick(r, "company"), "place": _pick(r, "city"), "notice_date": _date(_pick(r, "date received")),
                     "effective_date": _date(_pick(r, "layoff date")), "employees": _int(_pick(r, "potential number")),
                     "kind": _pick(r, "layoff/closure"), "source_url": _pick(r, "url") or source_url})
    return rows


async def read_ohio(client: httpx.AsyncClient, today: date) -> list[dict]:
    """Ohio ODJFS: jfs.ohio.gov answers our client 404, but the CSV its page loads sits on dam.assets.ohio.gov,
    whose robots.txt allows everything. This year's file and last year's (when it's still there)."""
    rows = []
    for year in (today.year, today.year - 1):
        try:
            text = (await _get(client, OH_CSV.format(year=year))).text
        except httpx.HTTPStatusError:
            continue
        rows += ohio_rows(text, OH_PAGE)
        await asyncio.sleep(1)
    return rows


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
    "AZ": ("Arizona", "https://www.azjobconnection.gov/search/warn_lookups", _gsi("www.azjobconnection.gov")),
    "DE": ("Delaware", "https://joblink.delaware.gov/search/warn_lookups", _gsi("joblink.delaware.gov")),
    "KS": ("Kansas", "https://www.kansasworks.com/search/warn_lookups", _gsi("www.kansasworks.com")),
    "ME": ("Maine", "https://joblink.maine.gov/search/warn_lookups", _gsi("joblink.maine.gov")),
    "AL": ("Alabama", AL_PAGE, read_alabama),
    "AK": ("Alaska", AK_PAGE, read_alaska),
    "NE": ("Nebraska", NE_PAGE, read_nebraska),
    "IA": ("Iowa", IA_PAGE, read_iowa),
    "KY": ("Kentucky", KY_PAGE, read_kentucky),
    "MT": ("Montana", MT_PAGE, read_montana),
    "HI": ("Hawaii", HI_PAGE.format(year=date.today().year), read_hawaii),
    "ID": ("Idaho", ID_PAGE, read_idaho),
    "DC": ("District of Columbia", DC_PAGE.format(year=date.today().year), read_dc),
    "RI": ("Rhode Island", RI_PAGE, read_rhode_island),
    "SD": ("South Dakota", SD_PAGE, read_south_dakota),
    "WI": ("Wisconsin", WI_PAGE, read_wisconsin),
    "VT": ("Vermont", "https://www.vermontjoblink.com/search/warn_lookups", _gsi("www.vermontjoblink.com")),
    "WV": ("West Virginia", WV_PAGE, read_west_virginia),
    "ND": ("North Dakota", ND_PAGE, read_north_dakota),
    "SC": ("South Carolina", SC_PAGE, read_south_carolina),
    "IL": ("Illinois", IL_PAGE, read_illinois),
    "FL": ("Florida", FL_PAGE.format(year=date.today().year), read_florida),
    "CT": ("Connecticut", CT_PAGE, read_connecticut),
    "OR": ("Oregon", OR_PAGE, read_oregon),
    "PA": ("Pennsylvania", PA_PAGE, read_pennsylvania),
    "OH": ("Ohio", OH_PAGE, read_ohio),
}

# States loaded from files the user saved in a browser (`app.warn_files`, imported with --from-file): name and the
# page the files came from. RI, WI and WV are also in STATES; their online read fails (Cloudflare) and keeps these rows.
FILE_STATES = {
    "NY": ("New York", "https://dol.ny.gov/warn-notices"),
    "MA": ("Massachusetts", "https://www.mass.gov/info-details/worker-adjustment-and-retraining-act-warn-weekly-report"),
    "CO": ("Colorado", "https://cdle.colorado.gov/employers/layoff-separations/layoff-warn-list"),
    "MN": ("Minnesota", "https://mn.gov/deed/business/layoff-resources/"),
    "MI": ("Michigan", "https://www.michigan.gov/leo/bureaus-agencies/wd/data-public-notices/warn-notices"),
    "TN": ("Tennessee", "https://www.tn.gov/workforce/general-resources/major-publications0/major-publications-redirect/reports.html"),
    "WI": ("Wisconsin", WI_PAGE),
    "RI": ("Rhode Island", RI_PAGE),
    "LA": ("Louisiana", "https://www.laworks.net/Downloads/Downloads_WFD.asp"),
    "NV": ("Nevada", "https://detr.nv.gov/Page/WARN"),
    "WV": ("West Virginia", WV_PAGE),
}


def state_name(code: str) -> str:
    return (STATES.get(code) or FILE_STATES.get(code) or (code,))[0]


# States whose lists can't be read openly (checked 2026-12-16): blocked by bot protection or a WAF, behind a login,
# only in a Tableau extract, a Salesforce app or PDFs with no index, or not published at all (AR keeps them
# confidential; WY has no list). Shown in the report so "no notices found" isn't read as "no layoffs".
NOT_READ = {
    "NY": "Tableau only (from a file)", "MA": "blocked (from a file)", "MI": "blocked (from a file)", "CO": "blocked (from a file)",
    "MN": "blocked (from a file)", "MO": "blocked", "LA": "robots.txt (from a file)", "MS": "site offline",
    "NV": "blocked (from a file)", "NH": "no list", "NM": "no list", "TN": "blocked (from a file)", "OK": "Salesforce app",
    "RI": "blocked (from a file)", "WV": "blocked (from a file)", "WI": "blocked (from a file)",
    "AR": "not published", "WY": "not published",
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
            "state": n.state, "state_name": state_name(n.state), "employer": employer,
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
    pages = {code: (name, page) for code, (name, page) in FILE_STATES.items()}
    pages.update({code: (name, page) for code, (name, page, _reader) in STATES.items()})
    return [{"state": code, "name": name, "url": page, "notices": counts[code]}
            for code, (name, page) in sorted(pages.items(), key=lambda kv: kv[1][0]) if counts.get(code)]


def main() -> None:
    import argparse

    from app.db import SessionLocal, init_db

    ap = argparse.ArgumentParser(description="Read the states' WARN layoff notices.")
    ap.add_argument("--state", action="append", help="a state code (default: every state)")
    ap.add_argument("--dry-run", action="store_true", help="read and count, save nothing")
    ap.add_argument("--lookup", help="show an employer's notices instead")
    ap.add_argument("--save-to", help="read and write the rows to this JSON file instead of the database")
    ap.add_argument("--from-file", help="save the rows of a --save-to file (California's EDD refuses the server's "
                                         "address, so the laptop reads it; the user's OK of 2026-12-16)")
    a = ap.parse_args()
    if a.save_to:
        out = asyncio.run(read_all(a.state))
        with open(a.save_to, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in out.items() if not isinstance(v, str)}, f, default=str)
        print({k: (v if isinstance(v, str) else len(v)) for k, v in out.items()})
        return
    logging.basicConfig(level=logging.INFO)
    init_db()
    with SessionLocal() as s:
        if a.from_file:
            with open(a.from_file, encoding="utf-8") as f:
                data = json.load(f)
            for code, rows in data.items():
                for r in rows:
                    r["notice_date"], r["effective_date"] = _date(r["notice_date"]), _date(r["effective_date"])
                print(code, save_state(s, code, rows, date.today()) if rows else "no rows (kept the old ones)")
        elif a.lookup:
            print(json.dumps(notices_for(s, a.lookup), indent=1, default=str))
        elif a.dry_run:
            for code, rows in asyncio.run(read_all(a.state)).items():
                print(code, rows if isinstance(rows, str) else f"{len(rows)} rows; e.g. {rows[:2]}")
        else:
            print(json.dumps(refresh(s, a.state), indent=1))


if __name__ == "__main__":
    main()
