"""Reference matching: printed DOI, surname, year, and the strict check. Pure functions only."""

import pytest

from zotwise.refs.match import (BIBLIOGRAPHIC, PRINTED_DOI, CrossrefWork, check, extract_doi, string_surname_ok,
                                 work_from_message)

ACS = ("Varnley, C. L.; Osk, E. Y.; Pendry, D.; Quell, S.; Harrow, S. M. Formation of Ligand Patches on "
       "Invented Chromatographic Surfaces. Langmuir 2019, 35, 16770–16779.")
NO_TITLE = "C. Tarvo, J. Imbrel, G.M. Cloff, Nature 444 (2006) 383."


def _work(**over) -> CrossrefWork:
    base = dict(doi="10.5555/langmuir.test.0001", title="Formation of Ligand Patches on Invented "
                "Chromatographic Surfaces", family="Varnley", year=2019, volume="35", first_page="16770", score=88.0)
    base.update(over)
    return CrossrefWork(**base)


def test_message_fields_first_author_by_sequence_and_first_page():
    msg = {"DOI": "10.1/X", "title": ["A <i>t</i>itle"], "score": 50.5, "volume": "444", "page": "383-387",
           "issued": {"date-parts": [[2006, 11]]},
           "author": [{"family": "Imbrel", "sequence": "additional"}, {"family": "Tarvo", "sequence": "first"}]}
    w = work_from_message(msg)
    assert (w.doi, w.family, w.year, w.volume, w.first_page, w.score) == ("10.1/x", "Tarvo", 2006, "444", "383", 50.5)


@pytest.mark.parametrize("text, doi", [
    ("Smith, J. Title. J. Chem. 2001, 1, 2. doi:10.5555/ja001234.", "10.5555/ja001234"),
    ("Smith J (2001) Title. https://doi.org/10.5555/S0000-0000(01)00123-4).", "10.5555/s0000-0000(01)00123-4"),
    ("Smith J. 2001. Title. Nature 1:2", None),
])
def test_printed_doi_extracted_with_trailing_punctuation_stripped(text, doi):
    assert extract_doi(text) == doi


@pytest.mark.parametrize("text, family, ok", [
    (ACS, "Varnley", True),
    (NO_TITLE, "Tarvo", True),                                   # initials first, G.M. skipped
    ("Okarido M, Tanvel Y. 2008. Structure.", "Okarido", True),
    ("van der Brakel, J. D. On continuity. 1873.", "van der Brakel", True),
    ("Gárnez-Pélos, A. Title. 2001.", "Garnez-Pelos", True),   # diacritics removed
    ("Smithson, J. Title. 2001.", "Smith", False),              # whole tokens, never a prefix
    ("Osk, E. Y.; Varnley, C. L. Title.", "Varnley", False),  # only the first author counts
    # Compound surnames: the string's surname as a whole word of Crossref's family name.
    ("J.D. Lumeno, Title. 2010.", "Ferro da Lumeno", True),
    ("Lumeno JD. Title. 2010.", "Ferro da Lumeno", True),
    ("Ferro, A. Title. 2010.", "Ferro da Lumeno", True),
    ("da Costa, A. Title. 2010.", "Ferro da Lumeno", False),     # a particle alone is no surname word
    ("Li, X. Title. 2010.", "Lin", False),                      # whole word only
    ("Li, X. Title. 2010.", "Liang", False),
    ("Li, X. Title. 2010.", "Lin Li", True),
    ("Lumen, J. Title. 2010.", "Ferro da Lumeno", False),
])
def test_surname_is_the_first_one_the_string_gives(text, family, ok):
    assert string_surname_ok(text, family) is ok


def test_bibliographic_accepted_on_surname_year_volume_and_page():
    v = check(ACS, _work(title="A different title altogether"), BIBLIOGRAPHIC)
    assert v.accepted and v.checks["volume_page"]["ok"] and not v.checks["title"]["ok"]


def test_bibliographic_accepted_on_surname_year_and_title_without_volume():
    v = check(ACS, _work(volume=None, first_page=None), BIBLIOGRAPHIC)
    assert v.accepted and v.checks["title"]["ok"]


def test_volume_and_page_without_title_in_string():
    assert check(NO_TITLE, _work(family="Tarvo", year=2006, volume="444", first_page="383", title="Visualization"),
                 BIBLIOGRAPHIC).accepted


def test_year_within_one_accepted_online_versus_print():
    assert check(ACS, _work(year=2018), BIBLIOGRAPHIC).accepted
    assert check(ACS, _work(year=2020), BIBLIOGRAPHIC).accepted


def test_near_miss_same_title_wrong_year_by_two_rejected():
    v = check(ACS, _work(year=2017), BIBLIOGRAPHIC)
    assert not v.accepted and v.reason == "year" and v.checks["title"]["ok"]


def test_near_miss_right_surname_wrong_volume_rejected():
    v = check(ACS, _work(volume="36", title="Ligand patches elsewhere"), BIBLIOGRAPHIC)
    assert not v.accepted and v.reason == "volume_page_or_title"


def test_wrong_first_page_and_no_title_rejected():
    assert not check(ACS, _work(first_page="16771", title="Other"), BIBLIOGRAPHIC).accepted


def test_wrong_surname_rejected_even_with_everything_else():
    v = check(ACS, _work(family="Quell"), BIBLIOGRAPHIC)
    assert not v.accepted and v.reason == "surname"


def test_printed_doi_needs_only_surname_and_year():
    assert check(ACS, _work(volume=None, first_page=None, title="Other"), PRINTED_DOI).accepted


def test_printed_doi_rejected_when_surname_disagrees():
    v = check(ACS, _work(family="Smith"), PRINTED_DOI)
    assert not v.accepted and v.reason == "surname"


def test_no_author_in_crossref_rejected():
    assert check(ACS, _work(family=None), BIBLIOGRAPHIC).reason == "surname"


def test_evidence_fields_recorded_per_check():
    v = check(ACS, _work(), BIBLIOGRAPHIC)
    assert set(v.checks) == {"surname", "year", "volume_page", "title", "record_type"}
    assert v.checks["year"] == {"string": [2019], "crossref": 2019, "ok": True}
    assert v.checks["volume_page"]["crossref"] == ["35", "16770"]


PRL = "Orl, H.; Venn, Y. Title words. Phys. Rev. Lett. 2006, 88, 120345."


def test_article_number_stands_in_for_missing_page():
    w = _work(family="Orl", year=2006, volume="88", first_page=None, article_number="120345", title="Other")
    v = check(PRL, w, BIBLIOGRAPHIC)
    assert v.accepted and v.checks["volume_page"]["crossref"] == ["88", "120345"]


def test_article_number_mismatch_still_fails():
    w = _work(family="Orl", year=2006, volume="88", first_page=None, article_number="120346", title="Other")
    assert check(PRL, w, BIBLIOGRAPHIC).reason == "volume_page_or_title"


def test_page_mismatch_fails_even_when_article_number_would_agree():
    # Crossref has a page, so the article number is not consulted: the page decides.
    w = _work(family="Orl", year=2006, volume="88", first_page="1", article_number="120345", title="Other")
    assert check(PRL, w, BIBLIOGRAPHIC).reason == "volume_page_or_title"


def test_article_number_read_from_message():
    msg = {"DOI": "10.5555/X", "article-number": "120345", "volume": "88",
           "author": [{"family": "Orl", "sequence": "first"}], "issued": {"date-parts": [[2006]]}}
    w = work_from_message(msg)
    assert (w.first_page, w.article_number) == (None, "120345")
