import html
import re
from datetime import timedelta
from html.parser import HTMLParser

_BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(raw: str) -> str:
    if not raw:
        return ""
    parser = _TextExtractor()
    parser.feed(raw)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


_SENIOR = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|director|head of|vp|vice president|architect|distinguished|fellow|iii|iv)\b",
    re.I,
)
# "Product Manager", "Account Manager", "Program Manager" are often early-career; people managers aren't.
_MANAGER = re.compile(r"\bmanager\b", re.I)
_PEOPLE_MANAGER = re.compile(
    r"\b(engineering|software|data science|analytics|general|regional|group|people)\s+manager\b|\bmanager,\s*(engineering|software)",
    re.I,
)
_ENTRY = re.compile(
    r"\b(new grad|new graduate|graduate|entry[- ]level|junior|jr\.?|associate|early career|university|campus|i|1|intern)\b",
    re.I,
)


def seniority(title: str) -> str:
    if _SENIOR.search(title) or _PEOPLE_MANAGER.search(title):
        return "senior"
    if _MANAGER.search(title):
        return "mid" if not _ENTRY.search(title) else "entry"
    if _ENTRY.search(title):
        return "entry"
    if re.search(r"\b(ii|2)\b", title, re.I):
        return "mid"
    return "unknown"


_TITLE_PREFIX = re.compile(r"^(?:\((?:USA|US|U\.S\.)\)\s*|[\s:;,\-–—•*|>]+)+")


def clean_title(title: str) -> str:
    """A title as shown: without a country tag every title of a board carries ("(USA) Produce Lead": Walmart),
    leading punctuation (":Line Cook", "- Admissions Counselor") or runs of spaces."""
    title = fix_mojibake(title or "")
    if "&" in title and ";" in title:  # "Executive &#8211; Heavy Truck" from a job sitemap's page (CDK Global, 2026-12-19)
        title = html.unescape(html.unescape(title))
    cleaned = re.sub(r"\s+", " ", _TITLE_PREFIX.sub("", title)).strip()
    return cleaned or title.strip()


_MOJIBAKE = re.compile("[ÂÃ][\u0080-¿]|â€")


def fix_mojibake(text: str) -> str:
    """UTF-8 text a source read as Windows-1252: "Data Analyst â€“ Entry Level" -> "Data Analyst – Entry
    Level" (seen in an alert email, 2026-11-15). Left as it was when it doesn't decode cleanly."""
    if not text or not _MOJIBAKE.search(text):
        return text
    try:
        return text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def normalize_title(title: str) -> str:
    """Lowercased title with noise (punctuation, req codes, location suffixes) removed, for fingerprinting."""
    t = title.lower()
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", t)  # "(Remote)", "[R12345]"
    t = re.sub(r"\b(req|r|jr)[-#]?\d+\b", " ", t)
    t = re.sub(r"[^a-z0-9+#]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_location(location: str) -> str:
    loc = location.lower()
    loc = re.sub(r"[^a-z0-9|]+", " ", loc)
    return re.sub(r"\s+", " ", loc).strip()


_YEARS = re.compile(
    r"(?:(?:minimum|min\.?|at least)\s+(?:of\s+)?)?"
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d{1,2})\s*\+?\s*)?(?:years?|yrs?)\b['’]?"  # "8+ years’ experience"
    r"(?:\s+of)?(?:\s+[\w/&,.+#()-]+){0,6}?\s+(?:experience|exp\b)",
    re.I,
)
# "8+ years building and operating backend systems", "6+ years of shipping native iOS apps": a "+" or a range
# marks a requirement even without the word "experience", in a sentence about work, not the company's history.
_YEARS_PLUS = re.compile(r"\b(\d{1,2})\s*(?:\+|plus|(?:-|–|to)\s*\d{1,2})\s*(?:years?|yrs?)\b", re.I)
_WORK_WORDS = re.compile(r"\b(experience|experienced|building|developing|shipping|working|designing|engineering|"
                         r"programming|coding|leading|professional|industry|hands-on|consulting|managing|operating|writing|"
                         r"fluency|proficiency|background|expertise)\b", re.I)
_COMPANY_HISTORY = re.compile(r"\b(we|our|company|founded|history|serving|in business|for over|more than)\b", re.I)
# Alternatives by degree ("A high school diploma with 6 years; OR a Bachelor's degree with 2 years; OR a Master's
# with 0"): the bar for a degree holder is the Bachelor's line, not the largest number. Years "in lieu of a
# degree" don't apply to someone who has one.
_DEGREE_WORDS = re.compile(r"\b(high school|diploma|ged|associate'?s|bachelor'?s|bachelors|master'?s|masters|ph\.?d|doctorate|degree|b\.?s\.?|m\.?s\.?)\b", re.I)
_BACHELOR = re.compile(r"\bbachelor|\bb\.?s\.?\b|\bb\.?a\.?\b|\bb\.?tech\b|\bundergraduate", re.I)
# Alternatives inside one sentence: "12 years and a Bachelor's, or 8 years and a Master's, or 5 years and a PhD".
_OR_SPLIT = re.compile(r",?\s+or\s+(?=(?:a\s+|an\s+)?(?:\d|high school|associate|bachelor|master|ph\.?d|doctorate|b\.?s|m\.?s))", re.I)  # not "or equivalent": that belongs to the degree before it
_IN_LIEU = re.compile(r"in\s+lieu\s+of|instead\s+of\s+a\s+degree|without\s+a\s+degree|in\s+place\s+of\s+a\s+degree", re.I)
_CLAUSES = re.compile(r"(?<=[.;!?])\s+|\n+|\s(?=\bOR\b)|\s[-*•]\s")
_YEARS_AFTER = re.compile(r"experience\s*(?:of|:|-|–)?\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)", re.I)
# A labelled field with a bare number: "Minimum years of experience: 8", "Years of experience: 5+" (staffing posts;
# the browser walkthrough of 2026-12-13 found one shown as "Not stated").
_YEARS_FIELD = re.compile(r"years?\s+of\s+(?:relevant\s+|professional\s+|work\s+)?experience\s*(?:required\s*)?[:\-–]\s*"
                          r"(\d{1,2})\s*\+?(?![\d.,%])", re.I)

_LEVEL_RANK = {"entry": 0, "mid": 1, "senior": 2}


def experience_years(text: str) -> int | None:
    """Years of experience the posting asks for, e.g. "3+ years of Python experience" -> 3.

    With several mentions ("5+ years overall, 2+ with Spark") the largest is the overall bar. Mentions that are
    alternatives by degree count as one bar, the Bachelor's line (or the smallest), and years "in lieu of a
    degree" are skipped. Checked against 100 real postings (2026-11-09): it used to take the largest of the
    alternatives (Northrop's "high school + 6 / Bachelor's + 2" gave 6) and missed "8+ years building ...".
    """
    general: list[int] = []
    by_degree: list[tuple[int, bool]] = []  # (years, mentions a Bachelor's)
    clauses = []
    for clause in _CLAUSES.split(text or ""):
        if clause and _DEGREE_WORDS.search(clause):
            parts = _OR_SPLIT.split(clause)
            clauses += [(p, i > 0) for i, p in enumerate(parts)]  # a part after "or" is an alternative
        elif clause:
            clauses.append((clause, clause.lstrip().upper().startswith("OR ")))  # Boeing: "OR 10+ years of ..."
    for clause, alternative in clauses:
        if not clause.strip():
            continue
        years = [int(m.group(1)) for m in _YEARS.finditer(clause)] + [int(m.group(1)) for m in _YEARS_AFTER.finditer(clause)] + [
            int(m.group(1)) for m in _YEARS_FIELD.finditer(clause)]
        if not years and _WORK_WORDS.search(clause) and not _COMPANY_HISTORY.search(clause):
            years = [int(m.group(1)) for m in _YEARS_PLUS.finditer(clause)]
        years = [y for y in years if 0 <= y <= 20]
        if not years or _IN_LIEU.search(clause):
            continue
        if _DEGREE_WORDS.search(clause) or alternative:
            by_degree += [(y, bool(_BACHELOR.search(clause))) for y in years]
        else:
            general += years
    degree_bar = None
    if by_degree:
        bachelor = [y for y, b in by_degree if b]
        degree_bar = min(bachelor) if bachelor else min(y for y, _ in by_degree)
    found = general + ([degree_bar] if degree_bar is not None else [])
    return max(found) if found else None


def experience_level(min_years: int | None, title_seniority: str) -> str:
    """entry (0-2 yrs) | mid (3-5) | senior (6+) | unknown. Takes the higher of the title and the years asked."""
    levels = []
    if min_years is not None:
        levels.append("entry" if min_years <= 2 else "mid" if min_years <= 5 else "senior")
    if title_seniority in _LEVEL_RANK:
        levels.append(title_seniority)
    return max(levels, key=_LEVEL_RANK.__getitem__) if levels else "unknown"


_COMPANY_SUFFIX = re.compile(r"\b(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|co|plc|gmbh|s\.a|ag)\b\.?", re.I)


def company_key(name: str) -> str:
    """Normalized employer name for matching the same company across sources ("Stripe, Inc." -> "stripe")."""
    key = _COMPANY_SUFFIX.sub(" ", (name or "").lower())
    return re.sub(r"[^a-z0-9]+", "", key)


def listed_window(posted_at, first_seen_at, baseline: bool, earliest=None):
    """Best estimate of when a job went live, as (listed_at, listed_until).

    Many boards (Workday, BambooHR...) give only a date, which reads as midnight: a job posted at 2 pm
    would then sort below everything posted at 1 am and fail a "posted in the last hour" filter. A job we
    caught on a later poll within two days of that date went live when we found it (polls are minutes
    apart), so that's the better estimate. Exact timestamps (an aggregator that saw it hours before us)
    are kept, and a baseline job's time is all the source tells us.

    earliest: our previous successful check of the source, when it was more than a few minutes before
    this one (the server was off, or the source is polled rarely). A job caught then went live somewhere
    in (earliest, first_seen_at], so listed_at is the start of that window (never "just now" after
    downtime) and listed_until its end. listed_until is None when listed_at is precise.
    """

    def caught(lower=None):
        if earliest is None:
            return first_seen_at, None
        start = max(earliest, lower) if lower else earliest
        return (start, first_seen_at) if start < first_seen_at else (first_seen_at, None)

    if posted_at is None:
        # Caught on a later poll: it went live since the previous check. Listed before we started
        # tracking the source: unknown (our first scan's time would wrongly read as "posted just now").
        return (None, None) if baseline else caught()
    if baseline:  # before the next test: an undated first-scan job is dated a week back (poller), then enriched
        return posted_at, None
    if posted_at > first_seen_at:
        return caught()
    date_only = (posted_at.hour, posted_at.minute, posted_at.second, posted_at.microsecond) == (0, 0, 0, 0)
    if date_only and first_seen_at - posted_at < timedelta(days=2):
        return caught(posted_at)
    return posted_at, None


def listed_at(posted_at, first_seen_at, baseline: bool, earliest=None):
    return listed_window(posted_at, first_seen_at, baseline, earliest)[0]
    date_only = (posted_at.hour, posted_at.minute, posted_at.second, posted_at.microsecond) == (0, 0, 0, 0)
    if date_only and first_seen_at - posted_at < timedelta(days=2):
        return first_seen_at
    return posted_at
