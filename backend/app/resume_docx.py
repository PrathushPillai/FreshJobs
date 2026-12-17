"""An ATS-friendly Word file (.docx) from a structured resume, written with the standard library only.

The layout is what resume parsers read most reliably: one column, no tables, text boxes, headers or footers,
images or icons; contact details in the body at the top; standard section headings; each role as
"Title, Company, Location" then "Mon YYYY – Mon YYYY" on its own line; bullets as real Word list paragraphs.

The structured resume is a dict (see app/resume_ats.py RESUME_SCHEMA):
  {"contact": {"name", "email", "phone", "location", "links": [..]}, "summary": str,
   "experience": [{"title", "company", "location", "start", "end", "bullets": [..]}],
   "projects": [{"name", "detail", "bullets": [..]}], "education": [{"degree", "school", "location", "start", "end",
   "detail"}], "skills": [{"group", "items": [..]}], "certifications": [..]}
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date
from xml.sax.saxutils import escape

FONT = "Calibri"
BODY_SIZE = 21  # half-points: 10.5 pt
NAME_SIZE = 32
HEADING_SIZE = 24

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
</Types>"""

_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
</Relationships>"""

_DOC_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'

_STYLES = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles {_W}>
<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="{FONT}" w:hAnsi="{FONT}" w:cs="{FONT}"/><w:sz w:val="{BODY_SIZE}"/></w:rPr></w:rPrDefault>
<w:pPrDefault><w:pPr><w:spacing w:after="40" w:line="252" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>
<w:pPr><w:keepNext/><w:spacing w:before="200" w:after="60"/><w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="444444"/></w:pBdr><w:outlineLvl w:val="0"/></w:pPr>
<w:rPr><w:b/><w:caps/><w:sz w:val="{HEADING_SIZE}"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="ListBullet"><w:name w:val="List Bullet"/><w:basedOn w:val="Normal"/>
<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:ind w:left="360" w:hanging="216"/><w:spacing w:after="20"/></w:pPr></w:style>
</w:styles>"""

_NUMBERING = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:numbering {_W}>
<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="singleLevel"/>
<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/><w:lvlJc w:val="left"/>
<w:pPr><w:ind w:left="360" w:hanging="216"/></w:pPr><w:rPr><w:rFonts w:ascii="{FONT}" w:hAnsi="{FONT}"/></w:rPr></w:lvl></w:abstractNum>
<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
</w:numbering>"""


def _run(text: str, bold: bool = False, size: int | None = None) -> str:
    props = ("<w:b/>" if bold else "") + (f'<w:sz w:val="{size}"/>' if size else "")
    return f'<w:r>{f"<w:rPr>{props}</w:rPr>" if props else ""}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def _para(runs: str, style: str | None = None, align: str | None = None, after: int | None = None) -> str:
    ppr = (f'<w:pStyle w:val="{style}"/>' if style else "") + (f'<w:spacing w:after="{after}"/>' if after is not None else "") \
        + (f'<w:jc w:val="{align}"/>' if align else "")
    return f"<w:p>{f'<w:pPr>{ppr}</w:pPr>' if ppr else ''}{runs}</w:p>"


# Icons, emoji, icon-font glyphs (private use) and replacement characters: parsers drop them or show junk, so the
# ATS-friendly file leaves them out (resume_ats.symbol_checks flags them in an uploaded file).
SYMBOLS = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\uE000-\uF8FF\uFFFD\uFE0F]")


def _clean(s) -> str:
    return " ".join(SYMBOLS.sub(" ", str(s or "")).split())


def _dates(start, end) -> str:
    start, end = _clean(start), _clean(end)
    if start and end:
        return f"{start} - {end}"  # a plain hyphen: every parser reads it
    return start or end


def _join(*parts, sep: str = ", ") -> str:
    return sep.join(p for p in (_clean(x) for x in parts) if p)


def is_student_or_new_grad(r: dict, today: date | None = None) -> bool:
    """Still studying, or graduated in the last year or so: an education entry that ends this year or later,
    last year, or says Present/Expected."""
    year = (today or date.today()).year
    for e in r.get("education") or []:
        end = str(e.get("end") or "")
        if (re.search(r"(?<![a-z])(present|current|expected|now|anticipated)(?![a-z])", end, re.I)
                or re.search(r"(?<![a-z])(expected|anticipated) (graduation|completion|\w+ (19|20)\d\d)", str(e.get("detail") or ""), re.I)):
            return True
        m = re.search(r"(19|20)\d\d", end)
        if m and int(m.group(0)) >= year - 1:
            return True
    return False


def blocks(r: dict) -> list[tuple[str, list[tuple[str, bool]], int | None]]:
    """The resume as layout blocks in reading order, shared by the Word and PDF files: (kind, runs, space after),
    kind one of name, contact, heading, para, bullet; runs are (text, bold); space after in twentieths of a point
    (None: the default)."""
    out: list[tuple[str, list[tuple[str, bool]], int | None]] = []
    c = r.get("contact") or {}
    if _clean(c.get("name")):
        out.append(("name", [(_clean(c["name"]), True)], 20))
    line = _join(c.get("location"), c.get("phone"), c.get("email"), *(c.get("links") or []), sep=" | ")
    if line:
        out.append(("contact", [(line, False)], 80))

    def heading(t: str) -> None:
        out.append(("heading", [(t, False)], None))

    if _clean(r.get("summary")):
        heading("Summary")
        out.append(("para", [(_clean(r["summary"]), False)], None))

    def education() -> None:
        heading("Education")
        for e in r["education"]:
            out.append(("para", [(_join(e.get("degree"), e.get("school"), e.get("location")), True)], 0))
            d = _dates(e.get("start"), e.get("end"))
            if d or _clean(e.get("detail")):
                out.append(("para", [(_join(d, e.get("detail"), sep=" | "), False)], 40))

    # A student or new graduate leads with education (career-centre guidance: Harvard, MIT, NACE); everyone
    # else with experience.
    early = bool(r.get("education")) and is_student_or_new_grad(r)
    if early:
        education()
    skills = [g for g in (r.get("skills") or []) if [i for i in g.get("items") or [] if _clean(i)]]
    if skills:
        heading("Skills")
        for g in skills:
            items = ", ".join(_clean(i) for i in g["items"] if _clean(i))
            out.append(("para", ([(_clean(g.get("group")) + ": ", True)] if _clean(g.get("group")) else []) + [(items, False)], None))
    if r.get("experience"):
        heading("Experience")
        for e in r["experience"]:
            out.append(("para", [(_join(e.get("title"), e.get("company"), e.get("location")), True)], 0))
            d = _dates(e.get("start"), e.get("end"))
            if d:
                out.append(("para", [(d, False)], 20))
            out.extend(("bullet", [(_clean(b), False)], None) for b in e.get("bullets") or [] if _clean(b))
    if r.get("projects"):
        heading("Projects")
        for p in r["projects"]:
            out.append(("para", [(_clean(p.get("name")), True)] + ([(" – " + _clean(p["detail"]), False)] if _clean(p.get("detail")) else []), 20))
            out.extend(("bullet", [(_clean(b), False)], None) for b in p.get("bullets") or [] if _clean(b))
    if r.get("education") and not early:
        education()
    certs = [_clean(x) for x in r.get("certifications") or [] if _clean(x)]
    if certs:
        heading("Certifications")
        out.extend(("bullet", [(x, False)], None) for x in certs)
    return out


def body_paragraphs(r: dict) -> list[str]:
    """The document body as WordprocessingML paragraphs, in reading order."""
    out = []
    for kind, runs, after in blocks(r):
        text = "".join(_run(t, bold=b, size=NAME_SIZE if kind == "name" else None) for t, b in runs)
        out.append(_para(text, style={"heading": "Heading1", "bullet": "ListBullet"}.get(kind),
                         align="center" if kind in ("name", "contact") else None, after=after))
    return out


def build_docx(r: dict) -> bytes:
    """The .docx file's bytes. US Letter, 0.75-inch margins, no header or footer."""
    body = "".join(body_paragraphs(r))
    sect = '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1080" w:right="1080" w:bottom="1080" w:left="1080" w:header="0" w:footer="0" w:gutter="0"/></w:sectPr>'
    document = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:document {_W}><w:body>{body}{sect}</w:body></w:document>'
    name = escape(_clean((r.get("contact") or {}).get("name")) or "Resume")
    core = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<cp:coreProperties '
            'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>' + name + " Resume</dc:title><dc:creator>" + name
            + "</dc:creator></cp:coreProperties>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/_rels/document.xml.rels", _DOC_RELS)
        z.writestr("word/document.xml", document)
        z.writestr("word/styles.xml", _STYLES)
        z.writestr("word/numbering.xml", _NUMBERING)
        z.writestr("docProps/core.xml", core)
    return buf.getvalue()
