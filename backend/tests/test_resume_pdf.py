"""The ATS-friendly PDF: real, well-spaced text in reading order that reads back whole, on as many pages as needed."""

import io

from pypdf import PdfReader

from app import resume_ats
from app.resume_pdf import MARGIN, PAGE_W, build_pdf, width, winansi

RESUME = {
    "contact": {"name": "José Núñez", "email": "jose@example.com", "phone": "(617) 555-0100", "location": "Boston, MA",
                "links": ["linkedin.com/in/josenunez", "https://github.com/jn"]},
    "summary": "Data engineer with 3 years on AWS, Snowflake and dbt; cut warehouse cost 32% – “gold” tables for finance.",
    "experience": [{"title": "Data Engineer", "company": "Acme (Holdings) Corp", "location": "New York, NY", "start": "Jan 2022",
                    "end": "Present", "bullets": ["Built 40+ Airflow DAGs moving 2 TB a day from Kafka into Snowflake with "
                                                  "dbt models, data tests and alerting for the finance team's dashboards."] * 3},
                   {"title": "Data Analyst Intern", "company": "Beta Inc.", "location": "Remote", "start": "May 2021",
                    "end": "Aug 2021", "bullets": ["Automated weekly KPI reports in Python and SQL, saving 6 hours a week."]}],
    "projects": [{"name": "Fraud scoring", "detail": "Kafka, Spark", "bullets": ["Scored 10k events a second."]}],
    "education": [{"degree": "MS Data Science", "school": "Northeastern University", "location": "Boston, MA",
                   "start": "Sep 2019", "end": "May 2021", "detail": "GPA 3.9"}],
    "skills": [{"group": "Languages", "items": ["Python", "SQL"]}, {"group": "Data", "items": ["Snowflake", "dbt", "Kafka"]}],
    "certifications": ["AWS Certified Data Engineer – Associate"],
}


def _text(data: bytes) -> tuple[str, PdfReader]:
    rd = PdfReader(io.BytesIO(data))
    return "\n".join(p.extract_text() for p in rd.pages), rd


def test_pdf_reads_back_whole_with_spaces_accents_and_order():
    data = build_pdf(RESUME)
    assert data.startswith(b"%PDF-1.4") and data.rstrip().endswith(b"%%EOF")
    text, rd = _text(data)
    assert resume_ats.roundtrip(RESUME, data) == []
    assert "José Núñez" in text and "cut warehouse cost 32% – “gold” tables" in text
    assert "Acme (Holdings) Corp" in text  # parentheses escaped, not lost
    # Reading order: experience, then projects, then education (not a new graduate), headings in capitals.
    assert text.index("EXPERIENCE") < text.index("Data Engineer, Acme") < text.index("PROJECTS") < text.index("EDUCATION")
    assert rd.metadata.title == "José Núñez Resume"
    links = [a.get_object()["/A"]["/URI"] for a in rd.pages[0]["/Annots"]]
    assert links == ["mailto:jose@example.com", "https://linkedin.com/in/josenunez", "https://github.com/jn"]


def test_long_resume_flows_onto_more_pages_and_lines_stay_in_the_margins():
    r = dict(RESUME, experience=RESUME["experience"] * 8)
    data = build_pdf(r)
    text, rd = _text(data)
    assert len(rd.pages) >= 2 and resume_ats.roundtrip(r, data) == []
    room = PAGE_W - 2 * MARGIN
    # Every body line fits between the margins (the name line is bigger type).
    for line in text.splitlines()[1:]:
        assert width(line.lstrip("• "), False, 10) <= room + 1, line


def test_characters_the_standard_fonts_lack_get_their_plain_form():
    assert winansi("Zoë – “AI” → ML ≥ 3 yrs ✓") == "Zoë – “AI” -> ML >= 3 yrs ?"
    assert winansi("Łódź") == "Lódz"  # kept where WinAnsi has the letter, else its plain form


def test_a_word_wider_than_the_line_is_cut_not_lost():
    url = "https://example.com/" + "a" * 200
    r = {"contact": {"name": "A B"}, "summary": url}
    text, _ = _text(build_pdf(r))
    assert url in text.replace("\n", "")
