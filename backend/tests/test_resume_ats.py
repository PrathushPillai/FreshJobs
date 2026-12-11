"""The ATS resume builder: the Word file, the read-back check, the readiness checks, the job fit, and the AI
tailoring's guards. The AI is always mocked here (never call a real AI API from tests)."""

import base64
import io
import json
import zipfile
from xml.dom import minidom

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_up
from tests.test_matching import fake_embed

from app import matching, resume_ats
from app.config import settings
from app.main import app
from app.models import Company
from app.pipeline import scoring
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.resume_docx import build_docx
from app.sources import NormalizedJob

RESUME = {
    "contact": {"name": "Jordan Lee", "email": "jordan@example.com", "phone": "(617) 555-0142", "location": "Boston, MA",
                "links": ["linkedin.com/in/jordanlee"]},
    "summary": "Data engineer with 3+ years building batch and streaming pipelines on AWS.",
    "experience": [
        {"title": "Data Engineer", "company": "Brightwave Analytics", "location": "Boston, MA", "start": "Jan 2023",
         "end": "Present", "bullets": ["Built Airflow DAGs that load 2M rows/day from Kafka into Snowflake, cutting latency by 40%",
                                       "Rewrote legacy PySpark jobs, reducing EMR costs by $18K per month",
                                       "Partnered with analysts on 30+ dbt models for finance reporting"]},
        {"title": "Data Analyst Intern", "company": "Northbridge Health", "location": "Cambridge, MA", "start": "May 2022",
         "end": "Aug 2022", "bullets": ["Automated weekly KPI dashboards in Tableau using SQL and Python"]},
    ],
    "projects": [],
    "education": [{"degree": "M.S. in Data Science", "school": "Northeastern University", "location": "Boston, MA",
                   "start": "Sep 2021", "end": "Dec 2022", "detail": "GPA 3.8"}],
    "skills": [{"group": "Languages", "items": ["Python", "SQL"]}, {"group": "Cloud", "items": ["AWS", "Snowflake"]},
               {"group": "Tools", "items": ["Airflow", "dbt", "Kafka", "Tableau"]}],
    "certifications": [],
}
TEXT = """Jordan Lee
Boston, MA | (617) 555-0142 | jordan@example.com | linkedin.com/in/jordanlee
SUMMARY
Data engineer with 3+ years building batch and streaming pipelines on AWS.
EXPERIENCE
Data Engineer | Brightwave Analytics | Boston, MA   Jan 2023 - Present
- Built Airflow DAGs that load 2M rows/day from Kafka into Snowflake, cutting latency by 40%
- Rewrote legacy PySpark jobs, reducing EMR costs by $18K per month
- Partnered with analysts on 30+ dbt models for finance reporting
Data Analyst Intern | Northbridge Health | Cambridge, MA   May 2022 - Aug 2022
- Automated weekly KPI dashboards in Tableau using SQL and Python
EDUCATION
Northeastern University, Boston, MA - M.S. in Data Science   Sep 2021 - Dec 2022   GPA 3.8
SKILLS
Languages: Python, SQL   Cloud: AWS, Snowflake   Tools: Airflow, dbt, Kafka, Tableau"""
POSTING = ("We need a Data Engineer to build pipelines on Amazon Web Services with Airflow, Snowflake and Python. "
           "Terraform and Kubernetes are a plus. 2+ years of experience.")


def test_the_word_file_is_valid_one_column_and_reads_back_whole():
    data = build_docx(RESUME)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            minidom.parseString(z.read(name))  # well-formed XML
        doc = z.read("word/document.xml").decode()
        assert "<w:tbl" not in doc and "txbxContent" not in doc and not [n for n in z.namelist() if "header" in n or "footer" in n]
    assert resume_ats.roundtrip(RESUME, data) == []
    text = matching.resume_text("r.docx", data)
    assert "Jan 2023 - Present" in text and "jordan@example.com" in text.splitlines()[1]


def test_read_back_check_names_what_a_parser_would_lose():
    data = build_docx({**RESUME, "education": [], "skills": [{"group": "Tools", "items": ["Airflow"]}]})
    lost = resume_ats.roundtrip({**RESUME, "skills": [{"group": "Tools", "items": ["Airflow", "Looker"]}]}, data)
    assert lost == ["school: Northeastern University", "skill: Looker"]


def test_invented_catches_new_skills_and_figures_but_not_plain_wording():
    original = "Built pipelines on AWS, saving $18K a month"
    assert resume_ats.invented("Built data pipelines on AWS, saving $18K a month", original) == []
    assert resume_ats.invented("Built ETL pipelines on AWS with Terraform, saving $18K", original) == ["skill: ETL", "skill: Terraform"]
    assert resume_ats.invented("Built pipelines on AWS, saving $20K a month", original) == ["figure: 20k"]
    assert resume_ats.numbers("2M rows/day, 40% faster, $1.5k, 5+ years") == {"2m", "40%", "1.5k", "5"}


def test_structure_reader_problems_name_anything_not_in_the_resume():
    made_up = json.loads(json.dumps(RESUME))
    made_up["experience"][0]["bullets"].append("Led a team of 12 engineers")
    assert resume_ats.unfaithful_structure(RESUME, TEXT) == []
    assert resume_ats.unfaithful_structure(made_up, TEXT) == ["bullet: Led a team of 12 engineers"]


def _fake_groq(answers):
    """A stand-in for the AI: returns the given answers in order and records what was asked."""
    asked = []

    def fake(messages, schema, name, max_tokens=6000, http=None, effort=None):
        asked.append((name, messages))
        return answers.pop(0), 100

    return fake, asked


def test_tailoring_keeps_honest_edits_retries_invented_ones_and_never_loses_a_bullet(monkeypatch):
    first = {
        "summary": "Data Engineer with 3+ years building pipelines on Amazon Web Services (AWS) with Airflow and Terraform.",
        "experience": [{"role": 0, "bullets": [
            {"from": 1, "text": "Partnered with analysts on 30+ dbt models for finance reporting"},  # wrong pairing: drops $18K
            {"from": 0, "text": "Built Airflow DAGs loading 2M rows/day from Kafka into Snowflake, cutting latency by 40%"},
        ]}],
        "projects": [], "suggestions": ["The posting asks for Terraform; if you have used it, say where."],
    }
    retry = {"fixes": [{"id": "summary", "text": "Data Engineer with 3+ years building pipelines on Amazon Web Services (AWS) with Airflow."},
                       {"id": "experience:0:1", "text": "Rewrote legacy PySpark jobs with Kubernetes, cutting EMR costs by $18K a month"}]}
    fake, asked = _fake_groq([first, retry])
    monkeypatch.setattr(resume_ats, "_groq", fake)
    new, report, _ = resume_ats.tailor(RESUME, "Data Engineer", "Acme", POSTING)
    assert new["summary"].endswith("with Airflow.")  # the retry dropped Terraform, so it was taken
    bullets = new["experience"][0]["bullets"]
    assert bullets[0] == RESUME["experience"][0]["bullets"][1]  # still wrong after the retry: the original stays
    assert bullets[1].startswith("Built Airflow DAGs loading")
    assert len(bullets) == 3 and bullets[2] == RESUME["experience"][0]["bullets"][2]  # not returned by the AI: kept
    assert [r["where"] for r in report["rejected"]] == ["job 1, bullet 2"]
    assert report["origin"]["experience:0"] == [1, 0, 2]
    assert new["experience"][1] == RESUME["experience"][1] and resume_ats.invented(
        resume_ats.resume_text_of(new), resume_ats.resume_text_of(RESUME)) == []
    assert asked[1][0] == "fixes" and "Posting" not in asked[1][1][1]["content"]  # the retry is small


def test_skills_are_reordered_and_respelled_by_rules_never_added():
    skills = resume_ats.tailor_skills(RESUME["skills"], "Data Engineer", POSTING)
    flat = [i for g in skills for i in g["items"]]
    assert "Amazon Web Services (AWS)" in flat and "Terraform" not in flat and len(flat) == 8
    assert skills[0]["group"] == "Cloud"  # what the posting names first leads


def test_job_fit_sorts_skills_and_suggests_both_spellings_only_for_acronyms():
    fit = resume_ats.job_fit(RESUME, TEXT, "Data Engineer", POSTING)
    assert {"Terraform", "Kubernetes"} <= set(fit["missing"])
    assert fit["respell"] == [{"skill": "AWS", "posting": "Amazon Web Services", "resume": "AWS"}]
    assert fit["title_on_resume"]


def _docx(**parts):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", parts.get("doc", "<w:document><w:body><w:p/></w:body></w:document>"))
        for name, xml in parts.get("extra", {}).items():
            z.writestr(name, xml)
    return buf.getvalue()


def test_file_checks_find_tables_text_boxes_contact_in_header_and_hidden_text():
    ids = lambda data: {c["id"] for c in resume_ats.file_checks("cv.docx", data)}
    assert ids(_docx()) == set()
    assert ids(_docx(doc="<w:tbl><w:txbxContent/></w:tbl>")) == {"tables", "text_boxes"}
    assert "contact_in_header" in ids(_docx(extra={"word/header1.xml": "<w:t>jordan@example.com</w:t>"}))
    assert "hidden_text" in ids(_docx(doc='<w:r><w:rPr><w:color w:val="FFFFFF"/></w:rPr><w:t>python</w:t></w:r>'))
    check = resume_ats.readiness("cv.docx", _docx(doc="<w:tbl/>"), TEXT, RESUME)
    assert check["score"] == 92 and [c["id"] for c in check["checks"]] == ["tables"]


def test_text_checks_find_missing_dates_contact_and_headings():
    r = json.loads(json.dumps(RESUME))
    r["experience"][1]["end"] = ""
    ids = {c["id"] for c in resume_ats.text_checks("Jordan Lee\nWork: stuff", r)}
    assert {"no_experience_heading", "no_education_heading", "no_email", "no_phone", "no_location", "role_dates"} <= ids


@pytest.fixture()
def client(session, now, monkeypatch):
    monkeypatch.setattr(matching, "embed", fake_embed)
    monkeypatch.setattr(scoring, "refresh_in_background", lambda: None)
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now)
    process_company(session, acme, [NormalizedJob(external_id="1", title="Data Engineer", url="u1", locations=["Boston, MA"],
                                                  description=POSTING + " We cannot sponsor visas now or in the future.")], prefs, now)
    session.commit()
    with TestClient(app) as c:
        sign_up(c)
        yield c


def test_api_check_fit_tailor_and_download(client, monkeypatch):
    calls = []

    def fake_structure(text, http=None):
        calls.append("structure")
        return json.loads(json.dumps(RESUME)), [], 100

    monkeypatch.setattr(resume_ats, "structure", fake_structure)
    monkeypatch.setattr(resume_ats, "_groq", _fake_groq([{"summary": "Data Engineer with 3+ years on Amazon Web Services (AWS).",
                                                          "experience": [], "projects": [], "suggestions": []}])[0])
    assert client.get("/api/resume/ats").status_code == 400  # no resume yet
    client.post("/api/profile/resume", json={"filename": "cv.txt", "data_base64": base64.b64encode(TEXT.encode()).decode()})
    ats = client.get("/api/resume/ats").json()
    assert ats["readiness"]["score"] == 100 and ats["structured"]["contact"]["name"] == "Jordan Lee" and ats["our_file_lost"] == []
    client.get("/api/resume/ats")
    assert calls == ["structure"]  # read once, then saved
    job_id = client.get("/api/jobs", params={"hide_no_sponsor": False}).json()["items"][0]["id"]
    fit = client.get(f"/api/jobs/{job_id}/resume-fit").json()
    assert "Terraform" in fit["fit"]["missing"] and fit["knockouts"][0]["level"] == "fail"  # rules out sponsorship
    out = client.post(f"/api/jobs/{job_id}/tailor").json()
    assert out["tailored"]["summary"].startswith("Data Engineer with 3+ years on Amazon") and out["our_file_lost"] == []
    assert client.get(f"/api/jobs/{job_id}/resume-fit").json()["tailored"]["tailored"]["summary"] == out["tailored"]["summary"]
    r = client.post("/api/resume/docx", json={"resume": out["tailored"]})
    assert r.status_code == 200 and r.headers["x-roundtrip-lost"] == "0" and r.content[:2] == b"PK"
    assert 'filename="Jordan_Lee_Resume.docx"' in r.headers["content-disposition"]
    client.delete("/api/profile/resume")
    assert client.get(f"/api/jobs/{job_id}/resume-fit").status_code == 400


def test_tailoring_is_limited_per_day_for_ordinary_users(client, monkeypatch):
    from app import resume_api

    monkeypatch.setattr(resume_api, "TAILORINGS_PER_DAY", 0)
    sign_up(client, email="user@example.test")
    client.post("/api/profile/resume", json={"filename": "cv.txt", "data_base64": base64.b64encode(TEXT.encode()).decode()})
    job_id = client.get("/api/jobs", params={"hide_no_sponsor": False}).json()["items"][0]["id"]
    r = client.post(f"/api/jobs/{job_id}/tailor")
    assert r.status_code == 429 and "tailorings" in r.json()["detail"]


def test_new_claims_catch_added_outcomes_titles_and_seniority_but_not_rewording():
    weak = "Worked on backend stuff for the payments service using java and spring boot"
    assert resume_ats.new_claims("Developed backend services for the payments service using Java and Spring Boot.", weak) == []
    assert resume_ats.new_claims("Developed backend services for payments using Java, ensuring high availability.", weak)[0].startswith("new claims")
    titles = "Data Engineer | Brightwave\nData Analyst Intern | Northbridge"
    assert resume_ats.new_claims("Data Engineer with 3+ years", titles) == []
    claims = resume_ats.new_claims("Senior Backend Engineer with 3+ years", titles)
    assert "seniority: Senior" in claims and "title: Senior Backend Engineer" in claims


def test_acronyms_glued_figures_and_respelling():
    assert resume_ats._acronym_pair("AWS", "Amazon Web Services") and resume_ats._acronym_pair("GCP", "Google Cloud Platform")
    assert not resume_ats._acronym_pair("REST", "REST APIs")
    assert resume_ats.unglue_numbers("latency from120ms to45ms, processing40M events on EC2 and S3") == \
        "latency from 120ms to 45ms, processing 40M events on EC2 and S3"


def test_a_model_at_its_per_minute_limit_hands_over_to_the_next(monkeypatch):
    import httpx

    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body["model"])
        if body["model"] == resume_ats.FALLBACK_MODELS[0]:
            return httpx.Response(429, headers={"retry-after": "30"}, json={"error": "rate"})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": "yes"}'}}],
                                         "usage": {"total_tokens": 7}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        out, tokens = resume_ats._groq([{"role": "user", "content": "x"}], {"type": "object"}, "t", http=http)
    assert out == {"ok": "yes"} and tokens == 7 and seen == list(resume_ats.FALLBACK_MODELS)


def test_a_rewrite_never_claims_shared_work_alone():
    orig = "Helped the team with writing unit tests, coverage went from 52% to 81%"
    assert resume_ats.new_claims("Wrote unit tests, increasing coverage from 52% to 81%", orig)[0].startswith("ownership")
    assert resume_ats.new_claims("Helped the team write unit tests, increasing coverage from 52% to 81%", orig) == []
    assert resume_ats.new_claims("Moved services to Docker on AWS", "Involved in moving services to docker on AWS")
    assert resume_ats.new_claims("Contributed to moving services to Docker on AWS", "Involved in moving services to docker on AWS") == []


def test_respace_keeps_a_glued_acronym_whole():
    from app.matching import respace
    out = respace("•Trainedandservedtransformer-basedrankingmodelsinPyTorch,improvingNDCG@10by6%\nDeployedmodelsonAWS")
    assert "improving NDCG@10" in out and "on AWS" in out


def test_editing_the_sections_rescores_our_file_and_reset_reads_the_resume_again(client, monkeypatch):
    calls = []

    def fake_structure(text, http=None):
        calls.append("structure")
        return json.loads(json.dumps(RESUME)), [], 100

    monkeypatch.setattr(resume_ats, "structure", fake_structure)
    client.post("/api/profile/resume", json={"filename": "cv.txt", "data_base64": base64.b64encode(TEXT.encode()).decode()})
    ats = client.get("/api/resume/ats").json()
    assert ats["version"]["score"] == 100 and ats["version"]["lost"] == []
    edited = ats["structured"]
    edited["experience"][0]["bullets"] = ["Loaded data into Snowflake"] * 9  # the user's own repetition
    edited["experience"][1]["end"] = ""
    out = client.put("/api/resume/structured", json={"resume": edited}).json()
    assert {c["id"] for c in out["version"]["checks"]} == {"stuffing", "role_dates"} and out["version"]["score"] == 84
    again = client.get("/api/resume/ats").json()  # the edits are kept, not read again
    assert again["structured"]["experience"][0]["bullets"][0] == "Loaded data into Snowflake" and calls == ["structure"]
    assert client.delete("/api/resume/structured").json() == {"ok": True}
    assert client.get("/api/resume/ats").json()["version"]["score"] == 100 and calls == ["structure", "structure"]


def _stuffed():
    """RESUME with Snowflake named 10 times."""
    r = json.loads(json.dumps(RESUME))
    r["summary"] = "Data engineer building Snowflake pipelines and Snowflake models on Snowflake."
    r["experience"][0]["bullets"] += ["Tuned Snowflake warehouses on Snowflake", "Wrote Snowflake SQL for Snowflake reports"]
    r["experience"][1]["bullets"].append("Loaded CSV files into Snowflake with Python")
    return r


def test_fix_keeps_pure_removals_and_throws_out_anything_else(monkeypatch):
    from app.resume_docx import build_docx

    r = _stuffed()
    text = matching.resume_text("resume.docx", build_docx(r))
    assert resume_ats.repeated_terms(text, r) == {"Snowflake": 10}
    fake, asked = _fake_groq([{"edits": [
        {"id": "summary", "text": "Data engineer building Snowflake pipelines and models."},       # pure removal: kept
        {"id": "experience:0:3", "text": "Tuned warehouses."},                                       # kept, no new full stop
        {"id": "experience:0:4", "text": "Wrote SQL for financial reports"},                         # adds "financial"
        {"id": "experience:1:1", "text": "Loaded CSV files"},                                        # drops Python
        {"id": "experience:0:0", "text": "Built Airflow DAGs that load 3M rows/day from Kafka"},     # changes a number
    ]}])
    monkeypatch.setattr(resume_ats, "_groq", fake)
    edits, rejected, after, _ = resume_ats.fix_repeats(r, text)
    assert [(e["key"], e["after"]) for e in edits] == [("summary", "Data engineer building Snowflake pipelines and models."),
                                                        ("experience:0:3", "Tuned warehouses")]
    assert edits[1]["label"] == "Data Engineer, Brightwave Analytics" and after == {"Snowflake": 6}
    assert rejected[0]["why"] == ["added words: financial"] and rejected[1]["why"] == ["removed Python"]
    assert "a number changed" in rejected[2]["why"]
    lines = json.loads(asked[0][1][1]["content"])["lines"]
    assert {x["id"] for x in lines} == {"summary", "experience:0:0", "experience:0:3", "experience:0:4", "experience:1:1"}


def test_api_fix_proposes_edits_only_when_a_term_repeats(client, monkeypatch):
    monkeypatch.setattr(resume_ats, "structure", lambda text, http=None: (json.loads(json.dumps(RESUME)), [], 100))
    client.post("/api/profile/resume", json={"filename": "cv.txt", "data_base64": base64.b64encode(TEXT.encode()).decode()})
    client.get("/api/resume/ats")
    assert client.post("/api/resume/fix").json()["edits"] == []  # nothing repeats: no AI call
    client.put("/api/resume/structured", json={"resume": _stuffed()})
    monkeypatch.setattr(resume_ats, "_groq", _fake_groq([{"edits": [{"id": "experience:0:3", "text": "Tuned warehouses"}]}])[0])
    out = client.post("/api/resume/fix").json()
    assert out["before"] == {"Snowflake": 10} and out["after"] == {"Snowflake": 8} and out["edits"][0]["after"] == "Tuned warehouses"
