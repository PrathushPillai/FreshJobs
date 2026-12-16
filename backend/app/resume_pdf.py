"""An ATS-friendly PDF from a structured resume, written with the standard library only.

Same layout as the Word file (`resume_docx.blocks`): one column, no tables, images, headers or footers, contact
details in the body, standard headings. Text is real text in the standard Helvetica fonts (WinAnsi encoding), with
the spaces written out, so any parser's text extraction gets the words apart and in reading order; links and the
email address are clickable. Measured with Adobe's core font metrics, which pypdf ships.
"""

from __future__ import annotations

import re
import unicodedata
import zlib
from datetime import datetime, timezone

from pypdf._codecs.core_font_metrics import CORE_FONT_METRICS

from app.resume_docx import _clean, blocks

PAGE_W, PAGE_H = 612.0, 792.0  # US Letter, points
MARGIN = 54.0  # 0.75 in, as the Word file
SIZES = {"name": 16.0, "contact": 9.5, "heading": 11.5, "para": 10.0, "bullet": 10.0}
LEADING = 1.25
BULLET_INDENT = 16.0
HEADING_BEFORE, HEADING_AFTER = 9.0, 4.0
DEFAULT_AFTER = 2.0  # points; a block's own "after" is in twentieths of a point, as in Word
ROLE_GAP = 4.0

_FONTS = {False: ("F1", "Helvetica"), True: ("F2", "Helvetica-Bold")}
_WIDTHS = {b: CORE_FONT_METRICS[name].character_widths for b, (_, name) in _FONTS.items()}
# Typographic characters WinAnsi has no slot for, spelt the plain way.
_PLAIN = {"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2015": "-", "\u2212": "-", "\u00a0": " ", "\u2009": " ",
          "\u202f": " ", "\u2007": " ", "\u200b": "", "\u2060": "", "\u2192": "->", "\u2264": "<=", "\u2265": ">=",
          "\u0141": "L", "\u0142": "l", "\u0110": "D", "\u0111": "d", "\u0131": "i"}


def winansi(text: str) -> str:
    """The text in characters the standard fonts can show: as it is where WinAnsi has the character, else its plain
    form (accents dropped as a last resort, "?" when nothing is left)."""
    out = []
    for ch in text:
        ch = _PLAIN.get(ch, ch)
        try:
            ch.encode("cp1252")
            out.append(ch)
            continue
        except UnicodeEncodeError:
            pass
        base = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
        try:
            base.encode("cp1252")
            out.append(base)
        except UnicodeEncodeError:
            out.append("?")
    return "".join(out)


def width(text: str, bold: bool, size: float) -> float:
    w = _WIDTHS[bold]
    default = w.get("default", 556)
    return sum(w.get(ch, default) for ch in text) * size / 1000.0


def _literal(text: str) -> str:
    raw = text.encode("cp1252", "replace").decode("latin-1")
    return "(" + raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


def _wrap(runs: list[tuple[str, bool]], size: float, room: float) -> list[list[tuple[str, bool]]]:
    """Lines of (text, bold) pieces, words never split unless one word is wider than the line."""
    words: list[tuple[str, bool]] = []  # each word carries the space before it
    for text, bold in runs:
        for w in re.split(r"(\s+)", winansi(text)):
            if not w:
                continue
            if w.isspace():
                words.append((" ", bold))
            else:
                words.append((w, bold))
    lines: list[list[tuple[str, bool]]] = []
    line: list[tuple[str, bool]] = []
    used = 0.0
    for w, bold in words:
        ww = width(w, bold, size)
        if w == " ":
            if line:
                line.append((w, bold))
                used += ww
            continue
        if line and used + ww > room:
            while line and line[-1][0] == " ":
                used -= width(" ", line[-1][1], size)
                line.pop()
            lines.append(line)
            line, used = [], 0.0
        while ww > room and len(w) > 1:  # a URL or token wider than the line: cut it
            cut = len(w)
            while cut > 1 and width(w[:cut], bold, size) > room:
                cut -= 1
            lines.append([(w[:cut], bold)])
            w = w[cut:]
            ww = width(w, bold, size)
        line.append((w, bold))
        used += ww
    while line and line[-1][0] == " ":
        line.pop()
    if line:
        lines.append(line)
    return lines


def _merge(line: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    for text, bold in line:
        if out and out[-1][1] == bold:
            out[-1] = (out[-1][0] + text, bold)
        else:
            out.append((text, bold))
    return out


def _link_target(part: str) -> str | None:
    p = part.strip()
    if re.fullmatch(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", p):
        return "mailto:" + p
    if re.match(r"(https?://)?(www\.)?[\w-]+(\.[\w-]+)+(/\S*)?$", p) and "." in p:
        return p if p.startswith("http") else "https://" + p
    return None


class _Pages:
    def __init__(self) -> None:
        self.pages: list[tuple[list[str], list[tuple[float, float, float, float, str]]]] = []
        self.new()

    def new(self) -> None:
        self.ops: list[str] = []
        self.links: list[tuple[float, float, float, float, str]] = []
        self.pages.append((self.ops, self.links))
        self.y = PAGE_H - MARGIN

    def room(self, need: float) -> None:
        if self.y - need < MARGIN:
            self.new()

    def text_line(self, x: float, pieces: list[tuple[str, bool]], size: float) -> None:
        ops = [f"BT 1 0 0 1 {x:.2f} {self.y:.2f} Tm"]
        for text, bold in _merge(pieces):
            ops.append(f"/{_FONTS[bold][0]} {size:g} Tf {_literal(text)} Tj")
        ops.append("ET")
        self.ops.append(" ".join(ops))


def build_pdf(r: dict) -> bytes:
    """The PDF file's bytes: US Letter, 0.75-inch margins, every page in the same plain layout."""
    pg = _Pages()
    room = PAGE_W - 2 * MARGIN
    items = blocks(r)
    for n, (kind, runs, after) in enumerate(items):
        size = SIZES[kind]
        if kind == "para" and runs and runs[0][1] and n and (items[n - 1][0] == "bullet" or items[n - 1][2] in (20, 40)):
            pg.y -= ROLE_GAP  # a new role, school or project: a little air above its bold first line
        lh = size * LEADING
        if kind == "heading":
            # Keep a heading with at least two lines of what follows it.
            pg.room(HEADING_BEFORE + lh + HEADING_AFTER + 2 * SIZES["para"] * LEADING)
            if pg.y < PAGE_H - MARGIN:
                pg.y -= HEADING_BEFORE
            pg.y -= size
            text = winansi(runs[0][0]).upper()
            pg.text_line(MARGIN, [(text, True)], size)
            rule = pg.y - 3.5
            pg.ops.append(f"0.27 0.27 0.27 RG 0.6 w {MARGIN:.2f} {rule:.2f} m {PAGE_W - MARGIN:.2f} {rule:.2f} l S")
            pg.y -= (lh - size) + HEADING_AFTER + 2
            continue
        left = MARGIN + (BULLET_INDENT if kind == "bullet" else 0)
        lines = _wrap(runs, size, room - (left - MARGIN))
        for i, line in enumerate(lines):
            pg.room(lh)
            pg.y -= size
            if kind in ("name", "contact"):
                w = sum(width(t, b, size) for t, b in line)
                x = MARGIN + (room - w) / 2
            else:
                x = left
            if kind == "bullet" and i == 0:
                pg.text_line(MARGIN + 5, [("•", False)], size)
            pg.text_line(x, line, size)
            if kind == "contact":
                # Clickable email and links: find each part's place on this line.
                pos = x
                text = "".join(t for t, _ in line)
                for part in re.split(r"( \| )", text):
                    pw = width(part, False, size)
                    target = _link_target(part) if part != " | " else None
                    if target:
                        pg.links.append((pos, pg.y - 2.5, pos + pw, pg.y + size - 1, target))
                    pos += pw
            pg.y -= lh - size
        pg.y -= (after / 20.0) if after is not None else DEFAULT_AFTER
    return _assemble(pg.pages, _clean((r.get("contact") or {}).get("name")))


def _pdf_string(text: str) -> str:
    """A text string for the document info: UTF-16 when it isn't plain ASCII."""
    if all(32 <= ord(c) < 127 for c in text):
        return "(" + text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"
    return "<FEFF" + text.encode("utf-16-be").hex().upper() + ">"


def _assemble(pages, name: str) -> bytes:
    objs: list[bytes] = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    catalog = add(b"")  # filled in below
    page_tree = add(b"")
    fonts = {key: add(f"<< /Type /Font /Subtype /Type1 /BaseFont /{base} /Encoding /WinAnsiEncoding >>".encode())
             for key, base in _FONTS.values()}
    font_res = " ".join(f"/{k} {n} 0 R" for k, n in fonts.items())
    kids = []
    for ops, links in pages:
        stream = zlib.compress("\n".join(ops).encode("latin-1"))
        content = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream")
        annots = []
        for x1, y1, x2, y2, uri in links:
            annots.append(add((f"<< /Type /Annot /Subtype /Link /Rect [{x1:.2f} {y1:.2f} {x2:.2f} {y2:.2f}] /Border [0 0 0] "
                               f"/A << /S /URI /URI {_pdf_string(uri)} >> >>").encode()))
        annot_ref = f" /Annots [{' '.join(f'{a} 0 R' for a in annots)}]" if annots else ""
        kids.append(add((f"<< /Type /Page /Parent {page_tree} 0 R /MediaBox [0 0 {PAGE_W:g} {PAGE_H:g}] "
                         f"/Resources << /Font << {font_res} >> >> /Contents {content} 0 R{annot_ref} >>").encode()))
    objs[page_tree - 1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    objs[catalog - 1] = f"<< /Type /Catalog /Pages {page_tree} 0 R /Lang (en-US) >>".encode()
    title = f"{name} Resume" if name else "Resume"
    stamp = datetime.now(timezone.utc).strftime("D:%Y%m%d%H%M%SZ")
    info = add((f"<< /Title {_pdf_string(title)} /Author {_pdf_string(name or 'Resume')} /Creator (FreshJobs) "
                f"/Producer (FreshJobs) /CreationDate ({stamp}) >>").encode())

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root %d 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, catalog, info, xref)
    return bytes(out)
