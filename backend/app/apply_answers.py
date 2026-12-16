"""Answers for job application forms, by rules (the "Apply today" queue and the browser extension).

The user saves one set of answers (`FIELDS`: contact, links, work authorization, sponsorship, education, start
date, pay, voluntary self-identification). `answer(question, answers)` maps a form question to one of them by its
wording and picks the matching option. Work-authorization and sponsorship questions are only ever answered from
the user's own saved answers, never by AI; a free-text question nothing here knows is left to the user (or, for
"Why do you want to work here?"-style questions, drafted by AI elsewhere and marked as a draft).

Sponsorship, the way career centres advise F-1 students to answer: "Will you now or in the future require
sponsorship?" -> the future answer (Yes for OPT); "Do you currently require sponsorship?" -> the now answer (No
while OPT is valid). A question that doesn't say which is read as including the future: the honest answer.
"""

from __future__ import annotations

import re

from app.pipeline.filters import US_STATES as _STATE_CODES

_STATE_NAMES = {k: v.title() for k, v in _STATE_CODES.items()}

# key: (label, kind, help)
FIELDS: dict[str, tuple[str, str, str]] = {
    "first_name": ("First name", "text", ""),
    "last_name": ("Last name", "text", ""),
    "preferred_name": ("Preferred name", "text", "Optional"),
    "email": ("Email", "text", ""),
    "phone": ("Phone", "text", ""),
    "city": ("City", "text", ""),
    "state": ("State", "text", "Two letters, e.g. MA"),
    "address": ("Street address", "text", "Optional; only for forms that require it"),
    "zip": ("ZIP code", "text", ""),
    "linkedin": ("LinkedIn URL", "text", ""),
    "github": ("GitHub URL", "text", "Optional"),
    "portfolio": ("Website or portfolio", "text", "Optional"),
    "authorized_us": ("Are you legally authorized to work in the US?", "yesno", "On F-1 OPT / STEM OPT this is Yes."),
    "sponsorship_now": ("Do you need sponsorship to start this job?", "yesno",
                        "On valid OPT or STEM OPT this is usually No."),
    "sponsorship_future": ("Will you need sponsorship in the future (e.g. H-1B)?", "yesno",
                           "On OPT this is Yes. Answer honestly: a wrong answer can cost an offer later."),
    "visa_status": ("Current work authorization", "choice:F-1 OPT|F-1 STEM OPT|F-1 CPT|H-1B|Green card|US citizen|Other",
                    ""),
    "opt_end": ("OPT / STEM OPT end date", "text", "e.g. 2027-06-30"),
    "over_18": ("Are you 18 or older?", "yesno", ""),
    "relocate": ("Willing to relocate?", "yesno", ""),
    "onsite": ("Willing to work on-site or hybrid (in the office some or all days)?", "yesno", ""),
    "no_ties": ("I have never worked at the employers I apply to and have no relatives there", "yesno",
                "Yes answers \"Have you worked here before?\" and \"Any relatives here?\" with No."),
    "no_covenants": ("I'm not bound by a non-compete or non-solicitation agreement", "yesno", ""),
    "current_company": ("Current or most recent employer", "text", ""),
    "current_title": ("Current or most recent job title", "text", ""),
    "notice_days": ("Notice period (days)", "text", "e.g. 14; 0 if you can start now"),
    "start": ("Earliest start", "text", "e.g. Immediately, or 2 weeks after an offer"),
    "salary": ("Expected salary", "text", "e.g. $95,000, or Open to discussion"),
    "years": ("Years of experience", "text", ""),
    "degree": ("Highest degree", "choice:Bachelor's|Master's|PhD|Associate|High school", ""),
    "major": ("Field of study", "text", ""),
    "school": ("School", "text", ""),
    "grad_date": ("Graduation (month and year)", "text", "e.g. May 2025"),
    "gpa": ("GPA", "text", "Optional; left blank if empty"),
    "how_heard": ("How did you hear about us?", "text", "e.g. Company website"),
    "gender": ("Gender (voluntary)", "eeo", ""),
    "race": ("Race / ethnicity (voluntary)", "eeo", ""),
    "veteran": ("Veteran status (voluntary)", "eeo", ""),
    "disability": ("Disability (voluntary)", "eeo", ""),
}
VISA_KEYS = ("authorized_us", "sponsorship_now", "sponsorship_future", "visa_status", "opt_end")
DECLINE = "decline"


def defaults(profile=None, resume: dict | None = None, email: str = "") -> dict:
    """A first set of answers from what FreshJobs already knows (the resume and My profile). The user confirms
    them once before anything uses them."""
    out = {k: "" for k in FIELDS}
    out |= {"over_18": "yes", "how_heard": "Company website", "gender": DECLINE, "race": DECLINE,
            "veteran": DECLINE, "disability": DECLINE, "start": "2 weeks after an offer", "notice_days": "14"}
    c = dict((resume or {}).get("contact") or {})
    text = (getattr(profile, "resume_text", "") or "") if profile is not None else ""
    if not c and text:  # the resume not yet read into sections: the plain text's first lines
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:6]
        if lines and re.fullmatch(r"[A-Z][A-Za-z.'-]+(?: [A-Z][A-Za-z.'-]+){1,3}", lines[0]):
            c["name"] = lines[0]
        head = " ".join(lines)
        if m := re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", head):
            c["email"] = m.group(0)
        if m := re.search(r"\(?\+?1?\)?[ (]*\d{3}\)?[ .-]*\d{3}[ .-]*\d{4}", head):
            c["phone"] = m.group(0).strip()
        c["links"] = re.findall(r"(?:https?://)?(?:www\.)?(?:linkedin\.com/in|github\.com)/[\w-]+", head)
        if m := re.search(r"([A-Z][a-z]+(?: [A-Z][a-z]+)?), ([A-Z]{2})\b", head):
            c["location"] = f"{m.group(1)}, {m.group(2)}"
    # A run-together PDF gives "PrathushPillai": split it where a capital follows a small letter.
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", (c.get("name") or "").strip()).split()
    if name:
        out["first_name"], out["last_name"] = name[0], " ".join(name[1:])
    out["email"] = c.get("email") or email
    out["phone"] = c.get("phone") or ""
    loc = [p.strip() for p in (c.get("location") or "").split(",") if p.strip()]
    if loc:
        out["city"] = loc[0]
        out["state"] = loc[1][:2].upper() if len(loc) > 1 and len(loc[1]) <= 3 else (loc[1] if len(loc) > 1 else "")
    for link in c.get("links") or []:
        low = link.lower()
        url = link if low.startswith("http") else "https://" + link
        if "linkedin." in low and not out["linkedin"]:
            out["linkedin"] = url
        elif "github." in low and not out["github"]:
            out["github"] = url
        elif not out["portfolio"] and "." in low:
            out["portfolio"] = url
    exp = ((resume or {}).get("experience") or [])
    if exp:
        out["current_company"], out["current_title"] = exp[0].get("company") or "", exp[0].get("title") or ""
    edu = ((resume or {}).get("education") or [])
    if edu:
        e = edu[0]
        out["school"] = e.get("school") or ""
        out["grad_date"] = e.get("end") or ""
        d = (e.get("degree") or "").lower()
        out["degree"] = ("PhD" if "ph" in d or "doctor" in d else "Master's" if "master" in d or d.startswith("m")
                         else "Bachelor's" if "bachelor" in d or d.startswith("b") else "")
        m = re.search(r"\b(?:in|of)\s+([A-Z][\w&/ ,]+)", e.get("degree") or "")
        out["major"] = m.group(1).strip(" ,") if m else ""
    if profile is not None:
        if profile.years is not None:
            out["years"] = f"{profile.years:g}"
        status = profile.visa_status or ""
        out["visa_status"] = {"f1_opt": "F-1 OPT", "stem_opt": "F-1 STEM OPT", "h1b": "H-1B",
                              "citizen_gc": ""}.get(status, "")
        if status in ("f1_opt", "stem_opt"):
            out |= {"authorized_us": "yes", "sponsorship_now": "no", "sponsorship_future": "yes"}
        elif status == "h1b":
            out |= {"authorized_us": "yes", "sponsorship_now": "yes", "sponsorship_future": "yes"}
        elif status == "citizen_gc":
            out |= {"authorized_us": "yes", "sponsorship_now": "no", "sponsorship_future": "no"}
        elif profile.needs_sponsorship:
            out["sponsorship_future"] = "yes"
        if profile.opt_end:
            out["opt_end"] = profile.opt_end.isoformat()
    return out


def clean(answers: dict) -> dict:
    """Only known keys, trimmed strings; yes/no fields only yes, no or blank."""
    out = {}
    for k, (_label, kind, _help) in FIELDS.items():
        v = str((answers or {}).get(k) or "").strip()[:300]
        if kind == "yesno" and v.lower() not in ("yes", "no"):
            v = ""
        if kind == "eeo" and not v:
            v = DECLINE
        out[k] = v.lower() if kind == "yesno" else v
    return out


def norm_label(label: str) -> str:
    """A question's wording for remembering the user's own answer to it ("Do you hold any other offers?")."""
    return re.sub(r"[^a-z0-9]+", " ", (label or "").lower()).strip()[:300]


def missing(answers: dict) -> list[str]:
    """The answers every application needs that are still blank."""
    need = ("first_name", "last_name", "email", "phone", "authorized_us", "sponsorship_future")
    return [FIELDS[k][0] for k in need if not answers.get(k)]


# --- questions -> answers -----------------------------------------------------------------------------------

def _has(label: str, *pats: str) -> bool:
    return any(re.search(p, label) for p in pats)


_SPONSOR = (r"sponsor", r"h-?1-?b", r"visa (?:status|support)", r"immigration (?:support|case|petition)",
            r"(?:require|need)s? (?:an? )?(?:\w+ )?visa\b")
_AUTHORIZED = (r"(?:legally |lawfully )?(?:authori[sz]ed|eligible|permitted) to work", r"right to work",
               r"work authori[sz]ation", r"employment authori[sz]ation")
_FUTURE = (r"future", r"now or (?:at any time|later)", r"at any (?:point|time)", r"\bever\b")
_NOW_ONLY = (r"\bcurrently\b", r"\bat this time\b", r"\bto (?:start|begin)\b", r"\bright now\b")
# Questions that ask whether you can work WITHOUT sponsorship: the honest answer is the opposite of "do you need it".
_WITHOUT = (r"without (?:the need (?:for|of) |needing |requiring |any )?(?:[\w-]+ ){0,5}(?:sponsorship|restriction|support)", r"no (?:need|requirement) for (?:\w+ ){0,2}sponsorship",
            r"permanent (?:work |employment )?authori[sz]ation", r"authori[sz]ed to work permanently", r"on a permanent basis",
            r"permanently authori[sz]ed",
            r"unrestricted (?:work|right|authori)", r"for any employer", r"indefinitely")
# "... and do not require sponsorship?", "authorization that does not depend on employer sponsorship": the need,
# negated, inside the question itself (read only up to its first "?", so a note after it such as "(if you do not
# need sponsorship, select No)" doesn't count).
_NEGATED_NEED = r"(?:\bnot|n.t|no longer)\s+(?:\w+\s+){0,2}(?:require|need|depend(?:ent)?\s+(?:up)?on)\w*\s+(?:[\w-]+\s+){0,4}(?:sponsor|support)"
_US_WORDS = r"(?:united states|\bu\.?s\.?a?\b|\bamerica\b)"
_REGION = (r"(?:based|located|living|reside|residing|live) in", r"(?:are you|currently) in (?:the )?")


def _pick(options: list[str], want: str) -> str | None:
    """The option meaning `want` ("yes", "no", "decline" or a text value)."""
    if not options:
        return None
    low = [o.lower().strip() for o in options]
    if want in ("yes", "no"):
        for o, l in zip(options, low):
            if l == want or l.startswith(want + " ") or l.startswith(want + ",") or l.startswith(want + "."):
                return o
        for o, l in zip(options, low):
            if re.match(rf"^{want}\b", l):
                return o
        return None
    if want == DECLINE:
        for o, l in zip(options, low):
            if re.search(r"decline|don.?t wish|do not wish|prefer not|not to (?:answer|disclose|say)|choose not|"
                         r"rather not|no answer|i do not want", l):
                return o
        return None
    w = want.lower().strip()
    if not w:
        return None
    if re.search(r"decline|prefer not|don.?t wish|not to (?:say|answer|disclose)", w):
        return _pick(options, DECLINE)
    for o, l in zip(options, low):
        if l == w:
            return o
    plain = lambda t: re.sub(r"[^a-z0-9]+", " ", t).strip()  # noqa: E731  "self-identify" = "Self Identify"
    for o, l in zip(options, low):
        if plain(l) == plain(w):
            return o
    for o, l in zip(options, low):
        if w in l or (len(l) > 3 and l in w):
            return o
    return None


def _how_heard(options: list[str], want: str) -> str | None:
    got = _pick(options, want) if want else None
    if got:
        return got
    for pat in (r"company (?:web)?site|career(?:s)? (?:page|site)|company career|website|careers", r"job board|online",
                r"^other"):
        for o in options:
            if re.search(pat, o.lower()):
                return o
    return None


def _visa_option(options: list[str], status: str) -> str | None:
    s = status.lower()
    keys = (["stem"] if "stem" in s else []) + (["opt", "f-1", "f1", "student"] if "opt" in s or "cpt" in s or "f-1" in s
                                                else ["h-1b", "h1b", "h1-b"] if "h-1b" in s
                                                else ["green card", "permanent resident"] if "green" in s
                                                else ["citizen"] if "citizen" in s else [])
    for k in keys:
        for o in options:
            if k in o.lower():
                return o
    if "citizen" not in s and "green" not in s and "permanent" not in s:
        for pat in (r"^i am not a u\.?s\.? citizen", r"not a (?:u\.?s\.? )?citizen", r"^visa,? other|^other visa",
                    r"^(?:\d+\) *)?other\b", r"^none\b"):
            for o in options:
                if re.search(pat, o.lower()):
                    return o
    return None


def _statement_option(options: list[str], answers: dict) -> str | None:
    """For options that are whole sentences about authorization and sponsorship, the one that fits the saved
    answers ("I am authorized to work ... but will require employer sponsorship in the future")."""
    if len(options) < 2 or not all(len(o) > 25 for o in options):
        return None
    need_now = (answers.get("sponsorship_now") or "").lower() == "yes"
    need_future = (answers.get("sponsorship_future") or "").lower() == "yes"
    authorized = (answers.get("authorized_us") or "").lower() == "yes"
    if not (answers.get("sponsorship_future") and answers.get("authorized_us")):
        return None
    best, best_score = None, 0
    for o in options:
        t = o.lower()
        no_need = bool(re.search(r"never require|will not require|not require|do not (?:need|require)|don.?t (?:need|require)|"
                                 r"without (?:the need|requiring|needing)", t))
        need = bool(re.search(r"require|need", t)) and bool(re.search(r"sponsor", t)) and not no_need
        not_auth = bool(re.search(r"not authori[sz]ed|do not have [^.]{0,30}authori|don.?t have [^.]{0,30}authori|currently do not", t))
        auth = bool(re.search(r"authori[sz]ed|have [^.]{0,30}authori", t)) and not not_auth
        present_only = bool(re.search(r"present employer|current employer|transfer", t))
        future = "future" in t
        now = bool(re.search(r"currently require|require[^.]{0,30}\bnow\b|to begin|currently need", t))
        score = 0
        if not need_future:
            score = 3 if no_need and auth else (1 if no_need else 0)
        elif need_now:
            score = 3 if need and (now or not future) and not present_only else (1 if need else 0)
        elif authorized:
            score = 3 if need and auth and future else (2 if need and not not_auth and not present_only else 0)
        if score > best_score:
            best, best_score = o, score
    return best if best_score >= 2 else None


def answer(label: str, kind: str, options: list[str], answers: dict) -> dict:
    """One form question answered from the user's saved answers: {"value", "source", "key", "note", "heads_up"}.

    source: "answers" (the user's saved answer), "rule" (fixed by rule, e.g. a region question), or "" (left to the
    user). heads_up is set when the honest answer may screen the application out (a knockout question)."""
    raw = label or ""
    lab = re.sub(r"\s+", " ", raw.lower()).strip()
    opts = [o for o in (options or []) if o and o.strip()]
    out = {"value": "", "source": "", "key": "", "note": "", "heads_up": ""}
    mine = (answers.get("_custom") or {}).get(norm_label(raw))
    if mine:  # the user answered this exact question before (Apply today → "Remember my answer")
        value = (_pick(opts, mine.lower()) or _pick(opts, mine)) if opts else mine
        if value:
            out.update(value=value, source="yours", key="_custom")
            return out

    def give(key: str, value: str | None, note: str = "", heads_up: str = "") -> dict:
        if value:
            out.update(value=value, source="answers" if key else "rule", key=key, note=note, heads_up=heads_up)
        else:
            out.update(key=key, note=note or "No matching choice: pick it yourself.", heads_up=heads_up)
        return out

    def yesno(key: str, heads_up_if: str = "") -> dict:
        v = answers.get(key) or ""
        if not v:
            return give(key, None, f"Fill in “{FIELDS[key][0]}” in your application answers.")
        hu = "Your honest answer here may screen the application out." if heads_up_if and v == heads_up_if else ""
        return give(key, _pick(opts, v) if opts else v.capitalize(), heads_up=hu)

    def without_sponsorship() -> dict:
        """Can you work without sponsorship (or permanently, for any employer)? Yes only when you never need it."""
        need = (answers.get("sponsorship_future") or "").lower()
        if not need:
            return give("sponsorship_future", None, f"Fill in “{FIELDS['sponsorship_future'][0]}” in your application answers.")
        if need == "yes":
            return give("sponsorship_future", _pick(opts, "no") if opts else "No",
                        heads_up="Your honest answer here may screen the application out.")
        if (answers.get("authorized_us") or "").lower() != "yes":
            return give("authorized_us", None, "Answer this one yourself.")
        return give("sponsorship_future", _pick(opts, "yes") if opts else "Yes")

    # Sponsorship and work authorization: only the user's own answers.
    asks_need = _has(lab, r"(?:will|do|would|does|shall) you(?:r)?\b[^?.]{0,60}?\b(?:require|need)",
                     r"^(?:are you )?(?:now,? or in the future,? )?requiring")
    abroad = _has(lab, r"canada|\buk\b|united kingdom|europe|\beu\b|india|mexico|brazil|australia|germany|ireland")
    if abroad and _has(lab, *_SPONSOR, *_AUTHORIZED, *_WITHOUT) and not re.search(_US_WORDS, lab):
        return give("", None, "This asks about working outside the US: answer it yourself.",
                    heads_up="This posting asks about work authorization outside the US.")
    # "Are you (currently) on OPT / F-1 / CPT?": from the saved visa status.
    if _has(lab, r"(?:are you|currently)\b[^?]{0,50}\b(?:on|in|hold(?:ing)?)\b[^?]{0,40}"
                 r"(?:\bopt\b|optional practical training|\bcpt\b|\bf-?1\b)") and opts and _pick(opts, "yes"):
        v = (answers.get("visa_status") or "").lower()
        if not v:
            return give("visa_status", None, "Fill in your current work authorization in your application answers.")
        on = ("opt" in v or "optional practical" in v) if _has(lab, r"\bopt\b|optional practical") else \
            ("cpt" in v if _has(lab, r"\bcpt\b") else ("f-1" in v or "f1" in v or "opt" in v or "cpt" in v))
        return give("visa_status", _pick(opts, "yes" if on else "no"))
    # Options that are whole statements ("I am authorized ... but will require sponsorship in the future")
    statement = _statement_option(opts, answers) if _has(lab, *_SPONSOR, *_AUTHORIZED, *_WITHOUT) else None
    if statement:
        need = (answers.get("sponsorship_future") or "").lower() == "yes"
        return give("sponsorship_future", statement, heads_up="Your honest answer here may screen the application out." if need else "")
    negated = bool(re.search(_NEGATED_NEED, lab.split("?")[0]))
    if (negated or _has(lab, *_WITHOUT) and not asks_need) and not abroad and _has(lab, *_SPONSOR, *_AUTHORIZED, r"work", r"employ"):
        return without_sponsorship()
    if _has(lab, *_SPONSOR):
        if _has(lab, r"status", r"which visa", r"what (?:type|kind) of") and not _has(lab, r"require|need|will you"):
            v = answers.get("visa_status") or ""
            return give("visa_status", (_visa_option(opts, v) if opts else v) if v else None)
        future = _has(lab, *_FUTURE) or not _has(lab, *_NOW_ONLY)  # "currently"/"to start" alone: now
        return yesno("sponsorship_future" if future else "sponsorship_now", heads_up_if="yes")
    if _has(lab, *_AUTHORIZED) and not _has(lab, r"canada|uk|united kingdom|europe|eu\b|india|mexico|brazil|australia"):
        if _has(lab, r"what is|which|describe|status") and opts and not _pick(opts, "yes"):
            v = answers.get("visa_status") or ""
            return give("visa_status", _visa_option(opts, v) if v else None)
        return yesno("authorized_us", heads_up_if="no")
    if _has(lab, r"opt (?:end|expir)", r"ead (?:end|expir)", r"authori[sz]ation (?:end|expir)"):
        return give("opt_end", answers.get("opt_end") or None)

    # US citizen / green card / "protected individual" (export control): from the saved visa status.
    # "Can you prove you're a citizen, permanent resident, or a foreign national with authorization to work?"
    if _has(lab, r"citizen") and _has(lab, r"(?:foreign national|non-?citizen|other)\b[^?]{0,40}authori[sz]",
                                       r"authori[sz](?:ed|ation) to work|employment eligibility|eligible to work"):
        return yesno("authorized_us", heads_up_if="no")
    if _has(lab, r"cuba|iran|north korea|syria|crimea|belarus"):
        if _has(lab, r"citizen|national"):  # where you were born is yours to say
            return give("", None, "Answer this one yourself.")
        if _has(lab, r"located|resid|live"):
            return give("", _pick(opts, "no") if opts else "No", note="You live in the US: not one of the listed countries.")
    if _has(lab, r"citizen", r"permanent resident", r"green card", r"protected individual", r"u\.?s\.? persons?\b") and \
            not _has(lab, r"sponsor", r"authori[sz]ed to work"):
        v0 = (answers.get("visa_status") or "")
        if opts and v0 and not _pick(opts, "yes"):  # a list of statuses: theirs, else "Other" / "None"
            got = _visa_option(opts, v0)
            if got:
                return give("visa_status", got)
        if _has(lab, r"explain|specify|describe|which|what type") and not opts:
            return give("visa_status", v0 or None)
        v = (answers.get("visa_status") or "").lower()
        if not v:
            return give("visa_status", None, "Fill in your current work authorization in your application answers.")
        yes = "citizen" in v or "green" in v
        return give("visa_status", _pick(opts, "yes" if yes else "no") if opts else ("Yes" if yes else "No"),
                    heads_up="" if yes else "This posting may be open only to US citizens or permanent residents.")
    if _has(lab, r"work permit (?:to work )?in the country in which the role", r"authori[sz]ed to work in the country"):
        return yesno("authorized_us", heads_up_if="no")
    if _has(lab, r"^country(?: of residence)?$", r"^country / place of residence", r"country of residence"):
        return give("", (_pick(opts, "united states") or _pick(opts, "usa") or _pick(opts, "us")) if opts else "United States")
    if _has(lab, r"work permit", r"right to work") and _has(lab, r"\beu\b|europe|uk\b|united kingdom|canada"):
        return give("", _pick(opts, "no") if opts else "No", heads_up="This posting asks for a work permit outside the US.")

    # Where you are: a question naming a region outside the US gets an honest "no" and a heads-up.
    if _has(lab, *_REGION):
        if re.search(_US_WORDS, lab):
            return give("", _pick(opts, "yes") if opts else "Yes")
        if _has(lab, r"latin america|latam|europe|canada|mexico|brazil|argentina|colombia|india|asia|africa|"
                      r"\buk\b|united kingdom|philippines|australia|emea|apac"):
            return give("", _pick(opts, "no") if opts else "No",
                        heads_up="This posting asks for someone based outside the US.")

    # Voluntary self-identification: the user's choice, "decline" by default.
    for key, pats in (("veteran", (r"veteran", r"protected veteran")),
                      ("disability", (r"disabilit",)),
                      ("race", (r"\brace\b", r"ethnic", r"hispanic", r"latino")),
                      ("gender", (r"\bgender\b", r"\bsex\b", r"pronoun"))):
        if _has(lab, *pats) and not _has(lab, r"sponsor"):
            v = answers.get(key) or DECLINE
            return give(key, _pick(opts, v) if opts else ("" if v == DECLINE else v),
                        note="" if opts or v != DECLINE else "Left blank (you chose not to say).")

    simple = [
        ("first_name", (r"^first name", r"^given name", r"^legal first")),
        ("last_name", (r"^last name", r"^surname", r"^family name", r"^legal last")),
        ("preferred_name", (r"preferred (?:first )?name",)),  # blank: the first name, below
        ("email", (r"e-?mail",)),
        ("phone", (r"phone", r"mobile", r"cell")),
        ("linkedin", (r"linkedin",)),
        ("github", (r"github",)),
        ("portfolio", (r"portfolio", r"personal (?:web)?site", r"^website", r"other website")),
        ("school", (r"school", r"university", r"college", r"institution")),
        ("major", (r"major", r"field of study", r"discipline")),
        ("grad_date", (r"graduat",)),
        ("gpa", (r"\bgpa\b", r"grade point")),
        ("salary", (r"salary", r"compensation", r"pay (?:expectation|requirement)", r"desired pay")),
        ("address", (r"street address", r"^address(?: line 1)?$", r"home address")),
        ("zip", (r"\bzip\b", r"postal code", r"post code")),
        ("state", (r"^state$", r"^state/province$", r"^province$")),
        ("start", (r"start date", r"earliest (?:start|date)", r"when (?:can|could) you start", r"available to (?:start|begin)",
                   r"begin work", r"how soon (?:are you available|can you (?:start|join|begin))", r"join after", r"availability to start",
                   r"notice period")),
        ("how_heard", (r"how did you (?:hear|find|learn)", r"where did you (?:hear|find|see)", r"referral source",
                       r"^source$")),
        ("years", (r"years of (?:professional |relevant |work )?experience", r"how many years")),
    ]
    if _has(lab, r"(?:what|which) state do you (?:currently )?(?:reside|live)", r"in which state do you (?:currently )?(?:reside|live)",
            r"^state of residence", r"^current state"):
        st = answers.get("state") or ""
        return give("state", (_pick(opts, st) or _pick(opts, _STATE_NAMES.get(st.upper(), ""))) if opts else (st or None))
    if lab in ("city", "city town", "town city"):  # an address form's own City field (Workday), next to a State field
        return give("city", answers.get("city") or None)
    if _has(lab, r"(?:what|which) city do you (?:currently )?(?:reside|live)", r"^current city"):
        return give("city", (_pick(opts, answers.get("city") or "") if opts else answers.get("city")) or None)
    if _has(lab, r"country of (?:legal )?residence", r"which country do you (?:currently )?(?:reside|live)"):
        return give("", (_pick(opts, "united states") or _pick(opts, "usa") or _pick(opts, "us")) if opts else "United States")
    if _has(lab, r"^(?:full )?name$", r"^your name$", r"^full name", r"^full legal name", r"^legal name"):
        full = f"{answers.get('first_name', '')} {answers.get('last_name', '')}".strip()
        return give("first_name", full or None)
    if _has(lab, r"^(?:current )?location(?: \((?:city|city, state)\))?$", r"^city(?:,? state)?$", r"^location \(city\)",
            r"where (?:are you|do you) (?:currently )?(?:located|live|based|reside)", r"^where do you live", r"where are you (?:located|based)", r"current (?:city|location)"):
        city = ", ".join(x for x in (answers.get("city"), answers.get("state")) if x)
        return give("city", city or None)
    if _has(lab, r"18 years", r"at least 18", r"over 18", r"legal age", r"age of 18", r"18 or older"):
        return yesno("over_18")
    if _has(lab, r"relocat", r"(?:be |are you )?located in (?:the )?[\w .,-]+ (?:area|region) (?:within|by)"):
        return yesno("relocate")
    if _has(lab, r"in[- ]office", r"in the office", r"on[- ]?site", r"onsite", r"hybrid", r"\d days? (?:a|per) week in", r"commute"):
        return yesno("onsite")
    if _has(lab, r"(?:ever )?(?:been )?(?:previously )?(?:employed|worked) (?:by|for|at)", r"former employee",
            r"relatives?\b", r"family members?", r"related to (?:any|an) employee"):
        v = answers.get("no_ties") or ""
        return give("no_ties", (_pick(opts, "no") if opts else "No") if v == "yes" else None,
                    "" if v == "yes" else "Answer this one yourself.")
    if _has(lab, r"non-?compete", r"non-?solicit", r"restrictive covenant"):
        v = answers.get("no_covenants") or ""
        return give("no_covenants", (_pick(opts, "no") if opts else "No") if v == "yes" else None,
                    "" if v == "yes" else "Answer this one yourself.")
    m = re.search(r"(?:at least|minimum of|\b)(\d{1,2})\+? years", lab)
    if m and _has(lab, r"^(?:do|have) you|^are you|^how many") and opts and not _has(lab, r"\bwith\b|\bin (?!this field|the field)"):
        try:
            have = float(answers.get("years") or "")
        except ValueError:
            have = None
        if have is not None:
            ok = have >= int(m.group(1))
            return give("years", _pick(opts, "yes" if ok else "no"),
                        heads_up="" if ok else f"Asks for {m.group(1)}+ years; you have {have:g}.")
    if _has(lab, r"experience \(?in months\)?", r"months of (?:relevant )?experience"):
        try:
            return give("years", str(round(float(answers.get("years") or "") * 12)))
        except ValueError:
            return give("years", None)
    if _has(lab, r"privacy (?:notice|policy)", r"data (?:privacy )?consent", r"i (?:acknowledge|agree|consent|confirm)",
            r"by submitting", r"background check", r"acknowledg",
            r"^terms (?:and|&) conditions", r"^privacy (?:statement|notice)", r"privacy act notice") and not _has(lab, r"text message|\bsms\b|marketing"):
        for pat in (r"^(?:yes|i agree|i acknowledge|i consent|agree|acknowledge|i understand|i confirm)", r"agree|acknowledge|consent"):
            for o in opts:
                if re.search(pat, o.lower()):
                    return give("", o, note="An acknowledgement the form requires.")
        if not opts:
            return give("", None, "An acknowledgement: tick it yourself after reading it.")
    if _has(lab, r"text messages?", r"\bsms\b"):
        return give("", _pick(opts, "no") if opts else None, "No text messages, unless you want them.")
    if _has(lab, r"current (?:employer|company)", r"most recent (?:employer|company)", r"^(?:current )?company(?: name)?$"):
        return give("current_company", answers.get("current_company") or None)
    if _has(lab, r"current (?:job )?title", r"most recent (?:job )?title"):
        return give("current_title", answers.get("current_title") or None)
    if _has(lab, r"notice period"):
        v = answers.get("notice_days") or ""
        return give("notice_days", (v if "day" in lab or not v.isdigit() else f"{v} days") if v else None)
    if _has(lab, r"highest (?:completed )?(?:level of )?(?:degree|education)", r"highest level of (?:completed )?education", r"^degree", r"education level"):
        v = answers.get("degree") or ""
        return give("degree", (_pick(opts, v) or _pick(opts, v.replace("'", ""))) if opts else v)
    if _has(lab, r"how did you (?:hear|find|learn)", r"where did you (?:hear|find|see)", r"referral source", r"^source$"):
        v = answers.get("how_heard") or ""
        return give("how_heard", _how_heard(opts, v) if opts else (v or None))
    if _has(lab, r"preferred (?:first )?name") and not answers.get("preferred_name"):
        return give("first_name", answers.get("first_name") or None)
    for key, pats in simple:
        if _has(lab, *pats):
            if key == "years" and _has(lab, r"\bwith\b|\bin\b"):
                break  # "years of experience with Spark": the user knows, not a general figure
            v = answers.get(key) or ""
            if opts:
                return give(key, _pick(opts, v) if v else None)
            return give(key, v or None, note="" if v else f"Fill in “{FIELDS[key][0]}” in your application answers.")
    return out
