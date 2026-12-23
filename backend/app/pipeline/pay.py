"""Pay ranges as written in a job's description ("$120,000 - $150,000 per year", "$45/hr").

Jobs carry no structured salary: no adapter saves one, and pay transparency text sits in the description. This reads
it the way a person would, for the health monitor's salary check (health.check_salaries): a range or a single figure
with a stated unit, near a pay word, normalized to a year. It is deliberately strict (a dollar figure with no pay
word nearby, or in millions, is not pay: funding rounds, revenue, budgets) so what it finds odd is odd.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# A dollar figure: "$120,000", "$120000.00", "$120K", "$ 45.50". Millions and billions are never pay here.
# "$149.000" is a thousands dot (2026-12-23: "$130,000 to $149.000/year" read as low above high).
_AMOUNT = r"\$\s?(\d{1,3}(?:,\d{3})+|\d{1,3}(?:\.000)+(?![\d,])|\d+)(?:\.\d{1,3})?\s?([kKmMbB](?![a-zA-Z]))?"
_RANGE = re.compile(_AMOUNT + r"(?:\s*(?:USD|usd))?\s*(?:-|–|—|to|and)\s*(?:USD\s*)?" + _AMOUNT)
_SINGLE = re.compile(_AMOUNT)
_PAY_WORD = re.compile(r"\b(?:pay|paid|salary|salaries|compensation|wage|wages|rate|earn|earning|ote|base|hourly|"
                       r"annual|annually|yearly)\b", re.I)
# The unit right after the figure ("per hour", "/hr", "an hour", "annually", "USD per year") or right before it
# ("hourly rate:", "annual salary of").
# Never across a sentence end: "$142,171.20 - $213,256.80 USD. Hourly and salaried non-exempt employees ..."
# was read as hourly (2026-12-23).
_UNIT_AFTER = re.compile(r"^(?:\.(?=hr\b|hour\b|year\b|yr\b))?[^\w.]{0,3}(?:usd[^\w.]*|us dollars[^\w.]*)?(?:per|/|an|a|each)?\s*"
                         r"(hour|hr|hourly|year|yr|annual|annually|annum|month|mo|monthly|week|wk|weekly|day|daily)\b",
                         re.I)
_UNIT_BEFORE = re.compile(r"\b(hourly|annual|annually|yearly|monthly|weekly|daily)\b[^$.;]{0,30}$", re.I)
# A figure that is a benefit or the company's size, not the job's pay ("tuition reimbursement up to $5,250 per year",
# "location pay of $4,150 per year", "annual revenue of over $6 billion").
_NOT_PAY_BEFORE = re.compile(r"\b(?:reimburse\w*|tuition|bonus|stipend|allowance|hsa|fsa|contribut\w*|match\w*|401\(?k|"
                             r"location pay|relocation|referral|insurance|premium|deductible|revenue|sales|funding|"
                             r"raised|budget|valuation|benefits? of|up to)\b[^$]{0,60}$", re.I)
_NOT_PAY_AFTER = re.compile(r"\s*(?:per|/|a|an)\s*(?:family|ee|employee|person|member|dependent|participant)\b", re.I)
# A perk named right after the figure: "$1.5K monthly meal stipend", "a $300 annual allowance" (2026-12-23).
_PERK_WORDS = {"stipend", "stipends", "allowance", "allowances", "reimbursement", "reimbursed", "credit", "credits",
               "budget", "bonus", "bonuses", "perk", "perks", "gift", "gifts"}
# words that may sit between a figure and its perk word ("$1.5K monthly meal stipend", "$80/day budget"); anything
# else ("+", "plus", "uncapped") means the perk is something added to the pay, not the figure itself (2026-12-23)
_PERK_FILLER = {"per", "a", "an", "each", "hr", "hour", "day", "week", "month", "year", "yr", "annual", "annually",
                "monthly", "weekly", "quarterly", "yearly", "one-time", "meal", "meals", "wellness", "learning", "home",
                "office", "remote", "work", "phone", "internet", "cell", "education", "educational", "tuition", "travel",
                "fitness", "gym", "professional", "development", "signing", "sign-on", "relocation", "referral",
                "employee", "usd", "lifestyle", "commuter", "commuting", "technology", "tech", "equipment", "book",
                "books", "conference", "health", "food", "lunch", "setup", "set-up", "spending", "flex"}
_PERK_TOKEN = re.compile(r"[A-Za-z][A-Za-z-]*|[^\sA-Za-z/]")
# a range or figure labelled as a bonus or perk on its own line ("Target Bonus Range: $0.00 - $10,500.00")
_PERK_LABEL = re.compile(r"(?:bonus|commission|allowance|sign[- ]?on|signing|relocation)[^\n$]{0,30}$", re.I)  # not stipend: an intern's stipend is pay
_PAY_LABEL = re.compile(r"\b(?:salary|base|pay|wage|compensation|rate)\b", re.I)


def _perk_after(text: str, end: int) -> bool:
    """The figure is a perk: a perk word follows it on its line with only unit or kind words between."""
    tail = text[end:end + 40].split("\n", 1)[0]
    for k, tok in enumerate(_PERK_TOKEN.findall(tail)):
        word = tok.lower()
        if word in _PERK_WORDS:
            return True
        if word not in _PERK_FILLER or k >= 4:
            return False
    return False


def _perk_label(text: str, start: int) -> bool:
    """The figure's own line names a bonus or perk before it, and no salary word ("Target Bonus Range: $0 - $10,500")."""
    line = text[max(0, start - 200):start].rsplit("\n", 1)[-1]  # the whole line: "Pay Range Including ... Bonus:"
    return bool(_PERK_LABEL.search(line[-60:])) and not _PAY_LABEL.search(line)
_BIG_WORD = re.compile(r"\s*(?:million|billion|trillion|mm|bn)\b", re.I)
_UNIT = {"hour": "hour", "hr": "hour", "hourly": "hour", "year": "year", "yr": "year", "annual": "year",
         "annually": "year", "annum": "year", "yearly": "year", "month": "month", "mo": "month", "monthly": "month",
         "week": "week", "wk": "week", "weekly": "week", "day": "day", "daily": "day"}
PER_YEAR = {"hour": 2080, "day": 260, "week": 52, "month": 12, "year": 1}

ANNUAL_MIN = 10_000  # a full year's pay under this is implausible (a placeholder "$0 - $0", a misread unit)
ANNUAL_MAX = 2_000_000  # and over this


@dataclass
class Pay:
    low: float
    high: float
    unit: str | None  # stated: hour, day, week, month, year; None when only the size says what it is
    text: str

    @property
    def annual(self) -> tuple[float, float] | None:
        """The range per year; None when the unit is neither stated nor clear from the size ($600-$900: a week?)."""
        unit = self.unit
        if unit is None:
            unit = "hour" if self.high < 300 else "year" if self.low >= 10_000 else None
        if unit is None:
            return None
        return self.low * PER_YEAR[unit], self.high * PER_YEAR[unit]

    @property
    def problem(self) -> str | None:
        """Why this pay can't be right, or None: low above high, an hourly figure the size of a salary (or the
        reverse), or a year's pay under ANNUAL_MIN or over ANNUAL_MAX."""
        if self.low > self.high:
            return "low above high"
        if self.unit in ("hour", "day") and self.low >= 1000:
            return f"a salary-sized figure per {self.unit}"
        if self.unit == "year" and self.high < 1000:
            return "an hourly-sized figure per year"
        annual = self.annual
        if annual and annual[0] < ANNUAL_MIN:
            return f"under ${ANNUAL_MIN:,} a year"
        if annual and annual[1] > ANNUAL_MAX:
            return f"over ${ANNUAL_MAX:,} a year"
        return None


def _value(number: str, suffix: str | None) -> float | None:
    if suffix and suffix.lower() in "mb":
        return None
    v = float(number.replace(",", "").replace(".", ""))
    return v * 1000 if suffix else v


def _unit(text: str, start: int, end: int) -> str | None:
    if m := _UNIT_AFTER.match(text[end:end + 30]):
        return _UNIT[m.group(1).lower()]
    if m := _UNIT_BEFORE.search(text[max(0, start - 60):start]):
        return _UNIT[m.group(1).lower()]
    return None


def _is_pay(text: str, start: int, end: int) -> bool:
    return bool(_PAY_WORD.search(text[max(0, start - 150):start]) or _PAY_WORD.search(text[end:end + 40]))


def pay_ranges(text: str | None) -> list[Pay]:
    """Every pay range in the text, plus single figures with a stated unit ("$45/hr") that aren't a benefit."""
    if not text or "$" not in text:
        return []
    out: list[Pay] = []
    taken: list[tuple[int, int]] = []
    for m in _RANGE.finditer(text):
        lo, hi = _value(m.group(1), m.group(2)), _value(m.group(3), m.group(4))
        if lo is None or hi is None or _BIG_WORD.match(text, m.end()) or not _is_pay(text, m.start(), m.end()):
            continue
        if lo <= 1 or _perk_label(text, m.start()):  # a placeholder ("$0.00 - $0.00", "$1—$100") or a bonus range
            taken.append((m.start(), m.end()))  # its figures aren't single pay figures either (2026-12-23)
            continue
        if m.group(4) and not m.group(2) and lo < 1000:
            lo *= 1000  # "$120 - $150K": the K covers both ("$120,000 - $150K" has its own zeros)
        out.append(Pay(lo, hi, _unit(text, m.start(), m.end()), m.group(0)))
        taken.append((m.start(), m.end()))
    for m in _SINGLE.finditer(text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        v = _value(m.group(1), m.group(2))
        unit = _unit(text, m.start(), m.end())
        if (v is None or unit is None or _BIG_WORD.match(text, m.end()) or not _is_pay(text, m.start(), m.end())
                or _NOT_PAY_AFTER.match(text, m.end()) or _perk_after(text, m.end()) or _perk_label(text, m.start()) or v <= 1
                or _NOT_PAY_BEFORE.search(text[max(0, m.start() - 80):m.start()])):
            continue
        out.append(Pay(v, v, unit, m.group(0)))
    return out


HOURLY_ANNUALIZE_MAX = 150  # an hourly top above this is a contract or gig rate, not a salary: not annualized
SORT_YEAR_MAX = 1_000_000  # a yearly top above this is a test posting or a misread unit (2026-12-14, live)


def per_year(pay_min: float | None, pay_max: float | None, period: str | None,
             currency: str | None = "USD") -> float | None:
    """The top of a stated pay range, a year: what the feed's minimum-pay filter and Highest-pay sort compare.

    None (so the job is left out of both, its pay still shown) for pay in another currency (INR, COP and EUR
    ranges topped the sort), an hourly rate over HOURLY_ANNUALIZE_MAX (freelance "AI Trainer" gigs at $375/hr,
    8-20 hours a week, read as $780K a year), or a year outside ANNUAL_MIN..SORT_YEAR_MAX (Reteam's test jobs)."""
    if pay_min is None or (currency or "USD").upper() != "USD":
        return None
    top = pay_max or pay_min
    if period == "hour" and top > HOURLY_ANNUALIZE_MAX:
        return None
    year = round(top * PER_YEAR.get(period or "year", 1), 2)
    return year if ANNUAL_MIN <= year <= SORT_YEAR_MAX else None


HOURLY_MIN = 5  # an hourly figure under this is a typo or a placeholder ($0.01/hr, $1/hr)
MONTHLY_MAX = 50_000  # a monthly figure over this is a yearly one in the wrong field
SPAN_MAX = 10  # a range whose top is over 10x its bottom is two figures that don't belong together ($130K-$1.8M)


def sane_pay(pay_min: float | None, pay_max: float | None, period: str | None
             ) -> tuple[float | None, float | None, str | None]:
    """A stated pay range made sensible, or (None, None, None) when it can't be (2026-12-20 checkup: $0.01/hr,
    "$90-$110,000", $100,000/month, $130K-$1.8M were shown). A bottom written in thousands beside a full top
    ("$90-$110,000") is read as $90,000."""
    if pay_min is None:
        return None, None, None
    lo, hi = pay_min, (pay_max if pay_max is not None else pay_min)
    if lo > hi:
        lo, hi = hi, lo
    if hi >= 1000 and lo < 1000 and 0.3 <= lo * 1000 / hi <= 1:
        lo *= 1000
    if lo <= 0 or hi / lo > SPAN_MAX:
        return None, None, None
    if period == "hour" and lo < HOURLY_MIN:
        return None, None, None
    if period == "month" and hi > MONTHLY_MAX:
        return None, None, None
    if period == "year" and not (ANNUAL_MIN <= hi <= ANNUAL_MAX):
        return None, None, None
    return lo, (hi if pay_max is not None else None), period


def pay_label(pay_min: float | None, pay_max: float | None, period: str | None) -> str | None:
    """"$266K–$385K / yr", "$45–$60 / hr" (the frontend's statedPay); None when no pay is stated."""
    if pay_min is None:
        return None

    def one(n: float) -> str:
        if n >= 1_000_000:
            return f"${n / 1_000_000:.1f}M"
        if n >= 10_000:
            return f"${round(n / 1000)}K"
        if n >= 1000:
            return f"${n / 1000:.1f}".rstrip("0").rstrip(".") + "K"
        return f"${round(n, 2):g}"

    unit = {"year": "yr", "month": "mo", "week": "wk", "day": "day", "hour": "hr"}.get(period or "year", "yr")
    span = f"{one(pay_min)}–{one(pay_max)}" if pay_max is not None and pay_max > pay_min else one(pay_min)
    return f"{span} / {unit}"


def stated_pay(text: str | None) -> tuple[float, float, str] | None:
    """(low, high, period) of the pay a description states, or None: its plausible pay figures in one period (the
    first one's), from the lowest low to the highest high (a range per city counts as one span). A figure whose
    period is neither stated nor clear from its size is left out."""
    best: tuple[float, float, str] | None = None
    for p in pay_ranges(text):
        if p.problem or p.annual is None:
            continue
        period = p.unit or ("hour" if p.high < 300 else "year")
        if best is None:
            best = (p.low, p.high, period)
        elif period == best[2]:
            best = (min(best[0], p.low), max(best[1], p.high), period)
    return best


def pay_problem(text: str | None) -> tuple[list[Pay], str | None]:
    """(the pay found, why it is implausible): implausible only when every figure found is, so one odd stipend
    beside a sound salary range doesn't count."""
    found = pay_ranges(text)
    problems = [p.problem for p in found]
    if found and all(problems):
        return found, problems[0]
    return found, None
