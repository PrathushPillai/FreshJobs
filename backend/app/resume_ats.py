"""Resume structuring, faithfulness checks and the AI calls behind the ATS resume builder.

The AI (Groq's free tier, a model of its own so the visa reader's daily tokens are untouched) only *reads* and
*rewords*. Everything it returns is checked by rules here before anyone sees it:
- structure(): the resume as sections (RESUME_SCHEMA), copied, not written; `unfaithful_structure` rejects any
  bullet, title or employer that isn't in the resume text.
- invented(): what a rewritten resume says that the original never did: skills the original doesn't name (in any
  spelling `matching.SKILLS` knows), and numbers (2M, 30%, 5 years) it doesn't contain. An edit with either is
  dropped.
"""

from __future__ import annotations

import json
import logging
import re
import time

from app.config import settings
from app.matching import extract_skills

log = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
import os

MODEL = os.environ.get("RESUME_AI_MODEL", "openai/gpt-oss-20b")  # strict structured outputs; its own free daily tokens
# Tried in turn when one is at its per-minute limit (each model has its own free limits). The 120b model's daily
# tokens are shared with the visa reader, so it is only the overflow.
FALLBACK_MODELS = ("openai/gpt-oss-20b", "openai/gpt-oss-120b")
EFFORT = os.environ.get("RESUME_AI_EFFORT", "medium")  # medium rewrote bullets; low left them unchanged
MAX_RESUME_CHARS = 12_000

_STR = {"type": "string"}
_STRS = {"type": "array", "items": _STR}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


RESUME_SCHEMA = _obj({
    "contact": _obj({"name": _STR, "email": _STR, "phone": _STR, "location": _STR, "links": _STRS}),
    "summary": _STR,
    "experience": {"type": "array", "items": _obj({"title": _STR, "company": _STR, "location": _STR, "start": _STR,
                                                   "end": _STR, "bullets": _STRS})},
    "projects": {"type": "array", "items": _obj({"name": _STR, "detail": _STR, "bullets": _STRS})},
    "education": {"type": "array", "items": _obj({"degree": _STR, "school": _STR, "location": _STR, "start": _STR,
                                                  "end": _STR, "detail": _STR})},
    "skills": {"type": "array", "items": _obj({"group": _STR, "items": _STRS})},
    "certifications": _STRS,
})

STRUCTURE_PROMPT = """You turn the plain text of a resume into JSON sections. Copy, never write:
- Every value must be text that appears in the resume (you may fix spacing, capitalisation and broken words such as "Data Engineerwith" -> "Data Engineer with").
- Keep every bullet, in order, word for word. Do not merge, shorten, summarise or improve anything.
- Dates as written, but months as three-letter English abbreviations with a 4-digit year ("Jan 2023"); a current role ends with "Present".
- A section the resume doesn't have is an empty string or an empty list. Don't guess missing facts.
- Skills: the resume's own skill groups and items; if it has one flat list, use one group named "Technical Skills"."""


MAX_WAIT_SECONDS = 45


def _retry_after(resp) -> float | None:
    try:
        return float(resp.headers.get("retry-after"))
    except (TypeError, ValueError):
        m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", resp.text)
        return (int(m.group(1) or 0) * 60 + float(m.group(2))) if m else None


def _groq(messages: list[dict], schema: dict, name: str, max_tokens: int = 6000, http=None, effort: str | None = None) -> tuple[dict | None, int]:
    """One structured Groq call: (parsed JSON or None, tokens used). Raises httpx.HTTPStatusError on an error
    answer (a 429 carries Retry-After) so the caller can tell the user to try again shortly."""
    import httpx

    payload = {"model": MODEL, "messages": messages, "max_completion_tokens": max_tokens,
               "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}},
               "reasoning_effort": effort or EFFORT, "include_reasoning": False}
    own = http is None
    http = http or httpx.Client(timeout=120)
    try:
        models = [payload["model"]] + [m for m in FALLBACK_MODELS if m != payload["model"]]
        m = 0
        for attempt in range(6):
            payload["model"] = models[m]
            resp = http.post(GROQ_URL, json=payload, headers={"Authorization": f"Bearer {settings.groq_api_key}"})
            if resp.status_code == 400 and "tool_use_failed" in resp.text and attempt < 5:
                continue  # gpt-oss sometimes answers with a tool call; the same request usually works again
            if resp.status_code == 429 and attempt < 5:
                # The free plan's per-minute token limit is per model: try the next model first, then wait as
                # long as Groq says. A daily limit asks for far longer; that one is passed on.
                if m + 1 < len(models):
                    m += 1
                    continue
                wait = _retry_after(resp)
                if wait is not None and wait <= MAX_WAIT_SECONDS:
                    time.sleep(wait + 0.5)
                    m = 0
                    continue
            break
        resp.raise_for_status()
    finally:
        if own:
            http.close()
    data = resp.json()
    tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
    choice = (data.get("choices") or [{}])[0]
    if choice.get("finish_reason") not in (None, "stop"):
        return None, tokens
    try:
        out = json.loads((choice.get("message") or {}).get("content") or "")
    except ValueError:
        return None, tokens
    return (out if isinstance(out, dict) else None), tokens


# --- faithfulness -------------------------------------------------------------------------------------------

def _squash(s: str) -> str:
    """Letters and digits only, lower case: spacing, punctuation and line breaks don't count."""
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


_NUMBER = re.compile(r"(?<![\w.])\$?\d[\d,]*(?:\.\d+)?\s*(?:%|\+|[kmb](?![a-z])|x(?![a-z]))?", re.I)


def numbers(text: str) -> set[str]:
    """Every figure in a text, normalised: "2M", "30%", "$1.5k", "5+" -> {"2m", "30%", "1.5k", "5"}."""
    out = set()
    for m in _NUMBER.finditer(text or ""):
        n = re.sub(r"[\s,$+]", "", m.group(0).lower())
        if n:
            out.add(n)
    return out


def unfaithful_structure(r: dict, source: str) -> list[str]:
    """Pieces of a structured resume that aren't in its source text (empty when it was copied faithfully).
    Compared with spacing and punctuation ignored, since the AI may repair a run-together PDF's spacing."""
    src = _squash(source)
    bad = []

    def check(label: str, value: str) -> None:
        v = _squash(value)
        if len(v) >= 3 and v not in src:
            bad.append(f"{label}: {value[:80]}")

    for e in r.get("experience") or []:
        check("title", e.get("title", ""))
        check("employer", e.get("company", ""))
        for b in e.get("bullets") or []:
            check("bullet", b)
    for p in r.get("projects") or []:
        for b in p.get("bullets") or []:
            check("bullet", b)
    for e in r.get("education") or []:
        check("school", e.get("school", ""))
    return bad


def resume_text_of(r: dict) -> str:
    """All the words of a structured resume, for the checks below."""
    parts = [r.get("summary", "")]
    for e in r.get("experience") or []:
        parts += [e.get("title", ""), e.get("company", ""), *(e.get("bullets") or [])]
    for p in r.get("projects") or []:
        parts += [p.get("name", ""), p.get("detail", ""), *(p.get("bullets") or [])]
    for e in r.get("education") or []:
        parts += [e.get("degree", ""), e.get("school", ""), e.get("detail", "")]
    for g in r.get("skills") or []:
        parts += list(g.get("items") or [])
    parts += list(r.get("certifications") or [])
    return "\n".join(str(p) for p in parts if p)


# Words a rewrite may add without claiming anything: action verbs, joining words, résumé boilerplate.
_FREE_WORDS = set("""
a an the and or but of in on at to for from by with into over under per via as than that which who while across
within through using use used uses including include includes plus also both each all its their his her our
is are was were be been being has have had
experience experienced years year skilled skills proficient background focus focused hands handson
role roles work worked working team teams
achieved administered analyzed analysed architected automated boosted built built collaborated collaborating
completed configured consolidated contributed coordinated created cut cutting decreased defined delivered delivering
deployed deploying designed designing developed developing drove enabled engineered established expanded
implemented implementing improved improving increased increasing integrated introduced launched led leading
lifted lifting maintained maintaining managed managing migrated migrating modeled modelled monitored optimized
optimizing orchestrated owned partnered performed produced programmed raised ran reduced reducing refactored
rewrote rewriting resolved resolving scaled shipped simplified solved spearheaded streamlined supported tested
trained training transformed tuned upgraded wrote writing building creating running serving processing loading
achieving helped help fixed fixing made making added adding did doing involved responsible
""".split())
_WORD = re.compile(r"[a-z][a-z'+#.-]*[a-z+#]|[a-z]")


def _content_words(text: str) -> set[str]:
    """Lower-case words of a text with skill names taken out (skills are checked on their own) and simple plurals
    and -ing/-ed forms folded, so "services" matches "service"."""
    from app.matching import _SKILL_RX

    t = (text or "").lower()
    for rx in _SKILL_RX.values():
        t = rx.sub(" ", t)
    out = set()
    for w in _WORD.findall(t):
        w = w.strip(".'-")
        for suffix in ("ies", "es", "s", "ing", "ed"):
            if len(w) > len(suffix) + 3 and w.endswith(suffix) and not w.endswith("ss"):
                w = w[: -len(suffix)]
                break
        out.add(w[:-1] if len(w) > 4 and w.endswith("e") else w)  # "service"/"services", "handle"/"handling"
    return out


_FREE_STEMS = {w for x in _FREE_WORDS for w in _content_words(x)}
MAX_NEW_WORDS = 1  # one new descriptive word is wording; more is a new claim ("ensuring high availability")
_SENIOR = re.compile(r"(?<![a-z])(senior|sr|lead|staff|principal|head|chief|director|manager)(?![a-z])", re.I)
_ROLE_NOUN = re.compile(r"(?<![a-z])((?:[a-z+#./-]+ ){0,3}(?:engineer|developer|analyst|scientist|architect|"
                        r"administrator|consultant|designer|manager|specialist|programmer))(?![a-z])", re.I)


# Words that say the work was shared; a rewrite must keep one (or another), never claim the work alone.
_SHARED = re.compile(r"(?<![a-z])(help(?:ed|ing)?|assist(?:ed|ing)?|support(?:ed|ing)|involved|contribut(?:ed|ing)|"
                     r"participat(?:ed|ing)|collaborat(?:ed|ing)|partner(?:ed|ing)|co-[a-z]+|with (?:the|a|my|our) team|"
                     r"as part of|team of)(?![a-z])", re.I)


def new_claims(new_text: str, original_text: str, ownership: bool = True) -> list[str]:
    """What a rewrite claims beyond its original, in words: added descriptive words ("enhancing transaction
    handling"), a seniority the resume never states, or a job title it never holds."""
    out = []
    added = sorted(_content_words(new_text) - _content_words(original_text) - _FREE_STEMS)
    if len(added) > MAX_NEW_WORDS:
        out.append("new claims: " + ", ".join(added[:6]))
    for m in _SENIOR.finditer(new_text or ""):
        if not re.search(r"(?<![a-z])" + m.group(1) + r"(?![a-z])", original_text or "", re.I):
            out.append(f"seniority: {m.group(1)}")
    if ownership and _SHARED.search(original_text or "") and not _SHARED.search(new_text or ""):
        # "Helped the team write tests" -> "Wrote tests" claims the work alone.
        out.append("ownership: the original says " + repr(_SHARED.search(original_text).group(0)))
    flat = _squash(original_text)
    for m in _ROLE_NOUN.finditer(new_text or ""):
        title = m.group(1)
        words = title.split()
        # The title as the resume writes it, or its last two words ("Data Engineer" in "Big Data Engineer").
        if _squash(title) not in flat and _squash(" ".join(words[-2:])) not in flat:
            out.append(f"title: {title}")
    return out


def invented(new_text: str, original_text: str) -> list[str]:
    """What new_text claims that original_text doesn't: skills it never names, figures it never gives."""
    have = set(extract_skills(original_text))
    out = []
    for s in extract_skills(new_text):
        if s in have:
            continue
        said = _surface(s, new_text) or s
        # Plain wording that the skill list also counts ("data pipelines" for ETL) isn't claiming a tool; the
        # skill's own name or an acronym is.
        if said == said.lower() and " " in said and s.lower() not in said.lower():
            continue
        out.append(f"skill: {s}")
    old_numbers = numbers(original_text)
    out += [f"figure: {n}" for n in sorted(numbers(new_text) - old_numbers)]
    return out


# --- structuring ----------------------------------------------------------------------------------------------

_GLUED = re.compile(r"(?<![A-Za-z])(from|to|by|of|in|over|under|than|about|per|at|for|with|and|[a-z]{3,}(?:ing|ed))(\d)")


def unglue_numbers(text: str) -> str:
    """A run-together PDF glues figures to the word before them ("from120ms to45ms", "processing40M"); parsers
    then miss the figure. Only after a joining word or an -ing/-ed verb, so "EC2", "S3" and "H1B" stay."""
    return _GLUED.sub(r"\1 \2", text or "")


def structure(text: str, http=None) -> tuple[dict | None, list[str], int]:
    """The resume as sections: (structured resume or None, problems, tokens). A structure with any piece not
    found in the text is still returned, with the problems listed, so the user sees and can fix it."""
    text = unglue_numbers((text or "").strip()[:MAX_RESUME_CHARS])
    if len(text) < 200:
        return None, ["the resume text is too short to read"], 0
    out, tokens = _groq([{"role": "system", "content": STRUCTURE_PROMPT}, {"role": "user", "content": text}],
                        RESUME_SCHEMA, "resume", http=http, effort="low")  # copying needs no thought
    if out is None:
        return None, ["the AI reader gave no usable answer; try again"], tokens
    return out, unfaithful_structure(out, text), tokens


# --- tailoring to one job -----------------------------------------------------------------------------------

_BULLET_EDITS = {"type": "array", "items": _obj({"from": {"type": "integer"}, "text": _STR})}
TAILOR_SCHEMA = _obj({
    "summary": _STR,
    "experience": {"type": "array", "items": _obj({"role": {"type": "integer"}, "bullets": _BULLET_EDITS})},
    "projects": {"type": "array", "items": _obj({"project": {"type": "integer"}, "bullets": _BULLET_EDITS})},
    "suggestions": _STRS,
})
RETRY_SCHEMA = _obj({"fixes": {"type": "array", "items": _obj({"id": _STR, "text": _STR})}})
RETRY_PROMPT = """Each item is a resume line ("original") and a reworded version ("your_text") that was rejected for the reason in "problem": it named a skill or figure the original doesn't state, or dropped one it does. Rewrite each from the original: keep its facts and figures, add nothing, keep the improvement in wording. Answer with the same ids."""

TAILOR_PROMPT = """You tailor a resume to one job posting so an applicant tracking system and a recruiter see the match. The candidate's facts are fixed: you only reword and reorder.

Rules (an edit that breaks one is thrown away):
1. Never add a skill, tool, method, employer, title, degree, duty or number that the resume doesn't already state, not even one the work implies. Do not move a skill into a job's bullet unless a bullet of that same job already mentions it.
2. Keep every figure exactly as written (2M, 40%, $18K).
3. Use the posting's own words for things the candidate already has: if the posting says "Amazon Web Services" and the resume says "AWS", write "Amazon Web Services (AWS)".
4. Each bullet: start with a strong action verb (past tense; present tense for a current role), name the tool, end with the result only if the resume gives one. Keep how much of the work was theirs: "helped", "assisted", "contributed to", "involved in", "supported" stay (a stronger verb that keeps it is fine: "Contributed to migrating"). Never add a purpose or outcome clause the original doesn't state ("ensuring high availability", "enhancing performance", "streamlining deployment"). One or two lines, no first person, no filler adjectives ("robust", "cutting-edge", "comprehensive", "seamless").
5. Order bullets within each job by relevance to the posting. Return every bullet ("from" is its 0-based index in that job's original list); a bullet that is already strong can be returned unchanged.
6. Summary: 2-3 sentences: the candidate's own most relevant job title exactly as the resume gives it (never the posting's title unless the resume has held it, never a seniority such as "Senior" the resume doesn't show), their years as the resume states them, and the most relevant skills the resume shows. No claims such as "proven track record".
7. suggestions: up to 5 short notes about requirements the resume doesn't show ("The posting asks for Terraform; if you have used it, say where."). Never claim the candidate has them."""


def _job_block(title: str, company: str, description: str) -> str:
    return f"Job title: {title}\nEmployer: {company}\n\nPosting:\n{(description or '')[:7000]}"


def tailor(r: dict, title: str, company: str, description: str, http=None) -> tuple[dict | None, dict, int]:
    """The resume reworded for one job: (tailored resume or None, report, tokens). Every AI edit is checked against
    the original; an edit that invents a skill or a figure goes back to the AI once with the reason, and if it
    still does, the original text stays. Skills are reordered and respelled by rules (`tailor_skills`)."""
    messages = [{"role": "system", "content": TAILOR_PROMPT},
                {"role": "user", "content": _job_block(title, company, description)
                 + "\n\nResume (JSON):\n" + json.dumps(r, ensure_ascii=False)}]
    out, tokens = _groq(messages, TAILOR_SCHEMA, "tailored_resume", max_tokens=8000, http=http)
    if out is None:
        return None, {"rejected": [], "suggestions": [], "changed": 0, "origin": {}}, tokens
    new = json.loads(json.dumps(r))  # a deep copy: unchanged parts stay exactly as they were
    # Each proposed edit: id -> (proposed text, original text, what it may draw on)
    proposals: dict[str, tuple[str, str, str]] = {}
    order: dict[tuple[str, int], list[int]] = {}
    for section, key in (("experience", "role"), ("projects", "project")):
        items = new.get(section) or []
        for edit in out.get(section) or []:
            i = edit.get(key)
            if not isinstance(i, int) or not 0 <= i < len(items):
                continue
            old = items[i].get("bullets") or []
            scope = "\n".join([*old, str(items[i].get("title") or items[i].get("name") or ""), str(items[i].get("detail") or "")])
            seen: list[int] = []
            for b in edit.get("bullets") or []:
                j = b.get("from")
                if isinstance(j, int) and 0 <= j < len(old) and j not in seen:
                    seen.append(j)
                    proposals[f"{section}:{i}:{j}"] = (str(b.get("text") or ""), old[j], scope)
            order[(section, i)] = seen + [j for j in range(len(old)) if j not in seen]  # never lose a bullet
    if str(out.get("summary") or "").strip():
        proposals["summary"] = (str(out["summary"]), r.get("summary") or "", resume_text_of(r))

    def problems(text: str, original: str, scope: str) -> list[str]:
        # Skills may come from the same job's lines; descriptive words only from the line itself (a summary:
        # from the whole resume); titles from the resume's own titles.
        whole = scope == resume_text_of(r)  # the summary: checked against the whole resume, not one line
        why = invented(text, scope) + new_claims(text, original if original and not whole else scope, ownership=not whole)
        lost = numbers(original) - numbers(text)
        if lost:
            why.append("dropped figures " + ", ".join(sorted(lost)))
        return why if text.strip() else ["empty"]

    accepted = {k: v[0].strip() for k, v in proposals.items() if not problems(*v)}
    failed = {k: problems(*v) for k, v in proposals.items() if k not in accepted}
    rejected: list[dict] = []
    if failed:  # one more try for just those, with the reason
        ask = [{"id": k, "original": proposals[k][1], "your_text": proposals[k][0],
                "problem": "; ".join(w) + " (the resume doesn't state it here)"} for k, w in failed.items()]
        try:  # small on purpose: the free plan counts tokens per minute
            retry, more = _groq([{"role": "system", "content": RETRY_PROMPT},
                                 {"role": "user", "content": json.dumps(ask, ensure_ascii=False)}],
                                RETRY_SCHEMA, "fixes", max_tokens=2000, http=http)
        except Exception:  # noqa: BLE001 - a refused retry keeps the original text
            retry, more = None, 0
        tokens += more
        for f in (retry or {}).get("fixes") or []:
            k = f.get("id")
            if k in failed and not problems(str(f.get("text") or ""), proposals[k][1], proposals[k][2]):
                accepted[k] = str(f["text"]).strip()
        for k, why in failed.items():
            if k not in accepted:
                rejected.append({"where": _where(k), "text": proposals[k][0], "why": why})
    if "summary" in accepted:
        new["summary"] = accepted["summary"]
    for (section, i), idx in order.items():
        old = r[section][i].get("bullets") or []
        new[section][i]["bullets"] = [accepted.get(f"{section}:{i}:{j}", old[j]) for j in idx]
    new["skills"] = tailor_skills(r.get("skills") or [], title, description)
    changed = sum(1 for k, v in accepted.items() if v != proposals[k][1].strip())
    # Where each tailored bullet came from ("experience:0": [2, 0, 1]), so a user can undo any one edit.
    origin = {f"{section}:{i}": idx for (section, i), idx in order.items()}
    return new, {"rejected": rejected, "suggestions": [str(s) for s in out.get("suggestions") or []][:5],
                 "changed": changed, "origin": origin}, tokens


def _where(key: str) -> str:
    if key == "summary":
        return "summary"
    section, i, j = key.split(":")
    return f"{'job' if section == 'experience' else 'project'} {int(i) + 1}, bullet {int(j) + 1}"


_ACRONYM = re.compile(r"^[A-Z][A-Z0-9/&.+-]{1,6}$")


def _acronym_pair(a: str, b: str) -> bool:
    """One is the other's acronym: "AWS" / "Amazon Web Services", "GCP" / "Google Cloud Platform" (initials of
    the long form's main words), not "REST" / "REST APIs"."""
    short, full = (a.strip(), b.strip()) if _ACRONYM.match(a.strip()) else (b.strip(), a.strip())
    if not _ACRONYM.match(short) or " " not in full:
        return False
    initials = "".join(w[0] for w in re.findall(r"[A-Za-z][A-Za-z]*", full) if w.lower() not in {"of", "and", "the", "for"})
    return initials.lower() == re.sub(r"[^A-Za-z]", "", short).lower()


def tailor_skills(skills: list[dict], title: str, description: str) -> list[dict]:
    """The same skill items, by rules: within each group the ones the posting asks for first, groups with more of
    them first, and an item the posting spells the other way (acronym vs full name) written both ways
    ("Amazon Web Services (AWS)"). Nothing is added or dropped."""
    from app.matching import _SKILL_RX

    posting = f"{title}\n{description}"
    rank: dict[str, int] = {}  # each skill the posting names -> where it first names it
    for s in extract_skills(posting):
        m = _SKILL_RX[s].search(posting) if s in _SKILL_RX else None
        rank[s] = m.start() if m else len(posting)
    never = len(posting) + 1

    def item_rank(item: str) -> int:
        hits = [rank[s] for s in extract_skills(item) if s in rank]
        return min(hits) if hits else never

    def respelled(item: str) -> str:
        for s in extract_skills(item):
            theirs, ours = _surface(s, description), _surface(s, item)
            if theirs and ours and _acronym_pair(theirs, ours) and theirs.lower() not in item.lower():
                full, short = (theirs, ours) if " " in theirs else (ours, theirs)
                return item.replace(ours, f"{full} ({short})", 1)
        return item

    groups = []
    for g in skills:
        items = [str(i) for i in g.get("items") or [] if str(i).strip()]
        items = sorted(items, key=lambda x: (item_rank(x), items.index(x)))  # the posting's order, then the resume's
        groups.append({"group": g.get("group") or "", "items": [respelled(i) for i in items]})
    # Groups holding more of what the posting asks for first; ties keep the resume's order.
    return [g for _, _, g in sorted((-sum(item_rank(i) < never for i in g["items"]), n, g) for n, g in enumerate(groups))]


# --- fixing repeated terms ------------------------------------------------------------------------------------

FIX_TARGET = 5  # mentions a repeated skill is brought down to: the skills line plus its strongest few bullets
FIX_SCHEMA = _obj({"edits": {"type": "array", "items": _obj({"id": _STR, "text": _STR})}})
FIX_PROMPT = """These resume lines repeat a skill too often, which recruiters read as keyword stuffing. For each term, take out mentions until it appears at most the number of times given in "keep_at_most" across the whole resume (its skills list already counts as one).

Rules (an edit that breaks one is thrown away):
1. Only remove words. Never add a word, never reword anything else, never change a number. Remove just the term, or a short phrase that only repeats it ("on Snowflake", "in Snowflake"), and keep the sentence grammatical.
2. Keep the term once in the summary if it is there (remove its other mentions in the summary), and in the one bullet per job that shows the most substantial work with it; take it out of the others first.
3. Never remove another skill or tool.
4. Change as few lines as possible. Answer only the lines you changed, with their ids."""


def _editable_lines(r: dict) -> dict[str, str]:
    """The lines a fix may change, by id: the summary and every bullet."""
    out = {"summary": r.get("summary") or ""}
    for section in ("experience", "projects"):
        for i, item in enumerate(r.get(section) or []):
            for k, b in enumerate(item.get("bullets") or []):
                out[f"{section}:{i}:{k}"] = b
    return out


def _label(r: dict, key: str) -> str:
    if key == "summary":
        return "Summary"
    section, i, _ = key.split(":")
    item = r[section][int(i)]
    return f"{item.get('title')}, {item.get('company')}" if section == "experience" else item.get("name") or "Project"


def removal_problems(new: str, old: str, terms: set[str]) -> list[str]:
    """Why an edit isn't a pure removal of repeated terms: a word added, a number changed, another skill dropped,
    or no repeated term taken out."""
    why = []
    if not new.strip():
        why.append("empty")
    words = lambda t: set(re.findall(r"[a-z0-9+#]+", (t or "").lower()))  # noqa: E731
    added = words(new) - words(old)  # a removal adds no word at all, not even a joining one
    if added:
        why.append("added words: " + ", ".join(sorted(added)[:5]))
    if numbers(new) != numbers(old):
        why.append("a number changed")
    lost = {s for s in set(extract_skills(old)) - set(extract_skills(new)) if s not in terms}
    if lost:
        why.append("removed " + ", ".join(sorted(lost)))
    if not any(mentions(t, new) < mentions(t, old) for t in terms):
        why.append("no repeated term taken out")
    return why


def fix_repeats(r: dict, text: str, http=None) -> tuple[list[dict], list[dict], dict[str, int], int]:
    """Proposed edits that take repeated skills out of the lines where they are least needed, each checked to be
    a pure removal. Returns (edits [{key, label, before, after}], rejected, counts after the edits, tokens)."""
    counts = repeated_terms(text, r)
    if not counts:
        return [], [], {}, 0
    lines = {k: v for k, v in _editable_lines(r).items() if any(mentions(t, v) for t in counts)}
    ask = {"terms": [{"term": t, "mentions": n, "keep_at_most": FIX_TARGET} for t, n in counts.items()],
           "lines": [{"id": k, "where": _label(r, k), "text": v} for k, v in lines.items()]}
    out, tokens = _groq([{"role": "system", "content": FIX_PROMPT},
                         {"role": "user", "content": json.dumps(ask, ensure_ascii=False)}],
                        FIX_SCHEMA, "remove_repeats", max_tokens=3000, http=http)
    terms = set(counts)
    edits, rejected = [], []
    for e in (out or {}).get("edits") or []:
        key, new = e.get("id"), _squeeze(e.get("text") or "")
        if key in lines and not lines[key].rstrip().endswith(".") and new.endswith("."):
            new = new[:-1]  # keep the line's own style: no full stop it didn't have
        if key not in lines or new == lines[key].strip():
            continue
        why = removal_problems(new, lines[key], terms)
        if why:
            rejected.append({"where": _label(r, key), "text": new, "why": why})
        else:
            edits.append({"key": key, "label": _label(r, key), "before": lines[key], "after": new})
    after = text
    for e in edits:
        after = after.replace(e["before"], e["after"], 1)
    return edits, rejected, {t: mentions(t, after) for t in counts}, tokens


def _squeeze(t: str) -> str:
    """Tidies what a removal leaves behind: doubled spaces, a space before punctuation, a dangling "and"."""
    t = re.sub(r"\s{2,}", " ", t).strip()
    t = re.sub(r"\s+([,.;:)])", r"\1", t)
    t = re.sub(r"(?<![A-Za-z])(and|or|with|on|in|using),?\s*([.,;]|$)", r"\2", t)
    return t.strip(" ,;")


# --- the ATS readiness check ----------------------------------------------------------------------------------
# What a parser needs (research 2026-12-10, parser vendors' own docs: Textkernel/Sovren, RChilli; Workday,
# Greenhouse, Taleo, Ashby docs): a real text layer, a linear reading order, no tables/text boxes/headers or
# footers holding facts, standard headings, a start and end date for every role, contact details in the body.
# Page length, keyword density and one "match %" are left out: no evidence supports them, and a single number
# invites stuffing. Knockout questions (sponsorship, years), the real auto-rejection path, are shown apart.

STANDARD_HEADINGS = {"summary", "professional summary", "profile", "objective", "experience", "work experience",
                     "professional experience", "employment history", "work history", "relevant experience",
                     "education", "skills", "technical skills", "core skills", "skills and tools", "projects",
                     "academic projects", "personal projects", "certifications", "certificates", "licenses",
                     "publications", "awards", "honors", "volunteer experience", "leadership", "research experience",
                     "internships", "activities", "languages", "achievements", "technical projects"}
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
_US_PLACE = re.compile(r"\b[A-Z][a-zA-Z .'-]+,\s*(?:A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\b")


def file_checks(filename: str, data: bytes | None) -> list[dict]:
    """Problems in the uploaded file itself, which the text alone can't show: tables, text boxes, columns,
    facts in headers or footers, hidden or tiny text (docx); no text layer or a run-together text layer (PDF)."""
    from app.matching import WELL_SPACED, spacing

    if not data:
        return []
    out = []
    name = (filename or "").lower()
    if name.endswith(".pdf") or data[:4] == b"%PDF":
        from pypdf import PdfReader
        import io

        try:
            pages = PdfReader(io.BytesIO(data)).pages
            text = "\n".join(p.extract_text() or "" for p in pages)
        except Exception:  # noqa: BLE001
            return [{"id": "pdf_unreadable", "level": "fail", "text": "The PDF can't be opened as text; parsers will see nothing."}]
        if len(text.strip()) < 200:
            out.append({"id": "no_text_layer", "level": "fail",
                        "text": "The PDF has almost no selectable text (a scan or an image), so an ATS reads an empty resume."})
        elif spacing(text) < WELL_SPACED:
            out.append({"id": "run_together", "level": "fail",
                        "text": "Words in the PDF's text run together (\"DataEngineerwith…\"), so keyword searches can miss "
                                "your skills and titles. The ATS-friendly file below fixes this."})
        if len(pages) > 0 and any("/XObject" in (p.get("/Resources") or {}) for p in pages) and len(text.strip()) < 400:
            out.append({"id": "image_text", "level": "warn", "text": "Much of the PDF seems to be images; text inside images isn't read."})
        return out
    if name.endswith(".docx") or data[:2] == b"PK":
        import io
        import zipfile

        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            doc = z.read("word/document.xml").decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return [{"id": "docx_unreadable", "level": "fail", "text": "The Word file can't be opened."}]
        if re.search(r"<w:tbl[\s>/]", doc):
            out.append({"id": "tables", "level": "warn", "text": "Uses tables: parsers often read table cells out of order."})
        if "w:txbxContent" in doc:
            out.append({"id": "text_boxes", "level": "warn", "text": "Uses text boxes: many parsers skip their text."})
        if re.search(r'<w:cols [^>]*w:num="[2-9]"', doc):
            out.append({"id": "columns", "level": "warn", "text": "Laid out in columns: the reading order can come out mixed."})
        for part in z.namelist():
            if re.match(r"word/(header|footer)\d*\.xml", part):
                t = re.sub(r"<[^>]+>", " ", z.read(part).decode("utf-8", "ignore"))
                if _EMAIL.search(t) or _PHONE.search(t):
                    out.append({"id": "contact_in_header", "level": "fail",
                                "text": "Your contact details are in the page header or footer, which parsers often skip."})
                    break
        if "<w:vanish/>" in doc or re.search(r'<w:color w:val="(?:FFFFFF|ffffff)"', doc):
            out.append({"id": "hidden_text", "level": "fail",
                        "text": "Has hidden or white text. Parsers show it to recruiters as plain text, and it gets resumes rejected."})
        if re.search(r'<w:sz w:val="(?:[1-9]|1[0-3])"/>', doc):
            out.append({"id": "tiny_text", "level": "warn", "text": "Has text under 7 pt, which reads as hidden keywords."})
    return out


def text_checks(text: str, r: dict | None) -> list[dict]:
    """Checks on the resume's text and its structure (from structure())."""
    out = []
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    heads = {re.sub(r"[^a-z ]", "", l.lower()).strip() for l in lines if len(l) < 40}
    found = heads & STANDARD_HEADINGS
    if not {"experience", "work experience", "professional experience", "employment history", "work history",
            "relevant experience", "research experience", "internships"} & found:
        out.append({"id": "no_experience_heading", "level": "warn",
                    "text": "No standard \"Experience\" heading found; parsers use headings to find your work history."})
    if "education" not in found:
        out.append({"id": "no_education_heading", "level": "warn", "text": "No \"Education\" heading found."})
    if not _EMAIL.search(text or ""):
        out.append({"id": "no_email", "level": "fail", "text": "No email address found in the text."})
    if not _PHONE.search(text or ""):
        out.append({"id": "no_phone", "level": "warn", "text": "No phone number found; a US number helps recruiters reach you."})
    if not _US_PLACE.search(text or ""):
        out.append({"id": "no_location", "level": "warn",
                    "text": "No US \"City, ST\" location found; recruiters filter by location in nearly every search."})
    if r:
        for e in r.get("experience") or []:
            if not (e.get("start") and e.get("end")):
                out.append({"id": "role_dates", "level": "warn",
                            "text": f"\"{e.get('title') or 'A role'}\" at {e.get('company') or '?'} has no complete start and end date."})
        if not r.get("experience"):
            out.append({"id": "no_roles", "level": "warn", "text": "No jobs or internships could be read."})
        skills = [i for g in r.get("skills") or [] for i in g.get("items") or []]
        if not skills:
            out.append({"id": "no_skills", "level": "warn", "text": "No skills section; recruiters search skills in almost every search."})
        stuffed = list(repeated_terms(text, r))
        if stuffed:
            out.append({"id": "stuffing", "level": "warn",
                        "text": f"{', '.join(stuffed)} repeated 8+ times; repeating a term adds nothing to AI matching and looks like stuffing."})
    return out


STUFFED_AT = 8  # mentions of one skill that read as keyword stuffing


def mentions(term: str, text: str) -> int:
    """How often a skill is named, as a whole word ("SQL" not inside "PostgreSQL")."""
    return len(re.findall(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", text or "", re.I))


def repeated_terms(text: str, r: dict, at: int = STUFFED_AT) -> dict[str, int]:
    """The resume's skills named at least `at` times in its text, most first."""
    counts = {s: mentions(s, text) for s in extract_skills(resume_text_of(r))}
    return dict(sorted(((s, n) for s, n in counts.items() if n >= at), key=lambda x: -x[1]))


_WEIGHTS = {"fail": 25, "warn": 8}


def readiness(filename: str, data: bytes | None, text: str, r: dict | None) -> dict:
    """{score 0-100, checks: [{id, level, text}], passed: [..]}: how reliably an ATS reads this resume."""
    problems = file_checks(filename, data) + text_checks(text, r)
    score = max(0, 100 - sum(_WEIGHTS.get(p["level"], 0) for p in problems))
    return {"score": score, "checks": problems}


def roundtrip(r: dict, docx: bytes) -> list[str]:
    """What a parser reading our own file would lose: every contact field, title, employer, date, school and skill
    must come back from the file's text, and each job's title before its bullets. Empty when the file is sound."""
    from app.matching import resume_text

    text = resume_text("resume.docx", docx)
    flat = _squash(text)
    lost = []
    c = r.get("contact") or {}
    for k in ("name", "email", "phone", "location"):
        if _squash(c.get(k, "")) and _squash(c.get(k, "")) not in flat:
            lost.append(f"{k}: {c.get(k)}")
    pos = -1
    for e in r.get("experience") or []:
        for k in ("title", "company", "start", "end"):
            v = _squash(e.get(k, ""))
            if v and v not in flat:
                lost.append(f"{k}: {e.get(k)}")
        t = flat.find(_squash(e.get("title", "")), pos + 1) if _squash(e.get("title", "")) else pos
        if t < pos:
            lost.append(f"order: {e.get('title')}")
        pos = max(pos, t)
        for b in e.get("bullets") or []:
            if _squash(b) and _squash(b) not in flat:
                lost.append(f"bullet: {b[:60]}")
    for e in r.get("education") or []:
        if _squash(e.get("school", "")) and _squash(e.get("school", "")) not in flat:
            lost.append(f"school: {e.get('school')}")
    for g in r.get("skills") or []:
        for i in g.get("items") or []:
            if _squash(i) and _squash(i) not in flat:
                lost.append(f"skill: {i}")
    return lost


# --- fit with one job ----------------------------------------------------------------------------------------

def _surface(skill: str, text: str) -> str | None:
    """How a text writes a skill ("Amazon Web Services", "AWS"), or None."""
    from app.matching import _SKILL_RX

    rx = _SKILL_RX.get(skill)
    m = rx.search(text or "") if rx else None
    return m.group(0) if m else None


def job_fit(r: dict, resume_text: str, title: str, description: str) -> dict:
    """Skills the posting names: on the resume in the posting's own spelling, on it in another spelling (write
    both), or not on it (never added for you). And whether the resume carries the job's title."""
    from app.matching import GENERIC_SKILLS

    wanted = extract_skills(f"{title}\n{description}")
    have = set(extract_skills(resume_text))
    present, respell, missing = [], [], []
    for s in wanted:
        if s not in have:
            missing.append(s)
            continue
        theirs, ours = _surface(s, description) or s, _surface(s, resume_text) or s
        if _acronym_pair(theirs, ours) and theirs.lower() not in (resume_text or "").lower():
            respell.append({"skill": s, "posting": theirs, "resume": ours})
        else:
            present.append(s)
    core = [s for s in wanted if s not in GENERIC_SKILLS] or wanted
    covered = [s for s in core if s in have]
    title_words = [w for w in re.findall(r"[a-z]+", (title or "").lower()) if w not in
                   {"senior", "sr", "junior", "jr", "lead", "staff", "principal", "i", "ii", "iii", "iv", "and", "of", "the", "remote", "intern"}]
    titles = " ".join([str(e.get("title") or "") for e in r.get("experience") or []] + [str(r.get("summary") or "")]).lower()
    has_title = bool(title_words) and all(re.search(r"(?<![a-z])" + re.escape(w), titles) for w in title_words)
    return {"present": present, "respell": respell, "missing": missing, "core_total": len(core),
            "core_covered": len(covered), "title_on_resume": has_title}
