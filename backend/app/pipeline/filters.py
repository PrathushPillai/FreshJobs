import re
from functools import lru_cache

from app.pipeline.search import query_variants

DEFAULT_INCLUDE = [
    "software engineer", "software developer", "swe", "backend", "back end", "frontend", "front end",
    "full stack", "fullstack", "data scientist", "data science", "data engineer", "data analyst",
    "machine learning", "ml engineer", "ai engineer", "applied scientist", "research engineer",
    "analytics engineer", "business intelligence", "platform engineer", "infrastructure engineer",
    "devops", "site reliability", "sre", "cloud engineer", "mobile engineer", "ios engineer",
    "android engineer", "new grad", "computer vision", "nlp",
]
DEFAULT_EXCLUDE = ["intern", "internship", "co-op", "contract", "sales", "recruiter", "account executive"]

US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho",
    "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky", "LA": "louisiana",
    "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan", "MN": "minnesota",
    "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york", "NC": "north carolina",
    "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania",
    "RI": "rhode island", "SC": "south carolina", "SD": "south dakota", "TN": "tennessee", "TX": "texas",
    "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia",
    "WI": "wisconsin", "WY": "wyoming", "DC": "district of columbia",
}
US_CITIES = [
    "san francisco", "new york", "nyc", "seattle", "boston", "austin", "chicago", "los angeles",
    "san jose", "mountain view", "palo alto", "menlo park", "sunnyvale", "redwood city", "san mateo",
    "denver", "atlanta", "miami", "washington", "dallas", "houston", "san diego", "pittsburgh",
    "philadelphia", "portland", "salt lake city", "raleigh", "bay area", "silicon valley", "cambridge",
]
# "City, XX" where XX is both a US state and a country's code: SuccessFactors and others write "Hyderabad, IN"
# (India), and every such job counted as Indiana, so Indian, Canadian, German and Israeli jobs showed in the US
# feed (2026-11-12, "Consultant - ServiceNow Reporting", Yash Technologies, Hyderabad, IN). Only well-known cities
# of those countries are listed, and none that also exists in that US state (Ontario, California is left out).
FOREIGN_CITIES = {
    "IN": ("India", {
        "hyderabad", "secunderabad", "bangalore", "bengaluru", "pune", "chennai", "mumbai", "navi mumbai", "thane",
        "delhi", "new delhi", "gurgaon", "gurugram", "noida", "greater noida", "kolkata", "ahmedabad", "kochi",
        "cochin", "coimbatore", "trivandrum", "thiruvananthapuram", "mohali", "chandigarh", "jaipur", "indore",
        "nagpur", "vadodara", "visakhapatnam", "vizag", "mysore", "mysuru", "bhubaneswar", "lucknow", "mangalore",
        "mangaluru", "madurai", "nashik", "surat", "goa", "panaji", "vijayawada", "warangal", "hubli", "dehradun",
        "bhopal", "raipur", "ranchi", "patna", "guwahati", "gandhinagar", "vellore", "tiruchirappalli", "trichy",
        "faridabad", "ghaziabad", "manesar", "hinjewadi", "whitefield", "gachibowli", "madhapur", "kharadi",
        "aurangabad", "rajkot", "kozhikode", "calicut", "thrissur", "nellore", "guntur", "kakinada", "salem",
        # 2026-12-13 feed audit: plants of Tech Mahindra and Sun Pharma read as Indiana
        "cheyyar", "madhurantakam", "madhurantaka", "sriperumbudur", "oragadam", "hosur", "chakan", "pithampur",
    }),
    "CA": ("Canada", {
        "toronto", "vancouver", "montreal", "montréal", "ottawa", "calgary", "edmonton", "waterloo", "kitchener",
        "mississauga", "markham", "winnipeg", "halifax", "quebec city", "québec", "burnaby", "brampton",
        "saskatoon", "regina", "oakville", "richmond hill", "vaughan", "laval", "gatineau", "guelph", "kanata",
    }),
    "DE": ("Germany", {
        "berlin", "munich", "münchen", "muenchen", "frankfurt", "frankfurt am main", "hamburg", "cologne", "köln",
        "stuttgart", "düsseldorf", "dusseldorf", "leipzig", "dresden", "nuremberg", "nürnberg", "hannover",
        "heidelberg", "karlsruhe", "bonn", "mannheim", "walldorf", "darmstadt", "aachen", "potsdam",
        "erlangen", "wolfsburg", "ingolstadt", "regensburg", "wiesbaden", "mainz", "freiburg", "bremen", "augsburg",
    }),
    "IL": ("Israel", {
        "tel aviv", "tel aviv-yafo", "jerusalem", "haifa", "herzliya", "petah tikva", "petach tikva", "ra'anana",
        "raanana", "netanya", "beer sheva", "be'er sheva", "rehovot", "yokneam", "caesarea", "kfar saba",
        "hod hasharon", "rosh haayin", "ramat gan", "airport city", "modiin", "or yehuda",
    }),
    "CO": ("Colombia", {"bogota", "bogotá", "medellin", "medellín", "cali", "barranquilla", "cartagena"}),
    "AR": ("Argentina", {"buenos aires", "cordoba", "córdoba", "rosario", "mendoza"}),
    "MA": ("Morocco", {"casablanca", "rabat", "marrakech", "tangier", "fes"}),
    "ID": ("Indonesia", {"jakarta", "bandung", "surabaya", "denpasar", "bali"}),
    "PA": ("Panama", {"panama city", "ciudad de panamá"}),
}


# Cities that are never a US place whatever state code follows them: "Bangalore, CA" (478 jobs) is India. Only
# cities with no US namesake of note (not Vancouver, WA; Berlin, NH; Salem, OR; Delhi, NY; Ottawa, IL).
NEVER_US = {city: country for country, cities in (
    ("Georgia", ("tbilisi", "t'bilisi", "batumi", "kutaisi", "rustavi")),  # "Tbilisi, Georgia" is the country
    ("India", ("hyderabad", "secunderabad", "bangalore", "bengaluru", "pune", "chennai", "mumbai", "navi mumbai",
               "gurgaon", "gurugram", "noida", "greater noida", "kolkata", "kochi", "cochin", "coimbatore",
               "trivandrum", "thiruvananthapuram", "mohali", "ahmedabad", "visakhapatnam", "bhubaneswar", "mysuru",
               "hinjewadi", "whitefield", "gachibowli", "madhapur", "cheyyar", "cheyyar cc", "madhurantakam",
               "madhurantaka", "sriperumbudur", "oragadam")),
    ("Canada", ("toronto", "montreal", "montréal", "mississauga", "brampton", "kitchener", "greater kitchener")),
    ("Israel", ("tel aviv", "tel aviv-yafo", "herzliya", "petah tikva", "petach tikva", "ra'anana", "raanana")),
    ("Germany", ("munich", "münchen", "frankfurt am main", "düsseldorf")),
    ("Colombia", ("bogotá", "medellín", "medellin")),
    ("Argentina", ("buenos aires",)),
    ("Indonesia", ("jakarta",)),
    ("Morocco", ("casablanca",)),
) for city in cities}


# A part naming one of those cities and no US state ("Greater Kitchener-Cambridge-Waterloo"): abroad.
_NEVER_US_WORD = re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(c) for c in sorted(NEVER_US, key=len, reverse=True))
                            + r")(?![a-z])", re.I)


def foreign_country(city: str, code: str) -> str | None:
    """The country for "City, XX" when XX looks like a US state code but the place isn't in the US: XX is also that
    country's code and the city one of its well-known ones (FOREIGN_CITIES: "Hyderabad, IN" -> "India"), or the
    city is never a US place (NEVER_US: "Bangalore, CA" -> "India"). Else None."""
    c, code = (city or "").strip().lower(), (code or "").upper()
    entry = FOREIGN_CITIES.get(code)
    if entry and c in entry[1]:
        return entry[0]
    return NEVER_US.get(c) if code in US_STATES else None


# "Montreal, QC, CA", "Montreal - QC - CA", "Toronto, Ontario, CA": CA after a Canadian province is Canada, not
# California. A place must come first, so "Ontario, CA" (a city in California) stays US.
_PROVINCE_THEN_CA = re.compile(r"(?:,|\s[-–]\s)\s*(?:AB|BC|MB|NB|NL|NS|NT|NU|ON|PE|QC|SK|YT|alberta|british columbia|manitoba|new brunswick|newfoundland(?: and labrador)?|nova scotia|ontario|prince edward island|qu[eé]bec|saskatchewan)\s*(?:,|\s[-–]\s)\s*CA(?![A-Za-z])", re.I)
_CITY_CODE = re.compile(r"(?:^|[-–—/(]\s*)([^,\-–—/()]+?)\s*,\s*([A-Za-z]{2})\s*(?:[,)]|$)")

# "America" alone was here too, so "Latin America" counted as the US. North America and the Americas still do (a
# remote role open across them takes US candidates).
_US_WORDS = re.compile(r"\b(united states|usa|u\.s\.a?\.?|us|north america|americas)\b", re.I)
# The country spelled out (not "US", which is also a word): enough on its own, whatever else the part lists.
_US_NAMED = re.compile(r"(?i:\b(?:united states|u\.s\.a\.?|usa)\b)|(?<![A-Za-z])US(?![A-Za-z])")  # "US" in capitals only
# Regions that never include the US: a part naming only one of these is abroad.
_FOREIGN_REGIONS = re.compile(r"\b(latin america|latam|south america|central america|emea|apac|asia|europe|eu|"
                              r"middle east|africa|oceania|anz|caribbean|nordics|dach|benelux|uk ?& ?i)\b", re.I)
# English counties with no US namesake: checked before the parsed places, since the city may share a US name
# ("Cambridge, Cambridgeshire" was Cambridge, MA, 2026-12-14). Not Hampshire (New Hampshire), Berkshire or Cheshire.
_UK_COUNTIES = re.compile(r"\b(cambridgeshire|oxfordshire|hertfordshire|buckinghamshire|bedfordshire|"
                          r"northamptonshire|warwickshire|leicestershire|nottinghamshire|derbyshire|staffordshire|"
                          r"gloucestershire|wiltshire|worcestershire|lincolnshire|lancashire|yorkshire|shropshire|"
                          r"greater london|greater manchester|west midlands)\b", re.I)
# A place written in a script the US never uses for place names (Hebrew, Arabic, Cyrillic, Greek, Thai, Devanagari,
# CJK, kana, Hangul): "בית שמש, מזרח (אזור ירושלים), IL" was Illinois (2026-12-20).
_FOREIGN_SCRIPT = re.compile("[\u0370-\u03ff\u0400-\u04ff\u0590-\u05ff\u0600-\u06ff\u0900-\u097f\u0e00-\u0e7f"
                             "\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")
# States and provinces abroad with no US namesake, written before a country code that is also a US state code:
# "Monheim, North Rhine-Westphalia, DE" was Delaware (2026-12-20). City-states (Berlin, Hamburg, Bremen) and
# Brandenburg have US namesakes and are left out.
_FOREIGN_STATES = re.compile(
    r"\b(north rhine[- ]westphalia|nordrhein[- ]westfalen|baden[- ]w[uü]rtt?emberg|bavaria|bayern|hessen|hesse|"
    r"lower saxony|niedersachsen|rhineland[- ]palatinate|rheinland[- ]pfalz|saxony[- ]anhalt|sachsen[- ]anhalt|"
    r"schleswig[- ]holstein|thuringia|th[uü]ringen|mecklenburg[- ]vorpommern|saarland|sachsen|saxony|"
    r"maharashtra|karnataka|telangana|tamil nadu|haryana|uttar pradesh|andhra pradesh|kerala|west bengal|gujarat|"
    r"rajasthan|guangdong|jiangsu|zhejiang|catalonia|catalu[nñ]a|lombardy|lombardia|[iî]le[- ]de[- ]france|"
    # Indonesian provinces: "Cileungsi, Jawa Barat West Java, ID" was Idaho (2026-12-28 feed audit)
    r"jawa (?:barat|tengah|timur)|(?:west|central|east) java|dki jakarta)\b", re.I)
# A part that starts with a country code: "IN-HR-Gurgaon-...", "DE-Munich-MSO".
_CODE_FIRST = re.compile(r"^\s*(?!USA?-)[A-Z]{2,3}-[A-Za-z]")
_STATE_CODE = re.compile(r",\s*(" + "|".join(US_STATES) + r")\b")
# "Baja California" is in Mexico, not the US state inside its name.
_STATE_NAME = re.compile(r"(?<!baja )\b(" +"|".join(US_STATES.values()) + r")\b", re.I)
_CITY = re.compile(r"\b(" + "|".join(US_CITIES) + r")\b", re.I)
_NON_US = re.compile(
    r"\b(canada|toronto|vancouver|montreal|uk|united kingdom|london|ireland|dublin|germany|berlin|munich|"
    r"france|paris|netherlands|amsterdam|spain|madrid|barcelona|poland|warsaw|india|bangalore|bengaluru|"
    r"hyderabad|pune|singapore|japan|tokyo|australia|sydney|melbourne|brazil|sao paulo|mexico|"
    r"argentina|israel|tel aviv|emea|apac|latam|europe|portugal|lisbon|sweden|stockholm|switzerland|zurich|"
    r"bulgaria|romania|ukraine|serbia|croatia|hungary|czechia|czech republic|slovakia|slovenia|greece|estonia|"
    r"latvia|lithuania|denmark|norway|finland|italy|belgium|austria|egypt|nigeria|kenya|south africa|pakistan|"
    r"bangladesh|philippines|vietnam|indonesia|malaysia|thailand|china|korea|taiwan|colombia|chile|uruguay|"
    r"costa rica|new zealand|armenia|kazakhstan|uzbekistan)\b",
    re.I,
)


_REGION_NAMES = {"latin america": "Latin America", "latam": "Latin America", "south america": "South America",
                 "central america": "Central America", "emea": "EMEA", "apac": "APAC", "asia": "Asia",
                 "europe": "Europe", "eu": "Europe", "middle east": "Middle East", "africa": "Africa",
                 "oceania": "Oceania", "anz": "Oceania", "caribbean": "Caribbean", "nordics": "Europe",
                 "dach": "Europe", "benelux": "Europe"}


def foreign_region(location: str) -> str | None:
    """The region abroad a place-less location names, when every part names only regions abroad ("Europe",
    "Remote - EMEA", "Asia | APAC"): "Europe" etc. None when any part could be the US ("Americas | EMEA", "Remote,
    AMER", "Anywhere", "Remote") or names no region."""
    if not location:
        return None
    found = None
    for part in re.split(r"\s*\|\s*|;", location):
        if not part.strip():
            continue
        m = _FOREIGN_REGIONS.search(part)
        if not m or _US_WORDS.search(part) or re.search(r"\b(amer|global|worldwide|anywhere)\b", part, re.I):
            return None
        found = found or _REGION_NAMES.get(m.group(1).lower().replace("  ", " "), m.group(1).title())
    return found


def is_us_location(location: str, remote: bool) -> bool:
    """True if at least one of the job's locations is in the US (or remote without a non-US region)."""
    if not location:
        return remote
    from app.pipeline.locations import bracket_codes

    remote_only = abroad = False
    for part in re.split(r"\s*\|\s*|;", bracket_codes(location)):
        verdict = _part_is_us(part)
        if verdict is True:
            return True
        if verdict == "remote":
            remote_only = True
        elif verdict == "abroad":
            abroad = True
    # A bare "Remote" beside places abroad is remote from there: "Munich | Remote" (2026-12-20 checkup).
    return remote_only and not abroad


# US territories are the US ("San Juan, PR"), and remote work open worldwide includes it ("India | Remote, Worldwide"):
# a list naming them is not "only abroad" (2026-12-20 places re-check).
_US_TERRITORY = re.compile(r"\b(?:puerto rico|guam|u\.?s\.? virgin islands)\b|,\s*PR\b", re.I)
_OPEN_WORLDWIDE = re.compile(r"\b(?:worldwide|anywhere|global(?:ly)?|world ?wide)\b", re.I)


def _part_is_us(part: str):
    """True (a US place), "remote" (only remote, no country), "abroad", or False (nothing recognised)."""
    from app.pipeline.locations import parse_locations

    if re.search(r"\b(?:exclud\w*|except|outside(?: of)?|not in)\s+(?:the\s+)?(?:us|u\.s\.?|usa|united states)\b", part, re.I):
        return "abroad"  # "Remote, Global (excluding US)"
    if _US_TERRITORY.search(part):
        return True
    if "remote" in part.lower() and _OPEN_WORLDWIDE.search(part) and not _NON_US.search(part) \
            and not re.search(r"exclud|except|outside|non[- ]us", part, re.I):
        return True
    # The parsed places first: a country found there settles it. Codes alone misled the checks below:
    # "Madrid, MD, Spain" (Maryland), "Cork, CO, Ireland", "Lagos, LA, Nigeria", "Bangalore, KA, IN".
    if (_UK_COUNTIES.search(part) or _FOREIGN_SCRIPT.search(part) or _FOREIGN_STATES.search(part)) \
            and not _US_NAMED.search(part):
        return "abroad"  # "Cambridgeshire"; a place written in Hebrew ("..., IL" was Illinois); "North Rhine-Westphalia, DE"
    countries = {p.country for p in parse_locations(part) if p.country}
    if "United States" in countries:
        return True  # a list naming the US among others: "Canada (Remote), United States (Remote), UK (Remote)"
    if countries and _CODE_FIRST.match(part):
        return "abroad"  # "IN-HR-Gurgaon-US Holidays-DLF Cyber Greens": India, whatever "US Holidays" says
    if _US_NAMED.search(part):
        return True
    if _NEVER_US_WORD.search(part) and not _STATE_CODE.search(part) and not _STATE_NAME.search(part):
        return "abroad"  # "Greater Kitchener-Cambridge-Waterloo"
    if countries:
        return "abroad"  # only places abroad
    if _FOREIGN_REGIONS.search(part) and not _US_WORDS.search(part):
        return "abroad"  # "Latin America", "EMEA (Remote)"
    if (m := _CITY_CODE.search(part)) and foreign_country(m.group(1), m.group(2)) and not _US_WORDS.search(part):
        return "abroad"  # "Hyderabad, IN" is India, not Indiana
    if _PROVINCE_THEN_CA.search(part) and not _US_WORDS.search(part):
        return "abroad"
    if _US_WORDS.search(part) or _STATE_CODE.search(part) or _STATE_NAME.search(part) or _CITY.search(part):
        return True
    if "remote" in part.lower() and not _NON_US.search(part):
        return "remote"
    # "Washington" alone could be the state; "New Mexico" contains "mexico" — both handled above.
    return False


def _contains(title: str, keyword: str) -> bool:
    return re.search(r"(?<![a-z])" + re.escape(keyword.lower()) + r"(?![a-z])", title) is not None


def _norm(text: str) -> str:
    """Lowercase, with hyphens and slashes as spaces: "Full-Stack" matches "full stack"."""
    return re.sub(r"\s+", " ", re.sub(r"[-/]", " ", text.lower())).strip()


@lru_cache(maxsize=16)
def _pattern(keywords: tuple[str, ...], variants: bool) -> re.Pattern | None:
    """One regex for a keyword list: whole words, last word singular or plural, optionally in every
    spelling of the title (search.query_variants: "frontend" = "front end", "SDE" = "software development
    engineer", developer = engineer)."""
    terms = {_norm(v) for k in keywords for v in (query_variants(k) if variants else [k]) if _norm(v)}
    if not terms:
        return None
    alternatives = [re.escape(t) + "s?" for t in sorted(terms, key=len, reverse=True)]
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(alternatives) + r")(?![a-z0-9])")


# A left-out level word also leaves out its short forms: "senior" in Settings kept "Sr. Data Engineer" and "Data
# Engineer I-SR" in For you (2026-12-20 checkup).
_LEVEL_ALIASES = {"senior": ("sr", "snr"), "junior": ("jr",), "manager": ("mgr",), "principal": ("princ",)}


def exclude_terms(exclude: list[str]) -> list[str]:
    out = list(exclude)
    for w in exclude:
        out += [a for a in _LEVEL_ALIASES.get(w.strip().lower(), ()) if a not in out]
    return out


def role_matches(title: str, include: list[str], exclude: list[str]) -> bool:
    """Whether a title is one of the user's roles ("For you" and alerts).

    Exactly the roles the user picked, in any spelling of them: related roles are only suggested
    (GET /api/roles/suggestions), never added behind the user's back. Exclude keywords are literal.
    """
    t = _norm(title)
    ex = _pattern(tuple(exclude_terms(exclude)), False)
    if ex is not None and ex.search(t):
        return False
    inc = _pattern(tuple(include), True)
    return inc is not None and inc.search(t) is not None
