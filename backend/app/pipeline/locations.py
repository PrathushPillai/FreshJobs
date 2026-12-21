"""Parse free-text job locations ("Hybrid - San Francisco, CA | Remote - Canada") into city / state / country."""

import re
from dataclasses import dataclass

from app.pipeline.filters import FOREIGN_CITIES, US_STATES, foreign_country

STATE_NAME_TO_CODE = {name: code for code, name in US_STATES.items()}

CA_PROVINCES = {
    "ON": "ontario", "BC": "british columbia", "QC": "quebec", "AB": "alberta", "MB": "manitoba",
    "NS": "nova scotia", "SK": "saskatchewan", "NB": "new brunswick", "NL": "newfoundland and labrador",
}
PROVINCE_NAME_TO_CODE = {name: code for code, name in CA_PROVINCES.items()}

# alias -> canonical country name
COUNTRIES = {
    "united states": "United States", "united states of america": "United States", "usa": "United States",
    "us": "United States", "u.s.": "United States", "u.s.a.": "United States", "america": "United States",
    "canada": "Canada", "mexico": "Mexico", "brazil": "Brazil", "argentina": "Argentina", "chile": "Chile",
    "colombia": "Colombia", "peru": "Peru", "costa rica": "Costa Rica", "uruguay": "Uruguay",
    "united kingdom": "United Kingdom", "uk": "United Kingdom", "u.k.": "United Kingdom", "england": "United Kingdom",
    "scotland": "United Kingdom", "great britain": "United Kingdom", "ireland": "Ireland", "germany": "Germany",
    "deutschland": "Germany", "france": "France", "spain": "Spain", "portugal": "Portugal", "italy": "Italy",
    "netherlands": "Netherlands", "the netherlands": "Netherlands", "belgium": "Belgium", "switzerland": "Switzerland",
    "austria": "Austria", "sweden": "Sweden", "norway": "Norway", "denmark": "Denmark", "finland": "Finland",
    "poland": "Poland", "czech republic": "Czechia", "czechia": "Czechia", "romania": "Romania", "hungary": "Hungary",
    "greece": "Greece", "ukraine": "Ukraine", "serbia": "Serbia", "bulgaria": "Bulgaria", "croatia": "Croatia",
    "estonia": "Estonia", "lithuania": "Lithuania", "latvia": "Latvia", "luxembourg": "Luxembourg",
    "turkey": "Turkey", "türkiye": "Turkey", "israel": "Israel", "united arab emirates": "United Arab Emirates",
    "uae": "United Arab Emirates", "saudi arabia": "Saudi Arabia", "qatar": "Qatar", "egypt": "Egypt",
    "south africa": "South Africa", "nigeria": "Nigeria", "kenya": "Kenya", "morocco": "Morocco",
    "india": "India", "pakistan": "Pakistan", "bangladesh": "Bangladesh", "sri lanka": "Sri Lanka",
    "singapore": "Singapore", "malaysia": "Malaysia", "indonesia": "Indonesia", "philippines": "Philippines",
    "thailand": "Thailand", "vietnam": "Vietnam", "china": "China", "hong kong": "Hong Kong", "taiwan": "Taiwan",
    "japan": "Japan", "south korea": "South Korea", "korea": "South Korea", "australia": "Australia",
    "new zealand": "New Zealand",
    # 2026-12-14: country-first lists of boards abroad ("Mauritius, Phoenix" was Arizona). Names that are also common
    # US towns (Lebanon, Jordan, Malta, Georgia, Cuba; Jamaica in Queens, NY and Bolivia, NC, which a re-check of
    # saved jobs moved abroad the same night) are left out.
    "mauritius": "Mauritius", "dominican republic": "Dominican Republic", "guatemala": "Guatemala",
    "el salvador": "El Salvador", "honduras": "Honduras", "nicaragua": "Nicaragua", "ecuador": "Ecuador",
    "paraguay": "Paraguay", "venezuela": "Venezuela",
    "trinidad and tobago": "Trinidad and Tobago", "slovakia": "Slovakia", "slovenia": "Slovenia",
    "bosnia and herzegovina": "Bosnia and Herzegovina", "north macedonia": "North Macedonia", "albania": "Albania",
    "armenia": "Armenia", "azerbaijan": "Azerbaijan", "kazakhstan": "Kazakhstan", "uzbekistan": "Uzbekistan",
    "belarus": "Belarus", "moldova": "Moldova", "cyprus": "Cyprus", "iceland": "Iceland", "tunisia": "Tunisia",
    "algeria": "Algeria", "ghana": "Ghana", "ethiopia": "Ethiopia", "uganda": "Uganda", "tanzania": "Tanzania",
    "rwanda": "Rwanda", "senegal": "Senegal", "cameroon": "Cameroon", "kuwait": "Kuwait", "bahrain": "Bahrain",
    "oman": "Oman", "nepal": "Nepal", "cambodia": "Cambodia", "macau": "Macau",
}

# city -> (state code or None, country). Used when a location names only a city.
CITIES = {
    # United States
    "new york": ("NY", "United States"), "new york city": ("NY", "United States"), "nyc": ("NY", "United States"),
    "brooklyn": ("NY", "United States"), "san francisco": ("CA", "United States"), "sf": ("CA", "United States"),
    "san jose": ("CA", "United States"), "mountain view": ("CA", "United States"), "palo alto": ("CA", "United States"),
    "menlo park": ("CA", "United States"), "sunnyvale": ("CA", "United States"), "santa clara": ("CA", "United States"),
    "cupertino": ("CA", "United States"), "redwood city": ("CA", "United States"), "san mateo": ("CA", "United States"),
    "foster city": ("CA", "United States"), "south san francisco": ("CA", "United States"), "oakland": ("CA", "United States"),
    "berkeley": ("CA", "United States"), "emeryville": ("CA", "United States"), "milpitas": ("CA", "United States"),
    "los angeles": ("CA", "United States"), "santa monica": ("CA", "United States"), "culver city": ("CA", "United States"),
    "irvine": ("CA", "United States"), "san diego": ("CA", "United States"), "sacramento": ("CA", "United States"),
    "seattle": ("WA", "United States"), "bellevue": ("WA", "United States"), "redmond": ("WA", "United States"),
    "kirkland": ("WA", "United States"), "boston": ("MA", "United States"), "cambridge": ("MA", "United States"),
    "somerville": ("MA", "United States"), "waltham": ("MA", "United States"), "austin": ("TX", "United States"),
    "dallas": ("TX", "United States"), "houston": ("TX", "United States"), "san antonio": ("TX", "United States"),
    "plano": ("TX", "United States"), "irving": ("TX", "United States"), "fort worth": ("TX", "United States"),
    "chicago": ("IL", "United States"), "denver": ("CO", "United States"), "boulder": ("CO", "United States"),
    "atlanta": ("GA", "United States"), "miami": ("FL", "United States"), "tampa": ("FL", "United States"),
    "orlando": ("FL", "United States"), "jacksonville": ("FL", "United States"), "washington": ("DC", "United States"),
    "washington dc": ("DC", "United States"), "washington d.c": ("DC", "United States"), "arlington": ("VA", "United States"),
    "reston": ("VA", "United States"), "mclean": ("VA", "United States"), "herndon": ("VA", "United States"),
    "philadelphia": ("PA", "United States"), "pittsburgh": ("PA", "United States"), "portland": ("OR", "United States"),
    "salt lake city": ("UT", "United States"), "lehi": ("UT", "United States"), "raleigh": ("NC", "United States"),
    "durham": ("NC", "United States"), "charlotte": ("NC", "United States"), "phoenix": ("AZ", "United States"),
    "scottsdale": ("AZ", "United States"), "tempe": ("AZ", "United States"), "minneapolis": ("MN", "United States"),
    "detroit": ("MI", "United States"), "ann arbor": ("MI", "United States"), "columbus": ("OH", "United States"),
    "cleveland": ("OH", "United States"), "cincinnati": ("OH", "United States"), "nashville": ("TN", "United States"),
    "st. louis": ("MO", "United States"), "kansas city": ("MO", "United States"), "indianapolis": ("IN", "United States"),
    "madison": ("WI", "United States"), "milwaukee": ("WI", "United States"), "las vegas": ("NV", "United States"),
    "baltimore": ("MD", "United States"), "new haven": ("CT", "United States"), "stamford": ("CT", "United States"),
    "jersey city": ("NJ", "United States"), "hoboken": ("NJ", "United States"), "princeton": ("NJ", "United States"),
    "honolulu": ("HI", "United States"), "bay area": ("CA", "United States"), "silicon valley": ("CA", "United States"),
    # Canada
    "toronto": ("ON", "Canada"), "ottawa": ("ON", "Canada"), "waterloo": ("ON", "Canada"), "vancouver": ("BC", "Canada"),
    "montreal": ("QC", "Canada"), "montréal": ("QC", "Canada"), "calgary": ("AB", "Canada"), "edmonton": ("AB", "Canada"),
    # Rest of the world
    "london": (None, "United Kingdom"), "manchester": (None, "United Kingdom"), "edinburgh": (None, "United Kingdom"),
    "dublin": (None, "Ireland"), "berlin": (None, "Germany"), "munich": (None, "Germany"), "hamburg": (None, "Germany"),
    "frankfurt": (None, "Germany"), "paris": (None, "France"), "amsterdam": (None, "Netherlands"),
    "madrid": (None, "Spain"), "barcelona": (None, "Spain"), "lisbon": (None, "Portugal"), "milan": (None, "Italy"),
    "zurich": (None, "Switzerland"), "zürich": (None, "Switzerland"), "geneva": (None, "Switzerland"),
    "stockholm": (None, "Sweden"), "copenhagen": (None, "Denmark"), "oslo": (None, "Norway"), "helsinki": (None, "Finland"),
    "warsaw": (None, "Poland"), "krakow": (None, "Poland"), "prague": (None, "Czechia"), "vienna": (None, "Austria"),
    "tel aviv": (None, "Israel"), "dubai": (None, "United Arab Emirates"), "bangalore": (None, "India"),
    "bengaluru": (None, "India"), "hyderabad": (None, "India"), "pune": (None, "India"), "mumbai": (None, "India"),
    "chennai": (None, "India"), "gurgaon": (None, "India"), "gurugram": (None, "India"), "noida": (None, "India"),
    "new delhi": (None, "India"), "delhi": (None, "India"), "tokyo": (None, "Japan"), "seoul": (None, "South Korea"),
    "beijing": (None, "China"), "shanghai": (None, "China"), "shenzhen": (None, "China"), "taipei": (None, "Taiwan"),
    "sydney": (None, "Australia"), "melbourne": (None, "Australia"), "auckland": (None, "New Zealand"),
    "sao paulo": (None, "Brazil"), "são paulo": (None, "Brazil"), "mexico city": (None, "Mexico"),
    "buenos aires": (None, "Argentina"), "bogota": (None, "Colombia"), "bogotá": (None, "Colombia"),
    "manila": (None, "Philippines"), "kuala lumpur": (None, "Malaysia"), "jakarta": (None, "Indonesia"),
}

# ISO codes seen in ATS location strings ("US-CA-Menlo Park", "Mohali, IND").
COUNTRY_CODES = {
    "US": "United States", "USA": "United States", "CA": "Canada", "CAN": "Canada", "GB": "United Kingdom",
    "GBR": "United Kingdom", "UK": "United Kingdom", "IE": "Ireland", "IRL": "Ireland", "DE": "Germany",
    "DEU": "Germany", "FR": "France", "FRA": "France", "NL": "Netherlands", "NLD": "Netherlands", "ES": "Spain",
    "ESP": "Spain", "PT": "Portugal", "PRT": "Portugal", "IT": "Italy", "ITA": "Italy", "PL": "Poland",
    "POL": "Poland", "CH": "Switzerland", "CHE": "Switzerland", "SE": "Sweden", "SWE": "Sweden", "NO": "Norway",
    "NOR": "Norway", "GE": "Georgia (country)", "DK": "Denmark", "DNK": "Denmark", "FI": "Finland", "FIN": "Finland", "AT": "Austria",
    "BE": "Belgium", "CZ": "Czechia", "RO": "Romania", "IL": "Israel", "ISR": "Israel", "IN": "India",
    "IND": "India", "SG": "Singapore", "SGP": "Singapore", "JP": "Japan", "JPN": "Japan", "KR": "South Korea",
    "KOR": "South Korea", "CN": "China", "CHN": "China", "TW": "Taiwan", "AU": "Australia", "AUS": "Australia",
    "NZ": "New Zealand", "BR": "Brazil", "BRA": "Brazil", "MX": "Mexico", "MEX": "Mexico", "AR": "Argentina",
    "ARG": "Argentina", "CO": "Colombia", "COL": "Colombia", "CR": "Costa Rica", "CRI": "Costa Rica",
    "CL": "Chile", "MY": "Malaysia", "MYS": "Malaysia", "PH": "Philippines", "PHL": "Philippines",
    "AE": "United Arab Emirates", "ARE": "United Arab Emirates", "ZA": "South Africa",
}
CITY_ABBREVIATIONS = {"SF": "San Francisco", "SEA": "Seattle", "CHI": "Chicago", "NYC": "New York", "LA": "Los Angeles",
                      "ATX": "Austin", "DC": "Washington", "CDMX": "Mexico City"}

# Words that describe the work arrangement or region rather than a place.
_NOISE = re.compile(
    r"\b(remote|hybrid|on-?site|in-?office|office|flexible|friendly|anywhere|headquarters|hq|mso|virtual|"
    r"multiple locations|various locations|work from home|wfh|metro(politan)?( area)?|area|greater|region|"
    r"based|first|time zones?)\b",
    re.I,
)
_REGIONS = {"emea", "apac", "latam", "amer", "americas", "europe", "north america", "asia", "global", "worldwide",
            "east coast", "west coast", "central", "western", "eastern"}
_CODE_FORM = re.compile(r"^([A-Z]{2,3})-([A-Za-z]{2,3}-)?(.+)$")  # US-CA-Menlo Park, DE-Munich-MSO, KR-Seoul


@dataclass(frozen=True)
class Place:
    city: str | None = None
    state: str | None = None
    country: str | None = None


def _clean(token: str) -> str:
    token = token.replace("(", " ").replace(")", " ")
    token = _NOISE.sub(" ", token)
    token = re.sub(r"\s+", " ", token).strip(" .:-–—/&").strip()
    # A state with its ZIP code: "Paris, TX 75460", "Dublin, OH 0755", "New Brunswick, NJ 08903".
    token = re.sub(r"^([A-Z]{2})\s+\d{3,5}(?:-\d{4})?$", r"\1", token)
    # "Remote in USA" leaves "in USA", which read as Indiana; "in" in lower case is never the state's code.
    return re.sub(r"^(in|within|across|from) ", "", token)


# Walmart's store and warehouse places: "(USA) SC ROCK HILL 06236 SAM'S CLUB", "(USA) CA PERRIS 08799 ECOMM WHSE".
_STORE_FORM = re.compile(r"^\(?USA\)?\s+([A-Z]{2})\s+([A-Z][A-Z .'-]*?[A-Z])\s+\d{3,6}(?!\w)")


def _canonical_city(city: str) -> str:
    if city.upper() in CITY_ABBREVIATIONS:
        return CITY_ABBREVIATIONS[city.upper()]
    low = city.lower()
    aliases = {"new york city": "New York", "bengaluru": "Bangalore", "washington dc": "Washington",
               "washington d.c": "Washington", "gurugram": "Gurgaon"}
    return aliases.get(low, " ".join(w.capitalize() for w in low.split()))


def _city_place(raw: str, state: str | None, country: str | None) -> Place | None:
    if raw.upper() in CITY_ABBREVIATIONS and raw.isupper():
        raw = CITY_ABBREVIATIONS[raw.upper()]
    low = raw.lower()
    if low in CITIES:
        c_state, c_country = CITIES[low]
        if country in (None, c_country):
            return Place(_canonical_city(raw), state or c_state, c_country)
    if len(raw) <= 40 and not any(ch.isdigit() for ch in raw) and low not in _REGIONS:
        return Place(raw.title() if raw.islower() else raw, state, country)
    return None


def _from_code_form(part: str) -> Place | None:
    m = _CODE_FORM.match(part.strip())
    if not m or m.group(1) not in COUNTRY_CODES:
        return None
    country = COUNTRY_CODES[m.group(1)]
    sub = (m.group(2) or "").rstrip("-").upper() or None
    rest = _clean(m.group(3).replace("-", " - "))
    us_city = CITIES.get(rest.lower())
    if not sub and m.group(1) in US_STATES and us_city and us_city[1] == "United States":
        return Place(_canonical_city(rest), m.group(1), "United States")  # "IL-Chicago": Illinois, not Israel
    state = sub if (country == "United States" and sub in US_STATES) or country == "Canada" else None
    if sub and state is None and sub in CITY_ABBREVIATIONS:  # "US-SF-HQ"
        return _city_place(sub, None, country)
    if not rest or rest.lower() in COUNTRIES:
        return Place(None, state, country)
    return _city_place(rest, state, country)


# DC however it's written: "DC", "D.C.", "D. C.", "Dist. of Columbia", "District of Colombia", also inside a longer
# token ("Washington, D.C. United States", "Washington, DC (Wharf)"), the metro area ("Washington Metro, VA Home"),
# or a DC ZIP code ("1908 L St Northwest, Washington, 20036").
_DC_MENTION = re.compile(r"\bd\.?\s?c\b|\bdist(?:rict|\.)?\s+of\s+colu?o?mbia\b|\bwashington\s+metro|\b20[0-5]\d\d\b",
                         re.I)
_DC_TOKEN = re.compile(r"^(?:d\.?\s?c\.?|dist(?:rict|\.)?\s+of\s+columbia)$", re.I)


def _washington_is_the_state(part: str, tokens: list[str]) -> bool:
    """"Washington" in a place is the state unless the place mentions DC ("Washington, DC", "Washington, Dist. of
    Columbia") or it leads and nothing that reads as a city follows ("Washington", "Washington, United States",
    "Washington, VA": a town; "Washington - 80 M Street Southeast": a street address in the capital).
    "Renton, Washington, United States" was read as Renton (no state) and Washington, DC until 2026-12-12: 18,066 open
    jobs in Washington state were filed under DC, and any two of its cities in that form were "the same place"."""
    lows = [t.lower() for t in tokens]
    if "washington" not in lows or _DC_MENTION.search(part):
        return False
    i = lows.index("washington")
    if i > 0:
        return True
    return any(t not in COUNTRIES and t not in STATE_NAME_TO_CODE and not (len(raw) == 2 and raw.upper() in US_STATES)
               and not any(ch.isdigit() for ch in raw) for t, raw in zip(lows[1:], tokens[1:]))


_ZIP_TAIL = re.compile(r"\s+\d{5}(?:-\d{4})?$")
_US_TAIL = re.compile(r"^(?:|\d{5}(?:-\d{4})?|us|usa|united states(?: of america)?)$", re.I)
# Countries whose own two-letter code is also a US state's: "Azerbaijan, AZ" and "Macau, MO" are those countries.
_OWN_CODE = {"AZ": "Azerbaijan", "MO": "Macau", "MA": "Morocco", "CO": "Colombia", "AR": "Argentina",
             "ID": "Indonesia", "IL": "Israel", "PA": "Panama", "AL": "Albania", "SD": "Sudan", "ME": "Montenegro",
             "MN": "Mongolia", "MT": "Malta", "MD": "Moldova", "LA": "Laos", "TN": "Tunisia", "GA": "Gabon",
             "NE": "Niger", "SC": "Seychelles", "KY": "Cayman Islands", "DE": "Germany", "IN": "India", "CA": "Canada"}


def _state_follows(tokens: list[str], country: str) -> bool:
    """A country's name first and a US state right after it is a US town: "Mexico, MO", "Poland, OH", "Jamaica, NY",
    "Peru, Indiana 46970". Rule, not a list (2026-12-14, the user: "teach the data to behave"): adding "jamaica" to
    COUNTRIES had sent Jamaica, Queens abroad, and Mexico, Poland, Denmark, China, Chile, Peru, Brazil and Canada
    towns all read as countries. Not when the code is that country's own ("Canada, CA", "India, IN")."""
    if len(tokens) < 2 or country == "United States":  # "United States, Washington, Redmond"
        return False
    # Only "Town, ST" (a ZIP or the US may follow). A city after the region is a country-first list from a board
    # abroad: "Australia, WA, Perth", "Brazil, MA, São Luis", "Brazil, PA, Juruti" (dry run on the server).
    if any(not _US_TAIL.match(_ZIP_TAIL.sub("", t).strip()) for t in tokens[2:]):
        return False
    nxt = _ZIP_TAIL.sub("", tokens[1]).strip()
    if len(nxt) == 2 and nxt.isupper() and nxt in US_STATES:
        return _OWN_CODE.get(nxt) != country and not (nxt in FOREIGN_CITIES and FOREIGN_CITIES[nxt][0] == country)
    # "Georgia" spelled out after a country is the country ("Poland, , Georgia", "Cyprus, , Georgia")
    return nxt.lower() in STATE_NAME_TO_CODE and nxt.lower() != "georgia"


def _parse_part(part: str) -> list[Place]:
    if (m := _STORE_FORM.match(part.strip())) and m.group(1) in US_STATES:
        return [Place(_canonical_city(m.group(2)), m.group(1), "United States")]
    pieces = [p for p in re.split(r",\s*|\.\s+(?=[A-Z]{2}-)", part) if p.strip()]
    if pieces and all(_CODE_FORM.match(p.strip()) for p in pieces):  # "US-SF-HQ, US-SEA"
        codes = [_CODE_FORM.match(p.strip()).group(1) for p in pieces]
        if any(c in US_STATES and c not in COUNTRY_CODES for c in codes):
            # State-first: "NY-New York, TX-Frisco, DE-Greenville" (DE is Delaware here, not Germany).
            return [Place(_canonical_city(_clean(m.group(3))), m.group(1), "United States")
                    for p in pieces if (m := _CODE_FORM.match(p.strip())) and m.group(1) in US_STATES and _clean(m.group(3))]
        return [pl for p in pieces if (pl := _from_code_form(p))]
    is_remote = "remote" in part.lower()
    tokens = [_clean(t) for t in re.split(r",|\s[-–—]\s|\s/\s|:|\s&\s", part)]
    tokens = [t for t in tokens if t]
    washington_state = _washington_is_the_state(part, tokens)
    state = country = None
    leftovers = []
    for i, raw in enumerate(tokens):
        low = raw.lower()
        if low in COUNTRIES and not (low == "us" and raw != raw.upper()) and not (
                i == 0 and _state_follows(tokens, COUNTRIES[low])):
            country = COUNTRIES[low]
        elif len(raw) == 2 and i > 0 and country is None and (
                foreign := next((f for t in tokens[:i] if (f := foreign_country(t, raw))), None)):
            # Any earlier token: "Bangalore, KA, IN" and "Chennai, Chennai-MRV, IN" (SuccessFactors) put a region
            # between the city and the country's code.
            country = foreign  # "Hyderabad, IN" is India, not Indiana (filters.FOREIGN_CITIES)
        elif len(raw) == 2 and raw.upper() in US_STATES and (raw.isupper() or i > 0) and country in (None, "United States"):
            state, country = raw.upper(), "United States"
        elif _DC_TOKEN.match(raw) and country in (None, "United States"):
            state, country = "DC", "United States"  # "Washington, D.C." (not a city called "D.C")
        elif low in STATE_NAME_TO_CODE and (low not in CITIES or (low == "washington" and (is_remote or washington_state))):
            state, country = STATE_NAME_TO_CODE[low], country or "United States"
        elif len(raw) == 2 and raw.isupper() and raw in CA_PROVINCES and country in (None, "Canada"):
            state, country = raw, "Canada"
        elif (i == 0 and low in PROVINCE_NAME_TO_CODE and len(tokens) > 1
              and ((tokens[1].isupper() and tokens[1] in US_STATES) or tokens[1].lower() in STATE_NAME_TO_CODE)):
            leftovers.append(raw)  # "Ontario, CA" and "Ontario, California": the city in California
        elif low in PROVINCE_NAME_TO_CODE:
            state, country = PROVINCE_NAME_TO_CODE[low], "Canada"
        elif i > 0 and len(raw) == 3 and raw.isupper() and raw in COUNTRY_CODES:
            country = COUNTRY_CODES[raw]
        elif (i > 0 and i == len(tokens) - 1 and len(raw) == 2 and raw.isupper() and raw in COUNTRY_CODES
              and raw not in US_STATES and raw not in CA_PROVINCES and country is None):
            # A last two-letter code that is a country and no US state: "MX Remote Work, MX" (Farmers' SuccessFactors
            # site, 2026-12-19) was a remote US job, since nothing named a country.
            country = COUNTRY_CODES[raw]
        elif low in _REGIONS:
            continue
        elif raw == "CA" and country == "Canada":
            continue  # "Montreal, QC, CA": the country's code after its province, not a city called CA
        elif (cs := re.fullmatch(r"([A-Z]{2,3})-([A-Z]{2,3})", raw)) and cs.group(1) in COUNTRY_CODES:
            # "Denver, USA-CO, USA, 12421" (SuccessFactors): country code and state, not a city called USA-CO
            country = COUNTRY_CODES[cs.group(1)]
            if country == "United States" and cs.group(2) in US_STATES or country == "Canada" and cs.group(2) in CA_PROVINCES:
                state = cs.group(2)
        else:
            # "Fort Worth TX", "San Mateo, CA United States", "CA United States"
            m = re.match(r"^(?:(.*?)\s+)?([A-Z]{2})(?:\s+(?:united states|usa|us))?$", raw, re.I)
            # Only while no other country was found: "Montreal, QC, CA" is Quebec, Canada, not California.
            if m and m.group(2).upper() in US_STATES and (m.group(2).isupper() or m.group(1) is None)                     and country in (None, "United States"):
                state, country = m.group(2).upper(), "United States"
                if m.group(1):
                    leftovers.append(m.group(1))
                continue
            leftovers.append(raw)

    places = [p for raw in leftovers if (p := _city_place(raw, state, country))]
    if not places and (state or country):
        places = [Place(None, state, country)]
    return [Place(p.city, p.state or state, p.country or country) for p in places]


# A comma after "(XX)" separates two places only when another "City (XX)" follows: "Cordoba (CO), Argentina" keeps its
# country ("Cordoba, CO, Argentina"); splitting it made CO Colorado (code review, 2026-12-13).
_BRACKET_CODE = re.compile(r"(?<=\w)\s*\(([A-Z]{2})\)(\s*,\s*(?=[^,()|]*\([A-Z]{2}\))|\s*$)?")


_CA_PREFIX = re.compile(r"^\s*CA\s+-\s+(.+?)\s*$")
_US_PREFIX = re.compile(r"^\s*US\s+-\s+")
_PROVINCE_FIRST = re.compile(r"^(AB|BC|MB|NB|NL|NS|NT|NU|ON|PE|QC|SK|YT)\s*,\s*(.+)$")


def country_first(location: str) -> str:
    """Boards that put the country code first ("CA - ON, Toronto", "CA - Edmonton - Plant (PVC) | US - Pineville")
    mean Canada by CA, which was read as California. A "CA - " part is Canada when it names a province first, a
    Canadian city, or sits beside another Canadian or a "US - " part of the same list; it becomes "Toronto, ON,
    Canada" (a remote one "Remote, Canada"). "CA - Los Angeles" on its own stays California."""
    if not location or "CA - " not in location:
        return location or ""
    parts = re.split(r"(\s*\|\s*)", location)
    canadian_cities = FOREIGN_CITIES["CA"][1]

    def canadian(rest: str) -> bool:
        return bool(_PROVINCE_FIRST.match(rest)) or re.split(r"\s+-\s+|,", rest)[0].strip().lower() in canadian_cities

    cas = [m.group(1) for p in parts if (m := _CA_PREFIX.match(p))]
    if not cas:
        return location
    listed = any(canadian(r) for r in cas) or any(_US_PREFIX.match(p) for p in parts)
    out = []
    for p in parts:
        m = _CA_PREFIX.match(p)
        if m and (listed or canadian(m.group(1))):
            rest = m.group(1)
            if pm := _PROVINCE_FIRST.match(rest):
                p = f"{pm.group(2).strip()}, {pm.group(1)}, Canada"
            elif rest.lower().startswith("remote"):
                p = "Remote, Canada"
            else:
                city = re.split(r"\s+-\s+|\s*\(", rest)[0].strip()
                p = f"{city}, Canada"
        out.append(p)
    return "".join(out)


_REGION_THEN_COUNTRY = re.compile(
    r"^(?P<city>[^,|;]*[^\W\d_][^,|;]*?)\s*,\s*(?P<region>[A-Z]{2,3})\s*,\s*(?P<cc>[A-Z]{2,3})"
    r"(?:\s*,\s*[A-Z0-9][A-Z0-9 -]{2,9})?\s*$")


def region_then_country(location: str) -> str:
    """"City, region code, country code[, postal code]" (SAP SuccessFactors and others: "Maulburg, BW, DE, 79689",
    "Pune, MH, IN", "Perth, WA, AU", "Madrid, MD, ES", "Krakow, MA, PL, 30-701") names the country last, which was read
    as a US state: 576 German jobs sat in Delaware, Indian ones in Indiana (2026-12-15). Such a part becomes "City,
    Country". A country code that is also a US state code (IN, DE, CA...) counts only when the region before it is not
    a US state ("Carmel, IN, IN" stays alone); "City, ST, US" is the US form and is left as it is."""
    if not location or location.count(",") < 2:
        return location or ""
    parts = re.split(r"(\s*[|;]\s*)", location)
    for i, part in enumerate(parts):
        m = _REGION_THEN_COUNTRY.match(part.strip())
        if not m:
            continue
        country = COUNTRY_CODES.get(m.group("cc"))
        if not country or country == "United States":
            continue
        if m.group("region") in ("US", "USA") or (m.group("cc") in US_STATES and m.group("region") in US_STATES
                                                   and not foreign_country(m.group("city").strip(), m.group("cc"))):
            continue  # "India, US, UK" lists three countries; "Bogota, DC, CO" is Bogotá's Distrito Capital (2026-12-19)
        parts[i] = f"{m.group('city').strip()}, {country}"
    return "".join(parts)


# A language tag after a US state ("Sherman Oaks, CA (ES)": the posting is in Spanish) is no country: it made the job
# Spain (2026-12-15). Only language codes; "Perth, WA (AU)" keeps its country.
_LANGUAGE_TAG = re.compile(r"(,\s*(?:%s))\s*\((?:EN|ES|FR|DE|PT|IT|NL|JA|ZH|KO)\)(?=\s*(?:$|[|;]))"
                           % "|".join(sorted(US_STATES)))


# Georgia the country: its cities have no US namesake, so "Tbilisi, Georgia" (Teamtailor, Workable) is the country's
# code, not the US state (2026-12-20: TradingView's and SoftSwiss' Tbilisi jobs were in the US feed).
_GEORGIA_COUNTRY = re.compile(r"\b(t'?bilisi|batumi|kutaisi|rustavi)\s*,\s*georgia\b(?!\s*,\s*(?:united states|usa|us)\b)", re.I)


_EMPTY_PARTS = re.compile(r"(?:\s*,\s*,)+\s*")
# 2026-12-20 checkup: "Essen, NW, DE, 45141 +1 weitere" (a count of more places), "UK Cambridge" (country first, no
# comma), "Charlestown-MA" (a US state code after a hyphen).
_MORE_PLACES = re.compile(r"\s*\+\s*\d+\s*(?:weitere|more|others?|autres|más|mas|altri|locations?)\b.*$", re.I)
_COUNTRY_SPACE_CITY = re.compile(r"^\s*(UK|U\.K\.|England|Scotland|Ireland|Canada|India|Germany|Australia)\s+(?!(?:Only|Remote|Wide|Based)\b)([A-Z][\w'.-]+(?:\s+[A-Z][\w'.-]+)*)\s*$")
_CITY_HYPHEN_STATE = re.compile(r"^\s*([A-Z][A-Za-z .']+?)-([A-Z]{2})\s*$")


def _part_forms(part: str) -> str:
    part = _MORE_PLACES.sub("", part)
    if m := _COUNTRY_SPACE_CITY.match(part):
        return f"{m.group(2)}, {m.group(1)}"
    if (m := _CITY_HYPHEN_STATE.match(part)) and m.group(2) in US_STATES:
        from app.pipeline.filters import foreign_country
        if not foreign_country(m.group(1), m.group(2)):
            return f"{m.group(1)}, {m.group(2)}"
    return part


def bracket_codes(location: str) -> str:
    """"Tel Aviv (IL)" -> "Tel Aviv, IL", so the code is read the way "City, XX" is (a city abroad whose country code is
    also a US state code is abroad: filters.foreign_country). Several such places become separate parts: "Oslo (NO),
    Hamburg (DE)" -> "Oslo, NO | Hamburg, DE". Before, "Tel Aviv (IL)" was Illinois and "Munich (DE)" Delaware."""
    location = _EMPTY_PARTS.sub(", ", location or "")  # "Tbilisi, , Georgia" (SmartRecruiters' blank region)
    location = " | ".join(_part_forms(p) for p in re.split(r"\s*\|\s*", location)) if location else location
    location = region_then_country(country_first(location))
    location = _GEORGIA_COUNTRY.sub(r"\1, GE", location)
    location = _LANGUAGE_TAG.sub(r"\1", location)
    return _BRACKET_CODE.sub(lambda m: f", {m.group(1)}" + (" | " if (m.group(2) or "").strip() else ""), location)


def parse_locations(location: str) -> list[Place]:
    """All distinct places a job lists. Unrecognizable parts (e.g. bare "Remote") are skipped."""
    places: list[Place] = []
    for part in re.split(r"\s*[|;]\s*|\s+or\s+|\s*\n\s*", bracket_codes(location)):
        for place in _parse_part(part):
            if place not in places:
                places.append(place)
    return places
