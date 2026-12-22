"""NY State Jobs: the vacancy table, IT titles only, a new vacancy's labelled fields read once."""
import asyncio

import httpx
import respx

from app.sources import nystatejobs as n
from app.sources import ADAPTERS

TABLE = """<table class="stripedTable" id="vacancyTable"><thead><tr><th>Item #</th></tr></thead><tbody>
<tr class="odd">
  <td>231165</td>
  <td><a title="Information Technology Specialist 2 &#x28;Programming&#x29;" href="vacancyDetailsView.cfm?id=231165">Information Technology Specialist 2 &#x28;Programming&#x29;</a></td>
  <td>18</td>
  <td>12&#x2f;21&#x2f;26</td>
  <td>01&#x2f;05&#x2f;27</td>
  <td>Insurance Fund, State </td>
  <td>Albany</td>
</tr>
<tr>
  <td>231219</td>
  <td><a title="Office Assistant 2" href="vacancyDetailsView.cfm?id=231219">Office Assistant 2</a></td>
  <td>09</td><td>12&#x2f;22&#x2f;26</td><td>01&#x2f;06&#x2f;27</td>
  <td>Homeland Security and Emergency Services, Division of </td><td>Albany</td>
</tr>
<tr>
  <td>230001</td>
  <td><a title="Data Analyst 1" href="vacancyDetailsView.cfm?id=230001">Data Analyst 1</a></td>
  <td>14</td><td>12&#x2f;01&#x2f;26</td><td>12&#x2f;30&#x2f;26</td>
  <td>Health, Department of </td><td>New York</td>
</tr>
</tbody></table>"""


def _f(label, value):
    return (f'<p class="row"><span class="leftCol"><a href="/help" title="x" class="help"></a> {label}</span>'
            f'<span class="rightCol">{value}</span> </p>')


PAGE = "".join([
    _f("Agency", "Insurance Fund, State"), _f("Occupational Category", "I.T. Engineering, Sciences"),
    _f("Salary Range", "From $69964 to $88970 Annually"), _f("Telecommuting allowed?", " Yes"),
    _f("City", " Albany"), _f("State", "NY"),
    _f("Duties Description", "Maintain the NYSIF network.<br />&#x2022; Router configuration"),
    _f("Minimum Qualifications", "One year as an IT Specialist 1."),
    _f("City", " Elsewhere"),  # the contact block repeats City: the first one wins
])


def test_agency_names_read_as_employers():
    assert n.agency_name("Health, Department of ") == "NYS Department of Health"
    assert n.agency_name("Insurance Fund, State") == "NYS Insurance Fund"
    assert n.agency_name("Homeland Security and Emergency Services, Division of") == \
        "NYS Division of Homeland Security and Emergency Services"
    assert n.agency_name("State University of New York at Albany") == "State University of New York at Albany"


@respx.mock
def test_it_vacancies_are_kept_and_a_new_ones_page_read_once():
    respx.get(n.TABLE).mock(return_value=httpx.Response(200, text=TABLE))
    page = respx.get(f"{n.BASE}vacancyDetailsView.cfm?id=231165").mock(return_value=httpx.Response(200, text=PAGE))
    respx.get(f"{n.BASE}vacancyDetailsView.cfm?id=230001").mock(return_value=httpx.Response(200, text=""))
    n.REQUEST_SPACING = 0

    async def run(known):
        async with httpx.AsyncClient() as c:
            return await ADAPTERS["nystatejobs"].fetch(c, "statejobs.ny.gov", known_ids=known)

    jobs = {j.external_id: j for j in asyncio.run(run(set()))}
    assert set(jobs) == {"231165", "230001"}  # the office assistant is never saved
    it = jobs["231165"]
    assert it.title == "Information Technology Specialist 2 (Programming)"
    assert it.company_name == "NYS Insurance Fund"
    assert it.locations == ["Albany, NY, United States"]
    assert (it.pay_min, it.pay_max, it.pay_period, it.pay_currency) == (69964, 88970, "year", "USD")
    assert "Router configuration" in it.description and "One year as an IT Specialist 1." in it.description
    assert it.posted_at.date().isoformat() == "2026-12-21" and it.valid_through.date().isoformat() == "2027-01-05"
    assert jobs["230001"].locations == ["NY, United States"]  # no City field: the state
    calls = page.call_count
    again = asyncio.run(run({"231165", "230001"}))
    assert page.call_count == calls and len(again) == 2  # known vacancies come from the table alone


@respx.mock
def test_an_empty_table_fails_rather_than_closing_everything():
    respx.get(n.TABLE).mock(return_value=httpx.Response(200, text="<html>maintenance</html>"))

    async def run():
        async with httpx.AsyncClient() as c:
            return await ADAPTERS["nystatejobs"].fetch(c, "statejobs.ny.gov")

    try:
        asyncio.run(run())
    except ValueError:
        return
    raise AssertionError("an empty table must fail the fetch")
