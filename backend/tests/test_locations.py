"""Place parsing for the location filters and the US check (app/pipeline/locations.py, filters.is_us_location)."""

import pytest

from app.pipeline.locations import Place, parse_locations


@pytest.mark.parametrize("text, place, us", [
    ("Hyderabad, IN", ("Hyderabad", None, "India"), False),       # SuccessFactors' "City, country code"
    ("Bengaluru, IN", ("Bangalore", None, "India"), False),
    ("Remote - Hyderabad, IN", ("Hyderabad", None, "India"), False),
    ("Toronto, CA", ("Toronto", "ON", "Canada"), False),
    ("Berlin, DE", ("Berlin", None, "Germany"), False),
    ("Tel Aviv, IL", ("Tel Aviv", None, "Israel"), False),
    ("Indianapolis, IN", ("Indianapolis", "IN", "United States"), True),   # the US states keep their cities
    ("San Jose, CA", ("San Jose", "CA", "United States"), True),
    ("Wilmington, DE", ("Wilmington", "DE", "United States"), True),
    ("Chicago, IL", ("Chicago", "IL", "United States"), True),
])
def test_state_codes_that_are_also_country_codes(text, place, us):
    from app.pipeline.filters import is_us_location

    assert (lambda p: (p.city, p.state, p.country))(parse_locations(text)[0]) == place
    assert is_us_location(text, "remote" in text.lower()) is us


def test_a_job_in_india_and_the_us_still_counts_as_us():
    from app.pipeline.filters import is_us_location

    assert is_us_location("Hyderabad, IN | Austin, TX", False)


@pytest.mark.parametrize("text, place, us", [
    ("Bangalore, CA", ("Bangalore", None, "India"), False),        # a never-US city, whatever code follows
    ("Montreal, QC, CA", ("Montreal", "QC", "Canada"), False),      # CA after a province is Canada
    ("Montreal - QC - CA", ("Montreal", "QC", "Canada"), False),
    ("Toronto, Ontario, CA", ("Toronto", "ON", "Canada"), False),
    ("Vancouver, WA", ("Vancouver", "WA", "United States"), True),  # US namesakes stay US
    ("Berlin, NH", ("Berlin", "NH", "United States"), True),
    ("Salem, OR", ("Salem", "OR", "United States"), True),
    ("Sacramento, CA", ("Sacramento", "CA", "United States"), True),
])
def test_foreign_cities_with_other_codes_and_canadian_provinces(text, place, us):
    from app.pipeline.filters import is_us_location

    places = parse_locations(text)
    assert [(p.city, p.state, p.country) for p in places] == [place]  # no stray city called "CA"
    assert is_us_location(text, False) is us


def test_ontario_california_is_still_us():
    from app.pipeline.filters import is_us_location

    assert is_us_location("Ontario, CA", False) and not is_us_location("Toronto, Ontario, CA", False)


@pytest.mark.parametrize("text,places", [
    ("Remote in USA", [(None, None, "United States")]),  # was Indiana: "in USA" read as IN
    ("Remote - IN", [(None, "IN", "United States")]),
    ("(USA) SC ROCK HILL 06236 SAM'S CLUB", [("Rock Hill", "SC", "United States")]),  # Walmart's stores
    ("(USA) CA PERRIS 08799 ECOMM WHSE LOGISTICS", [("Perris", "CA", "United States")]),
])
def test_remote_in_usa_and_walmart_store_places(text, places):
    assert [(p.city, p.state, p.country) for p in parse_locations(text)] == places


@pytest.mark.parametrize("text,us", [
    # Abroad, though a part looks like a US state code or name (found in the US feed, 2026-11-15).
    ("Bangalore, KA, IN", False), ("Chennai, Chennai-MRV, IN", False), ("Hyderabad, TG, IN", False),
    ("Madrid, MD, Spain", False), ("Cork, CO, Ireland", False), ("Lagos, LA, Nigeria", False),
    ("Rozenburg, NH, Netherlands", False), ("Washington, England, United Kingdom", False),
    ("Remote - Colombia", False), ("Saudi Arabia - Remote", False), ("Latin America", False),
    ("Mexico - Remote | Colombia - Remote", False), ("Cambridge, Ontario", False), ("Remote (EMEA)", False),
    # US, including US places named like foreign ones.
    ("LATAM (Remote), US (Remote)", True), ("United States or Ontario, Canada", True), ("Remote in USA", True),
    ("Dublin, OH", True), ("Melbourne, Florida, US", True), ("Deming, New Mexico", True), ("Paris, TX", True),
    ("Ontario, CA", True), ("Ontario, California", True), ("Remote - North America", True),
    ("New York, NY | London, UK", True), ("(USA) OH ONTARIO 06407 SAM'S CLUB", True), ("Remote", True),
    ("Canada (Remote), United States (Remote), United Kingdom (Remote)", True), ("Remote (US, Canada & UK)", True),
    ("NY-New York, TX-Frisco, DE-Greenville", True),  # state-first: DE is Delaware here
    ("Paris, TX 75460", True), ("Dublin, OH 0755", True), ("New Brunswick, NJ 08903", True), ("IL-Chicago", True),
    ("IL-Tel Aviv", False), ("Amsterdam, NH, Netherlands", False), ("Perth, WA, Australia", False),
    ("DE-Munich-MSO", False), ("Remote, South Korea", False), ("Ontario - Remote", False), ("Remote-EU", False),
])
def test_us_feed_keeps_only_us_places(text, us):
    from app.pipeline.filters import is_us_location

    assert is_us_location(text, False) is us


@pytest.mark.parametrize("text, places", [
    # Washington state written out: was Renton with no state plus a phantom Washington, DC (2026-12-12).
    ("Renton, Washington, United States", [("Renton", "WA")]),
    ("Spokane, Washington, US", [("Spokane", "WA")]),
    ("Seattle, Washington", [("Seattle", "WA")]),
    ("United States, Washington, Redmond", [("Redmond", "WA")]),
    ("Washington - Pullman", [("Pullman", "WA")]),
    ("Remote - Washington", [(None, "WA")]),
    # The capital stays the capital.
    ("Washington, DC", [("Washington", "DC")]),
    ("Washington, D.C.", [("Washington", "DC")]),
    ("Washington D.C.", [("Washington", "DC")]),
    ("Washington, District of Columbia, United States", [("Washington", "DC")]),
    ("Washington, DC, US", [("Washington", "DC")]),
    ("Washington", [("Washington", "DC")]),
    ("Washington, United States", [("Washington", "DC")]),
    ("Washington, VA", [("Washington", "VA")]),  # a town called Washington elsewhere
    ("Washington, Dist. of Columbia, United States", [("Washington", "DC")]),
    ("Washington, D.C. 20009", [("Washington", "DC")]),
    ("Washington, DC 18th", [("Washington", "DC")]),
    ("Washington - 1053 31st Street Northwest", [("Washington", "DC")]),  # a street address in the capital
    ("1908 L St Northwest, Washington, 20036", [("Washington", "DC")]),  # a DC ZIP code
    ("Seattle Metro Area, Washington, United States", [("Seattle", "WA")]),
])
def test_washington_the_state_and_washington_dc(text, places):
    assert [(p.city, p.state) for p in parse_locations(text)] == places


def test_two_washington_state_cities_are_not_one_place():
    from app.pipeline.dedupe import same_posting

    assert not same_posting("https://a.example/1", "Renton, Washington, United States",
                            "https://a.example/2", "Bremerton, Washington, United States")


def test_fix_washington_places_re_places_only_the_misread_jobs(session):
    """scripts/fix_washington_places.py: a job saved with the old Washington, DC place gets its Washington state city;
    a job really in DC, and one whose places are already right, are left alone."""
    import importlib.util
    from pathlib import Path

    from app.models import Company, Job, JobLocation

    path = Path(__file__).resolve().parents[1] / "scripts" / "fix_washington_places.py"
    spec = importlib.util.spec_from_file_location("fix_washington_places", path)
    fix = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fix)

    board = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(board)
    session.flush()
    dc = ("Washington", "DC", "United States")

    def saved(ext, location, places):
        j = Job(company_id=board.id, external_id=ext, title="Data Engineer", location=location, url=f"https://x/{ext}",
                fingerprint=ext)
        j.places = [JobLocation(city=c, state=s, country=n) for c, s, n in places]
        session.add(j)
        return j

    renton = saved("1", "Renton, Washington, United States", [("Renton", None, None), dc])
    in_dc = saved("2", "Washington, DC", [dc])
    seattle = saved("3", "Seattle, WA", [("Seattle", "WA", "United States")])
    session.commit()

    found = fix.changes(session)
    assert [(jid, now) for jid, _, now in found] == [(renton.id, [("Renton", "WA", "United States")])]

    def write(fn):  # the test's in-memory database, not the server's retrying writer
        fn(session)
        session.commit()

    fix.apply(found, write=write)
    session.expire_all()
    assert [(p.city, p.state, p.country) for p in session.get(Job, renton.id).places] == [("Renton", "WA", "United States")]
    assert [(p.city, p.state, p.country) for p in session.get(Job, in_dc.id).places] == [dc]
    assert [(p.city, p.state) for p in session.get(Job, seattle.id).places] == [("Seattle", "WA")]
    assert fix.changes(session) == []


def test_country_codes_in_brackets_are_read_like_city_comma_code():
    """2026-12-13 audit: "Tel Aviv (IL)" was Illinois and "Munich (DE)" Delaware, in the US feed."""
    from app.pipeline.filters import is_us_location

    for loc in ("Tel Aviv (IL)", "Munich (DE)", "Toronto (CA)", "Bangalore (IN)",
                "Oslo (NO), Hamburg (DE), London (UK) or Bucharest (RO)"):
        assert not is_us_location(loc, False), loc
    for loc in ("Chicago (IL)", "San Jose (CA)", "Remote (US)", "Austin (TX), Remote", "New York, NY (Hybrid)"):
        assert is_us_location(loc, False), loc
    assert [(p.country, p.city) for p in parse_locations("Tel Aviv (IL)")] == [("Israel", "Tel Aviv")]


def test_feed_audit_2026_12_13_places_abroad():
    from app.pipeline.filters import is_us_location
    for place in ["CHEYYAR CC, Cheyyar-MSPT, IN", "Madhurantaka, IN", "Erlangen, DE"]:
        assert not is_us_location(place, False), place
    for place in ["Indianapolis, IN", "Dover, DE"]:
        assert is_us_location(place, False), place


def test_bracket_code_keeps_a_following_country():
    """Code review 2026-12-13: "Cordoba (CO), Argentina" was split into "Cordoba, CO | Argentina" (Colorado)."""
    from app.pipeline.filters import is_us_location
    from app.pipeline.locations import bracket_codes
    assert bracket_codes("Cordoba (CO), Argentina") == "Cordoba, CO, Argentina"
    assert bracket_codes("Oslo (NO), Hamburg (DE)") == "Oslo, NO | Hamburg, DE"
    for place in ["Cordoba (CO), Argentina", "Ontario (CA), Canada", "Lagos (LA), Nigeria"]:
        assert not is_us_location(place, False), place


def test_country_code_first_lists_are_canada():
    """"CA - ON, Toronto": CA is Canada when the list writes the country first (2026-12-13, read as California)."""
    from app.pipeline.filters import is_us_location

    def places(t):
        return [(p.city, p.state, p.country) for p in parse_locations(t)]

    assert places("CA - ON, Toronto | CA - Remote (Any Location)") == [("Toronto", "ON", "Canada"), (None, None, "Canada")]
    assert places("CA - Edmonton - Plant (PVC)")[0][2] == "Canada"
    assert places("CA - Calgary - Office | CA - Edmonton (Canplas) - Office")[1][:1] == ("Edmonton",)
    assert not is_us_location("CA - Ottawa", False)
    assert not is_us_location("CA - ON, Oakville | CA - QC, Montreal", False)
    assert is_us_location("CA - Clarkson - Office | US - Pineville 1 - Plant (EXT)", False)  # one US place
    # a state-first list stays California
    assert places("CA - Los Angeles") == [("Los Angeles", "CA", "United States")]
    assert is_us_location("CA - San Diego | CA - Irvine", False)


def test_country_first_lists_abroad():
    """"Mauritius, Phoenix": a board in Mauritius writes the country first (2026-12-14, read as Arizona)."""
    from app.pipeline.filters import is_us_location

    assert not is_us_location("Mauritius, Phoenix", False)
    assert not is_us_location("Remote - Ghana", False)
    assert is_us_location("Phoenix, AZ", False)
    assert is_us_location("Nederland, TX", False)  # a real US town, not the Dutch name for the Netherlands


def test_english_counties_are_abroad():
    from app.pipeline.filters import is_us_location

    assert not is_us_location("Cambridge, Cambridgeshire", False)
    assert not is_us_location("Leeds, West Yorkshire", False)
    assert is_us_location("Cambridge, Cambridgeshire | Boston, MA", False)
    assert is_us_location("Concord, New Hampshire", False)


def test_us_towns_named_like_countries_stay_us():
    from app.pipeline.filters import is_us_location

    for place in ("Jamaica, NY", "Jamaica, New York, United States", "Bolivia, NC", "Lebanon, PA", "Georgia",
                  "Mexico, MO", "Poland, OH", "Denmark, WI", "China, TX", "Norway, ME", "Peru, IL", "Canada, KY",
                  "Chile, NY", "Brazil, IN", "Mexico, New York", "Peru, Indiana 46970", "Poland, Ohio, United States"):
        assert is_us_location(place, False), place
    assert parse_locations("Mexico, MO") == [Place("Mexico", "MO", "United States")]
    # the country's own code, or a city in that country, is still abroad
    for place in ("Canada, CA", "India, IN", "Germany, DE", "Mexico City, Mexico", "Toronto, Canada", "Mexico",
                  "Australia, WA, Perth", "Brazil, MA, São Luis", "Brazil, PA, Juruti", "Azerbaijan, AZ", "Macau, MO",
                  "Germany, Hamburg", "Poland, , Georgia", "Cyprus, Georgia"):
        assert not is_us_location(place, False), place


def test_city_region_code_country_code_is_that_country():
    # 2026-12-15: "City, region, ISO country" read the country as a US state (576 German jobs in Delaware).
    from app.pipeline.filters import is_us_location
    from app.pipeline.locations import parse_locations
    abroad = {
        "Maulburg, BW, DE, 79689": "Germany", "Pune, MH, IN": "India", "Hyderabad, TG, IN": "India",
        "Perth, WA, AU": "Australia", "Welshpool, WA, AU, 6106": "Australia", "Madrid, MD, ES": "Spain",
        "Krakow, MA, PL, 30-701": "Poland",
    }
    for text, country in abroad.items():
        assert not is_us_location(text, False), text
        assert {p.country for p in parse_locations(text)} == {country}, text
    for text in ("Wilmington, DE, 19801", "Portland, OR, US", "Carmel, IN, IN", "Ontario, CA",
                 "Los Angeles, CA, US, 90001", "Denver, USA-CO, USA, 12421"):
        assert is_us_location(text, False), text
    assert is_us_location("Austin, TX | Pune, MH, IN", False)
    assert is_us_location("India, US,UK", False)


def test_a_language_tag_after_a_us_state_is_not_a_country():
    from app.pipeline.filters import is_us_location
    assert is_us_location("Sherman Oaks, CA (ES)", False)
    assert is_us_location("Austin, TX (FR) | Boston, MA", False)
    assert not is_us_location("Munich (DE)", False)
    assert not is_us_location("Perth, WA (AU)", False)


def test_a_last_two_letter_country_code_that_is_no_us_state_is_abroad():
    # 2026-12-19: "MX Remote Work, MX" (Farmers Group's Mexican remote jobs) was in the US feed.
    from app.pipeline.filters import is_us_location
    assert not is_us_location("MX Remote Work, MX", True)
    assert not is_us_location("Manila, PH", False)
    for place in ("Omaha, NE", "Wilmington, DE", "Indianapolis, IN", "Remote, US"):
        assert is_us_location(place, "Remote" in place), place


def test_bogota_distrito_capital_and_remote_regions_abroad():
    from app.pipeline.filters import foreign_region
    from app.pipeline.locations import parse_locations
    assert [(p.country, p.city) for p in parse_locations("Bogota, DC, CO")] == [("Colombia", "Bogota")]
    assert [(p.country, p.state) for p in parse_locations("Bogota, NJ")] == [("United States", "NJ")]
    assert foreign_region("Europe") == "Europe" and foreign_region("Remote - EMEA | APAC") == "EMEA"
    for text in ("Americas | EMEA", "Remote, AMER", "Anywhere", "Remote", "Remote - US or Europe", ""):
        assert foreign_region(text) is None, text


def test_tbilisi_georgia_is_the_country_not_the_state():
    # Teamtailor's TradingView and SoftSwiss jobs in "T'bilisi, Georgia" read as the US state (2026-12-20).
    from app.pipeline.filters import is_us_location
    from app.pipeline.locations import parse_locations
    assert not is_us_location("Tbilisi, Georgia", False) and not is_us_location("T'bilisi, Georgia", False)
    assert not is_us_location("Rustavi, GE", False)
    assert parse_locations("Tbilisi, Georgia")[0].country == "Georgia (country)"
    assert is_us_location("Atlanta, Georgia", False) and is_us_location("Savannah, GA", False)


def test_feed_read_places_abroad_of_2026_12_20():
    from app.pipeline.filters import is_us_location
    for loc in ["Tbilisi, , Georgia", "בית שמש, מזרח (אזור ירושלים), IL", "Monheim, North Rhine-Westphalia, DE",
                "IN-HR-Gurgaon-US Holidays-DLF Cyber Greens",
                "Remote work throughout Bulgaria, optionally, at our location", "Pune, Maharashtra, IN"]:
        assert not is_us_location(loc, True), loc
    for loc in ["Charlotte, Mecklenburg County, NC", "Atlanta, , GA", "US-CA-Menlo Park", "Peru, IN",
                "Remote - United States", "Berlin, NH", "US-Remote, Canada"]:
        assert is_us_location(loc, False), loc


def test_checkup_of_2026_12_20_places():
    from app.pipeline.filters import is_us_location
    from app.pipeline.locations import parse_locations
    for loc in ["UK Cambridge", "Essen, NW, DE, 45141 +1 weitere", "Greater Kitchener-Cambridge-Waterloo",
                "Munich | Remote", "Remote | Munich", "Remote | EMEA"]:
        assert not is_us_location(loc, "remote" in loc.lower()), loc
    for loc in ["Charlestown-MA", "Remote", "Austin, TX | Remote", "Remote | Multiple Locations", "Boston, MA +2 more"]:
        assert is_us_location(loc, "remote" in loc.lower()), loc
    assert [(p.city, p.state) for p in parse_locations("Charlestown-MA")] == [("Charlestown", "MA")]


def test_us_territories_and_worldwide_remote_stay_in_the_us_feed():
    from app.pipeline.filters import is_us_location
    for loc in ["San Juan, PR", "Argentina (Remote) | Puerto Rico (Remote) | Mexico (Remote)", "India | Remote, Worldwide"]:
        assert is_us_location(loc, True), loc
    for loc in ["Remote, Global (excluding US)", "Remote - Europe", "Munich | Remote"]:
        assert not is_us_location(loc, True), loc


def test_indonesian_provinces_are_abroad_even_with_a_state_like_code():
    from app.pipeline.filters import is_us_location

    assert not is_us_location("Cileungsi, Jawa Barat West Java, ID", False)
    assert is_us_location("Boise, ID", False) and is_us_location("Java, NY", False)
