"""Titles as shown (normalize.clean_title)."""
from app.pipeline.normalize import clean_title


def test_html_entities_in_titles_are_decoded():
    assert clean_title("Territory Development Executive &#8211; Heavy Truck Software") == \
        "Territory Development Executive \u2013 Heavy Truck Software"
    assert clean_title("Analytics &amp;amp; Sales") == "Analytics & Sales"
    assert clean_title("R&D Engineer") == "R&D Engineer" and clean_title("AT&T Engineer; Tier 2") == "AT&T Engineer; Tier 2"
