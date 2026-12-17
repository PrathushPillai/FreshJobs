"""WARN layoff notices (app/warn.py) and the job panel's company report (app/company_report.py)."""

import asyncio
import io
from datetime import date, datetime, timezone

import httpx
import respx

from tests.test_api import client  # noqa: F401  (a fixture)

from app import warn
from app.company_report import flags_and_questions, review_links
from app.models import ProbeCache, WarnNotice

TODAY = date(2026, 12, 15)


def test_names_cut_a_site_suffix_and_keep_a_dba_name():
    assert warn.names_of("Blue Shield of California - Oakland") == (("blue", "shield", "of", "california"), ())
    assert warn.names_of("Save Mart Supermarkets LLC dba Roseville Distribution") == (
        ("save", "mart", "supermarkets"), ("roseville", "distribution"))
    assert warn.names_of("CareFusion Resources, LLC, a subsidiary of Becton, Dickinson")[0] == ("carefusion", "resources")
    assert warn.names_of("David&rsquo;s Bridal, LLC")[0] == ("davids", "bridal")


def test_california_pdf_lines_including_a_wrapped_company_name():
    text = ("Notice Date Processed Date Effective Date Company County No. Of Employees Layoff/Closure Type Address\n"
            "07/15/2025 07/15/2025 09/15/2025 Gatan, Inc. Alameda County 96 Closure Temporary 5794 W. Las Positas Blvd.  "
            "Pleasanton CA 94588\n"
            "11/14/2024 11/14/2024 02/15/2025 Advance Stores Company, Incorporated and its subsidiary, \n"
            "Carquest Los Angeles County 12 Layoff Permanent 100 Main St  Los Angeles CA 90001\n"
            "Page 3 of 22\n")
    rows = warn.ca_pdf_rows(text, "https://edd.ca.gov/x.pdf")
    assert [(r["company"], r["employees"], r["kind"]) for r in rows] == [
        ("Gatan, Inc.", 96, "Closure Temporary"),
        ("Advance Stores Company, Incorporated and its subsidiary, Carquest", 12, "Layoff Permanent")]
    assert rows[0]["notice_date"] == date(2025, 7, 15) and rows[0]["place"].endswith("94588")


def test_california_spreadsheet_reads_the_detailed_sheet():
    import openpyxl

    wb = openpyxl.Workbook()
    wb.active.title = "Index"
    ws = wb.create_sheet("Detailed WARN Report ")
    ws.append(["WARN REPORT - 07/01/26 to 12/14/2026"])
    ws.append(["County/Parish", "Notice\nDate", "Processed\nDate", "Effective \nDate", "Company", "Layoff/\nClosure",
               "No. Of\nEmployees", "Address", "Related Industry"])
    ws.append(["San Mateo County", datetime(2026, 6, 26), datetime(2026, 7, 1), datetime(2026, 7, 29), "Genentech, Inc.",
               "Layoff Permanent", 103, "1 DNA Way  South San Francisco CA 94080", "54 Professional"])
    buf = io.BytesIO()
    wb.save(buf)
    rows = warn.ca_xlsx_rows(buf.getvalue(), "https://edd.ca.gov/warn_report1.xlsx")
    assert rows == [{"company": "Genentech, Inc.", "place": "1 DNA Way  South San Francisco CA 94080",
                     "notice_date": date(2026, 6, 26), "effective_date": date(2026, 7, 29), "employees": 103,
                     "kind": "Layoff Permanent", "source_url": "https://edd.ca.gov/warn_report1.xlsx"}]


@respx.mock
def test_texas_dataset_rows():
    respx.get(url__startswith=warn.TX_API).mock(return_value=httpx.Response(200, json=[
        {"notice_date": "2026-01-28T00:00:00.000", "job_site_name": "Amentum", "county_name": "Bowie",
         "total_layoff_number": "178", "layoff_date": "2026-03-27T00:00:00.000", "city_name": "New Boston"}]))

    async def go():
        async with httpx.AsyncClient() as c:
            return await warn.read_texas(c, TODAY)

    rows = asyncio.run(go())
    assert rows == [{"company": "Amentum", "place": "New Boston, Bowie County", "notice_date": date(2026, 1, 28),
                     "effective_date": date(2026, 3, 27), "employees": 178, "kind": "", "source_url": warn.TX_DATASET}]


def _row(company, notice, employees=10, place="Oakland", url="https://edd.ca.gov/x.pdf"):
    return {"company": company, "place": place, "notice_date": notice, "effective_date": None,
            "employees": employees, "kind": "Layoff Permanent", "source_url": url}


def test_lookup_groups_sites_matches_names_and_keeps_two_years(session):
    warn.save_state(session, "CA", [
        _row("Blue Shield of California - Oakland", date(2026, 7, 14), 70, "Oakland"),
        _row("Blue Shield of California - Long Beach", date(2026, 7, 14), 11, "Long Beach"),
        _row("Blue Shield of California", date(2023, 1, 5), 5),  # older than KEEP_DAYS: not even saved
        _row("Blue Shield of California", date(2024, 9, 1), 8),  # kept, but older than the two years shown
        _row("Metamorph Labs", date(2026, 5, 1)),
        _row("Save Mart Supermarkets LLC dba Roseville Distribution", date(2026, 2, 1), 40),
    ], TODAY)
    assert session.query(WarnNotice).count() == 5
    got = warn.notices_for(session, "Blue Shield of California", today=TODAY)
    assert len(got) == 1 and got[0]["employees"] == 81 and got[0]["sites"] == ["Oakland", "Long Beach"]
    assert got[0]["state_name"] == "California" and got[0]["source_url"].startswith("https://edd.ca.gov")
    assert len(warn.notices_for(session, "Blue Shield of California", today=TODAY, days=3 * 365)) == 2
    assert warn.notices_for(session, "Meta", today=TODAY) == []  # one word takes only generic suffixes
    assert warn.notices_for(session, "Roseville Distribution", today=TODAY)[0]["employees"] == 40  # the dba name
    assert warn.states_checked(session)[0]["state"] == "CA"


def test_a_failed_or_empty_read_keeps_a_states_old_rows(session, monkeypatch):
    warn.save_state(session, "TX", [_row("Amentum", date(2026, 1, 28))], TODAY)

    async def fake(states=None, today=None):
        return {"TX": "HTTPStatusError: 503", "CA": []}

    monkeypatch.setattr(warn, "read_all", fake)
    out = warn.step(session, now=datetime(2026, 12, 15, 7, tzinfo=timezone.utc))
    assert out["TX"].startswith("HTTPStatusError") and out["CA"].startswith("read nothing")
    assert session.query(WarnNotice).filter_by(state="TX").count() == 1
    assert session.get(ProbeCache, "warn:2026-W51") is not None
    assert warn.step(session, now=datetime(2026, 12, 16, 7, tzinfo=timezone.utc)) == "done this week"
    assert warn.step(session, now=datetime(2026, 12, 21, 15, tzinfo=timezone.utc)) == "not the hour"


class _Job:
    url = "https://jobs.example.com/1"
    no_sponsor = False
    sponsors_text = False
    employer_kind = ""
    listing_flag = None
    is_repost = False


def _facts(**kw):
    base = {"employer": "Acme", "layoffs": [], "h1b": {"filings": 0}, "uscis": None, "everify": None,
            "freshness": {"verdict": "active"}, "momentum": None}
    return {**base, **kw}


def test_flags_and_questions_come_from_the_facts_with_sources():
    layoff = {"state_name": "California", "notice_date": date(2026, 7, 14), "employees": 81,
              "source_url": "https://edd.ca.gov/x.pdf"}
    flags, questions = flags_and_questions(_Job(), _facts(layoffs=[layoff], h1b={"filings": 120},
                                                          everify={"status": "yes"}), TODAY)
    texts = [f["text"] for f in flags]
    assert texts[0].startswith("1 WARN layoff notice in the last 12 months (81 employees)")
    assert flags[0]["source"]["url"] == "https://edd.ca.gov/x.pdf"
    assert "120 certified H-1B filings" in texts and not any("E-Verify" in t for t in texts)
    assert len(questions) == 3 and "July 2026" in questions[0] and "sponsored H-1B" in questions[1]

    job = _Job()
    job.no_sponsor, job.employer_kind = True, "staffing"
    flags, questions = flags_and_questions(job, _facts(), TODAY)
    texts = [f["text"] for f in flags]
    assert "The posting rules out visa sponsorship (you need it)" in texts
    assert any("staffing firm" in t for t in texts) and any("Not found in E-Verify" in t for t in texts)
    assert "sponsorship isn't available" in questions[0] and "direct hire" in questions[1]
    assert all(f["source"] is None or f["source"]["url"].startswith("https://") for f in flags)


def test_review_links_are_searches_never_fetched():
    links = review_links("Acme & Co")
    assert [l["label"] for l in links][:3] == ["Glassdoor reviews", "Indeed company reviews", "Blind posts"]
    assert all(l["url"].startswith("https://") for l in links) and "Acme+%26+Co" in links[0]["url"]


def test_company_report_route(client, session):  # noqa: F811
    assert client.get("/api/jobs/999999/company-report").status_code == 404
    jid = client.get("/api/jobs", params={"q": "mainframe", "related": False, "hide_no_sponsor": False}).json()["items"][0]["id"]
    company = client.get(f"/api/jobs/{jid}").json()["company"]
    warn.save_state(session, "TX", [_row(f"{company} - Austin", date.today(), 55, "Austin, Travis County",
                                         warn.TX_DATASET)], date.today())
    got = client.get(f"/api/jobs/{jid}/company-report").json()
    assert got["layoffs"]["notices"][0]["employees"] == 55
    assert got["layoffs"]["states"] == [{"state": "TX", "name": "Texas", "url": warn.TX_DATASET, "notices": 1}]
    assert got["everify"]["status"] in ("not_found", "yes", "ended") and got["everify"]["source"]["url"]
    assert len(got["questions"]) == 3 and got["reviews"] and got["h1b"]["sources"]
    assert got["flags"][0]["text"].startswith("1 WARN layoff notice")


def test_numbers_dates_and_html_tables_of_the_state_pages():
    assert warn._int("1 (Remote worker in MD)") == 1 and warn._int("1,204") == 1204 and warn._int(55.0) == 55
    assert warn._date("02/01/2027 - 06/01/2027") == date(2027, 2, 1)
    assert warn._date("December 2, 2026") == date(2026, 12, 2) and warn._date("10/30/26") == date(2026, 10, 30)
    assert warn._date("2022-01-28T00:00:00.000") == date(2022, 1, 28) and warn._date("01/07//09") is None
    page = ("<table><tr><th>Notice Date</th><th>Company</th><th>Total Employees</th></tr>"
            "<tr><td>12/03/2026</td><td>Enterprise Community<br>Partners, Inc.</td><td>292</td></tr></table>"
            "<table><tr><td>other</td></tr></table>")
    rows = warn.table_rows(page, "company")
    assert rows == [{"notice date": "12/03/2026", "company": "Enterprise Community Partners, Inc.", "total employees": "292"}]
    assert warn._pick(rows[0], "total employees", "employees") == "292"


def test_robots_read_by_the_standard_longest_rule_wins():
    wordpress = "User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n\nUser-agent: *\nCrawl-Delay: 3\n"
    assert warn.rfc_allows(wordpress, "/wp-admin/admin-ajax.php")
    assert not warn.rfc_allows(wordpress, "/wp-admin/options.php")
    assert not warn.rfc_allows("User-agent: FreshJobsBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n", "/x")
    assert warn.rfc_allows("User-agent: GPTBot\nDisallow: /\n", "/x")


def test_new_jersey_archive_dates_notices_by_month_posted():
    import openpyxl

    wb = openpyxl.Workbook()
    wb.active.title = "2026 WARN Notices"
    wb.active.append(["Company", "City", "Month Posted", "Effective Date", "Workforce Affected"])
    wb.active.append(["The Fresh Market", "Montvale", "January", datetime(2026, 4, 12), 55])
    old = wb.create_sheet("2019 WARN Notices")
    old.append(["Company", "City", "Month Posted", "Effective Date", "Workforce Affected"])
    old.append(["Gone Co", "Newark", "May", datetime(2019, 6, 1), 9])
    buf = io.BytesIO()
    wb.save(buf)
    assert warn.nj_xlsx_rows(buf.getvalue(), TODAY) == [
        {"company": "The Fresh Market", "place": "Montvale", "notice_date": date(2026, 1, 1),
         "effective_date": date(2026, 4, 12), "employees": 55, "kind": "", "source_url": warn.NJ_XLSX}]


def test_georgia_form_comes_from_the_tables_own_settings():
    page = ('<script>var x={"ajax":{"url":"https:\\/\\/www.tcsg.edu\\/wp-admin\\/admin-ajax.php","type":"POST","data":'
            '{"action":"gv_datatables_data","view_id":77460,"post_id":77462,"embed":"523d5378892e","nonce":"391efa83e1",'
            '"getData":true}}};var s={"embed_state":"eyJ2IjoxLCJzaXRlIjox"};</script>')
    form = warn.ga_form(page)
    assert form["nonce"] == "391efa83e1" and form["view_id"] == "77460" and form["post_id"] == "77462"
    assert form["shortcode_atts[embed_state]"] == "eyJ2IjoxLCJzaXRlIjox" and form["embed"] == "523d5378892e"


def test_notices_without_a_date_are_not_saved(session):
    assert warn.save_state(session, "IN", [_row("Acme Widgets", None)], TODAY) == 0


@respx.mock
def test_geographic_solutions_list_newest_first_then_each_notices_headcount(monkeypatch):
    async def no_wait(_):
        return None

    monkeypatch.setattr(warn.asyncio, "sleep", no_wait)
    listing = ('<table><tr><th>Employer</th><th>City</th><th>ZIP</th><th>LWIB Area</th><th>Notice Date</th><th>WARN Type</th></tr>'
               '<tr><td><a href="/search/warn_lookups/1018">Tejo, Inc.</a></td><td>Phoenix</td><td>85034</td><td>5</td>'
               '<td>Dec 02, 2026</td><td>WARN</td></tr>'
               '<tr><td><a href="/search/warn_lookups/3">Old Co</a></td><td></td><td></td><td>8</td><td>Jan 24, 2012</td>'
               '<td>WARN</td></tr></table>')
    respx.get(url__regex=r".*/search/warn_lookups\?.*").mock(return_value=httpx.Response(200, text=listing))
    respx.get("https://az.example/search/warn_lookups/1018").mock(return_value=httpx.Response(
        200, text="<dt>Notice Date</dt><dd>Dec 02, 2026</dd><dt>Number of Employees Affected</dt><dd>76</dd>"))

    async def go():
        async with httpx.AsyncClient() as c:
            return await warn.read_gsi(c, TODAY, "az.example")

    assert asyncio.run(go()) == [{"company": "Tejo, Inc.", "place": "Phoenix, 85034", "notice_date": date(2026, 12, 2),
                                  "effective_date": None, "employees": 76, "kind": "WARN",
                                  "source_url": "https://az.example/search/warn_lookups/1018"}]


def test_pdf_lines_of_idaho_north_dakota_and_south_carolina():
    idaho = warn.idaho_rows("12/8/2026 Silgan Unicep Packaging LLC 1702 Industrial Drive Sandpoint ID 83864 120 (31 in ID) 2/6/2027\n"
                            "7/1/2026 received 7/2/2026 revised 7/8/2026 Fortrex 17365 S Cole Road Kuna ID 83634 53 7/30/2026", "u")
    assert [(r["company"], r["employees"], r["effective_date"]) for r in idaho] == [
        ("Silgan Unicep Packaging LLC", 120, date(2027, 2, 6)), ("Fortrex", 53, date(2026, 7, 30))]
    nd = warn.north_dakota_rows("Hess Corporation Minot, ND 7/21/2025 beginning 9/26/2025 111 Permanent layoffs\n"
                                "Pizza Corner Inc Valley City, ND 3/18/2016 3/20/2016 130", "u")
    assert [(r["company"], r["place"], r["employees"]) for r in nd] == [
        ("Hess Corporation", "Minot, ND", 111), ("Pizza Corner Inc", "Valley City, ND", 130)]
    sc = warn.south_carolina_rows("Saddle Creek Logistics Services Spartanburg 1/2/2026 3/5/2026 130 Permanent Layoff 21 Inland Pkwy, Duncan, SC 29651\n"
                                  "SMBC MANUBANK (JeniusBank) Statewide - Multiple Counties1/8/2026 3/10/2026 3 Permanent Layoff 277 Park Avenue", "u")
    assert [(r["company"], r["notice_date"], r["employees"], r["kind"]) for r in sc] == [
        ("Saddle Creek Logistics Services", date(2026, 1, 2), 130, "Permanent Layoff"),
        ("SMBC MANUBANK (JeniusBank)", date(2026, 1, 8), 3, "Permanent Layoff")]


def test_pennsylvania_accordions_and_excel_serial_dates():
    page = ('<h2 class="cmp-accordion__main-heading--large">2026</h2>'
            '<span class="cmp-accordion__title">December</span>'
            '<div class="cmp-accordion__item" data-cmp-data-layer="{&#34;x&#34;:&#34;Gap, LLC copy&#34;}">'
            '<h3><span class="cmp-accordion__title">Gap, LLC</span></h3>'
            '<div class="text"><div><p>1875 Franklin Mills Circle, Philadelphia, PA&nbsp; 19154</p>'
            '<p>COUNTY:&nbsp; Philadelphia<br />\n# AFFECTED:&nbsp; 12<br />\nEFFECTIVE DATE: 1/31/2027<br />\n'
            'CLOSURE OR LAYOFF: Closing</p></div></div></div>')
    assert warn.pennsylvania_rows(page, "u") == [
        {"company": "Gap, LLC", "place": "1875 Franklin Mills Circle, Philadelphia, PA  19154", "notice_date": date(2026, 12, 1),
         "effective_date": date(2027, 1, 31), "employees": 12, "kind": "Closing", "source_url": "u"}]
    assert warn._date(46358) == date(2026, 12, 2) and warn._date("12-04-26") == date(2026, 12, 4)


# --- files saved by hand (app/warn_files.py) and Ohio's CSV --------------------------------------------------------

def test_ohio_csv_skips_its_type_lines_and_links_each_notice():
    text = ("s,s,h,s,s,s,s,s,s\n,,,,,,,,\nCompany,Date Received,URL,City/County,Layoff/Closure,Potential Number Affected,"
            "Layoff Date,Phone Number,Union\nKroger Company,12/10/2026,https://dam.assets.ohio.gov/x/Kroger.pdf,"
            "Blue Ash/Hamilton,Layoff,6,2/1/2027,(513) 762-4802,N\n")
    rows = warn.ohio_rows(text, warn.OH_PAGE)
    assert rows == [{"company": "Kroger Company", "place": "Blue Ash/Hamilton", "notice_date": date(2026, 12, 10),
                     "effective_date": date(2027, 2, 1), "employees": 6, "kind": "Layoff",
                     "source_url": "https://dam.assets.ohio.gov/x/Kroger.pdf"}]


def test_new_york_colorado_and_minnesota_files():
    from app import warn_files

    ny = ("Index\tx\n" "Date Posted  \tDate of WARN Notice \tImpacted Site County\tBusiness Legal Name\tImpacted Site Address\t"
          "Layoff or Closure?\tDate Layoff/Closure Starts\tReason\tPermanent or Temporary Layoff?\tNumber of Affected Workers \n"
          "2026-11-30\t2026-11-06\tNew York\tWeil, Gotshal & Manges, LLP\t600 Madison Avenue  New York, NY, 10022\tClosure\t"
          "2027-02-04\tOther\tPermanent\t157\n").encode("utf-16")
    r = warn_files.ny_rows(ny)[0]
    assert (r["company"], r["notice_date"], r["effective_date"], r["employees"]) == (
        "Weil, Gotshal & Manges, LLP", date(2026, 11, 6), date(2027, 2, 4), 157)
    co = (b"Company,WARN Date,Received,Total Notified,CO Notifications,WARN Letter,NAICS,Workforce Area,Begin Date\n"
          b"TIAA  ,1/2/26,1/2/26,101,101,TIAA,52,\"Denver, RC\",3/3/26\n")
    assert warn_files.co_rows(co)[0] | {"source_url": ""} == {
        "company": "TIAA", "place": "Denver, RC", "notice_date": date(2026, 1, 2), "effective_date": date(2026, 3, 3),
        "employees": 101, "kind": "", "source_url": ""}
    mn = ('<h4>2025</h4><ul><li><a href="/deed/assets/warn-2025-nilfisk_tcm1045-1.pdf" target="_blank">Nilfisk Inc.</a>'
          '\xa0- 12/10/25 Revised</li><li><a href="/deed/assets/plant-closing-mass-layoff-warn-2026-january_tcm.pdf">'
          'January</a></li><li><a href="/deed/assets/handbook.pdf">Handbook</a></li></ul>').encode()
    assert [(r["company"], r["notice_date"], r["kind"], r["source_url"]) for r in warn_files.mn_rows(mn)] == [
        ("Nilfisk Inc.", date(2025, 12, 10), "Revised", "https://mn.gov/deed/assets/warn-2025-nilfisk_tcm1045-1.pdf")]


def test_nevada_lines_and_west_virginia_blocks(monkeypatch):
    from app import warn_files

    monkeypatch.setattr(warn_files, "pdf_text", lambda data: data.decode())
    nv = (b"Received Date Effective Date Type\n1/22/2026 3/15/2026 Layoff 1 Spirit Airlines Las Vegas Clark WARN\n"
          b"8/20/2026 unknown Closure unknown Mad Apple Las Vegas Clark Non-WARN\n"
          b"1/29/2026 3/31/2026 Layoff 1 Shell Recharge Solutions Remote Remote WARN\n")
    assert [(r["company"], r["place"], r["employees"]) for r in warn_files.nv_rows(nv)] == [
        ("Spirit Airlines", "Las Vegas, Clark County", 1), ("Mad Apple", "Las Vegas, Clark County", None),
        ("Shell Recharge Solutions", "Remote", 1)]
    wv = (b"Company Elk Run Coal Company\nAddress 31754 Coal River Rd.\nSylvester, WV 25193\nContact Information Jason\n"
          b"Region 2\nCounty Boone\nDate of Notice 10/17/24\nProjected Date 12/6/24\nClosure/Mass Layoff Idling\n"
          b"Number Affected 66\n")
    assert warn_files.wv_list_rows(wv)[0] | {"source_url": ""} == {
        "company": "Elk Run Coal Company", "place": "Sylvester, WV", "notice_date": date(2024, 10, 17),
        "effective_date": date(2024, 12, 6), "employees": 66, "kind": "", "source_url": ""}


def test_ai_read_pdf_keeps_only_employers_and_dates_in_the_text():
    from app import warn_files

    text = "Westlake\nCorporation\n330 Belden Street\nLake Charles, LA 70601 12/15/25 2/14/26 121 Petrochemical"
    answer = {"notices": [
        {"company": "Westlake Corporation", "place": "Lake Charles, LA", "notice_date": "2025-12-15",
         "effective_date": "2026-02-14", "employees": 121},
        {"company": "Invented Robotics", "place": "", "notice_date": "2025-12-15", "effective_date": "", "employees": 0},
        {"company": "Westlake Corporation", "place": "", "notice_date": "2025-11-01", "effective_date": "", "employees": 0}]}
    rows, dropped = warn_files.ai_rows(text, "https://x", ask=lambda t: answer)
    assert dropped == 2 and [(r["company"], r["notice_date"], r["employees"]) for r in rows] == [
        ("Westlake Corporation", date(2025, 12, 15), 121)]


def test_file_rows_fix_pdf_quotes_and_drop_typo_years():
    from app import warn_files

    r = warn_files._row("Dr. Reddy\ufffds Laboratories", "", "2108-11-01")
    assert r["company"] == "Dr. Reddy's Laboratories" and r["notice_date"] is None
    assert warn_files._row("*Updated* Acme, Inc.", "", "1/2/26")["company"] == "Acme, Inc."


def test_states_loaded_from_files_show_in_the_report_and_leave_the_not_read_note(client, session):  # noqa: F811
    jid = client.get("/api/jobs", params={"q": "mainframe", "related": False, "hide_no_sponsor": False}).json()["items"][0]["id"]
    company = client.get(f"/api/jobs/{jid}").json()["company"]
    warn.save_state(session, "NY", [_row(company, date.today(), 40, "New York, NY", "https://dol.ny.gov/warn-notices")],
                    date.today())
    got = client.get(f"/api/jobs/{jid}/company-report").json()["layoffs"]
    assert got["states"] == [{"state": "NY", "name": "New York", "url": "https://dol.ny.gov/warn-notices", "notices": 1}]
    assert got["notices"][0]["state_name"] == "New York"
    assert "NY" not in got["note"] and "MI" in got["note"]


def test_michigan_search_results_json_in_both_layouts():
    import json

    from app import warn_files

    new = ('<div><a class="content-title-link" href=""></a></div><div><h3>Eurofins Midwest, LLC</h3><ul>'
           '<li><strong>Site address: </strong>1 Main St, Kalamazoo, MI 49001</li><li><strong>County:</strong> Kalamazoo</li>'
           '<li><strong>Type of company action:</strong> Permanent layoff</li>'
           '<li><strong>First layoff date:</strong>&nbsp;2/4/2027</li><li><strong>Number of jobs impacted:</strong>&nbsp;71</li></ul></div>')
    old = ('<div><a class="content-title-link" href="/leo/-/media/x/2026/2026-03-30_WARN-Notice_Samaritas.pdf?rev=3f">'
           'Samaritas</a></div><div><p><strong>Type of company action:</strong> Facility closure<br />'
           '<strong>City:</strong> Grand Rapids, Michigan<br /><strong>County:</strong> Kent<br />'
           '<strong>Commencing date:</strong> 3/31/26<br /><strong>Number of jobs impacted:</strong> 58</p></div>')
    data = json.dumps({"Count": 2, "Results": [
        {"Path": "/sitecore/content/x/SearchData/2026/12/10/18/34/Eurofins", "Html": new},
        {"Path": "/sitecore/content/x/SearchData/2026/4/1/9/0/Samaritas", "Html": old}]}).encode()
    rows = warn_files.mi_rows(data)
    assert [(r["company"], r["place"], r["notice_date"], r["effective_date"], r["employees"]) for r in rows] == [
        ("Eurofins Midwest, LLC", "Kalamazoo, MI", date(2026, 12, 10), date(2027, 2, 4), 71),
        ("Samaritas", "Grand Rapids, Michigan", date(2026, 3, 30), date(2026, 3, 31), 58)]
    assert rows[1]["source_url"] == "https://www.michigan.gov/leo/-/media/x/2026/2026-03-30_WARN-Notice_Samaritas.pdf"
