

def test_clean_title():
    from app.pipeline.normalize import clean_title

    assert clean_title("(USA) Produce Lead") == "Produce Lead"
    assert clean_title(":Line Cook") == "Line Cook"
    assert clean_title("- Admissions Counselor") == "Admissions Counselor"
    assert clean_title(".NET Developer") == ".NET Developer"
    assert clean_title("C++  Developer") == "C++ Developer"
    assert clean_title("---") == "---"  # never empty


def test_mojibake_titles_are_repaired():
    from app.pipeline.normalize import clean_title

    assert clean_title("Python Data Analyst â€“ Entry Level") == "Python Data Analyst – Entry Level"
    assert clean_title("CafÃ© Manager") == "Café Manager"
    assert clean_title("Café Manager – Lead") == "Café Manager – Lead"  # already right: unchanged


def test_labelled_years_field():
    """Staffing posts write "Minimum years of experience: 8" (walkthrough 2026-12-13: shown as "Not stated")."""
    from app.pipeline.normalize import experience_years
    assert experience_years("Minimum years of experience: 8") == 8
    assert experience_years("Years of experience: 5+") == 5
    assert experience_years("Years of experience required: 4") == 4
    assert experience_years("Years of experience: 3.5") is None
