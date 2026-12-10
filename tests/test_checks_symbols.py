"""Old symbol-font readings, Wiley's on the page side and old Elsevier's on the quote side."""

import pytest

from zotwise.checks.match import old_symbol_reading
from zotwise.checks.pages import PdfText, make_page, normalise
from zotwise.checks.quotes import score_quote

THRESHOLD = 80


def _pdf(*raw: str) -> PdfText:
    return PdfText("x", [make_page(i + 1, r) for i, r in enumerate(raw)])


def _passes(quote: str, page: str) -> bool:
    qs = score_quote(quote, "PDF p. 1", _pdf(page), threshold=THRESHOLD)
    return qs.score is not None and qs.score >= THRESHOLD and bool(qs.numbers_ok)


@pytest.mark.parametrize("quote, page", [
    ("N_A=165 g/l; K_A=0.0321 l/g", "the isotherm parameters were N 5165 g/l; K 50.0321 l/g for the first"),
    ("4.02±0.02", "a plate height of 4.0260.02 was found"),
])
def test_old_elsevier_symbols_match_on_the_quote_reading(quote, page):
    assert _passes(quote, page)
    qs = score_quote(quote, "PDF p. 1", _pdf(page), threshold=THRESHOLD)
    assert qs.symbols


def test_wiley_equals_and_minus_on_the_page():
    page = make_page(1, "with the feed p1 ¼ 32.3 mol m/C03 at the inlet")
    assert page.text == "with the feed p1 = 32.3 mol m−3 at the inlet"
    qs = score_quote("p1 = 32.3 mol m⁻³", "PDF p. 1", _pdf("with the feed p1 ¼ 32.3 mol m/C03 at the inlet"))
    assert qs.score == 100 and qs.numbers_ok and not qs.symbols


@pytest.mark.parametrize("raw", ["a 1¼ inch tube", "a 1/4 inch tube", "the ¼-inch tube", "x¼y"])
def test_a_real_quarter_or_one_slash_four_is_unchanged(raw):
    assert make_page(1, raw).text == normalise(raw)


def test_lowercase_c_glyph_codes_keep_their_rules():
    assert make_page(1, "a 5 mol/c01 solution").text == "a 5 mol solution"
    assert make_page(1, "values /c98/c101/c108/c111/c119 the limit").text == "values below the limit"


def test_an_altered_number_still_fails_on_the_mapped_reading():
    page = "the isotherm parameters were N 5165 g/l; K 50.0321 l/g for the first"
    assert not _passes("N_A=166 g/l; K_A=0.0321 l/g", page)
    qs = score_quote("N_A=166 g/l; K_A=0.0321 l/g", "PDF p. 1", _pdf(page), threshold=THRESHOLD)
    assert qs.numbers_ok is False


def test_the_symbol_reading_can_be_left_out():
    page = "the isotherm parameters were N 5165 g/l; K 50.0321 l/g for the first"
    qs = score_quote("N_A=165 g/l; K_A=0.0321 l/g", "PDF p. 1", _pdf(page), symbols=False)
    assert not qs.symbols and not qs.numbers_ok


def test_old_symbol_reading_maps_each_symbol():
    assert old_symbol_reading("a=b+c±d≤e~f∼g≈h Δx") == "a5b1c6d#e|f|g|h Dx"
    assert old_symbol_reading("x − 3 and 10-5 and ion-exchange") == "x 2 3 and 1025 and ion-exchange"
    assert old_symbol_reading("p1 = 32.3 mol m⁻³") == "p1 5 32.3 mol m23"


def test_old_symbol_reading_is_none_without_symbols():
    assert old_symbol_reading("ion-exchange capacity of 41.5 mg/mL") is None

