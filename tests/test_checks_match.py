"""Check matching: normalisation, page text with pypdf, quote and title scores, numbers."""

import hashlib

import pytest

from zotwise.checks.match import align, numbers, numbers_in, quote_score, title_score
from zotwise.checks.pages import PdfUnavailable, item_text, make_page, normalise, read_text

from checks_fakes import mime_wrap, text_pdf


def test_ligatures_become_letters():
    assert normalise("eﬃcient ﬁltration ﬂow") == "efficient filtration flow"


def test_soft_hyphens_are_removed():
    assert normalise("chromato­graphy") == "chromatography"


def test_a_line_end_hyphen_joins_the_next_word():
    assert normalise("ion-exchange chromato-\ngraphy resin") == "ion-exchange chromatography resin"
    assert normalise("chromato‐\n  graphy") == "chromatography"


def test_nfkc_digits_superscripts_and_case():
    assert normalise("Ｋd = 10² M⁻¹") == "kd = 102 m\u22121"
    assert numbers("x² and ４０ mg") == ["2", "40"]


def test_whitespace_to_one_space_and_idempotent():
    text = "  Binding   capacity\n\twas  HIGH "
    assert normalise(text) == "binding capacity was high"
    assert normalise(normalise(text)) == normalise(text)


def test_numbers_keep_decimal_points():
    assert numbers("DBC of 41.5 mg/mL at 4 min, pH 7.0.") == ["41.5", "4", "7.0"]


def test_a_quote_broken_over_a_line_is_found_on_its_page():
    pdf = read_text(text_pdf([["The dynamic binding capacity was 41.5 mg/mL at a resi-",
                               "dence time of 4 min on the new resin."]]))
    m = quote_score("dynamic binding capacity was 41.5 mg/mL at a residence time of 4 min", pdf.pages[0].text)
    assert m.score == 100.0
    assert numbers_in("41.5 mg/mL at a residence time of 4 min", m.span)


def test_one_word_changed_scores_high_but_below_100():
    page = make_page(1, "The dynamic binding capacity was 41.5 mg/mL at a residence time of 4 min.")
    m = quote_score("The static binding capacity was 41.5 mg/mL at a residence time of 4 min", page.text)
    assert 85 < m.score < 100


def test_a_changed_number_fails_the_numbers_even_at_a_high_score():
    page = make_page(1, "The dynamic binding capacity was 41.5 mg/mL at a residence time of 4 min.")
    quote = "The dynamic binding capacity was 45.1 mg/mL at a residence time of 4 min"
    m = quote_score(quote, page.text)
    assert m.score > 90
    assert not numbers_in(quote, m.span)


def test_a_number_cut_at_the_span_edge_stays_whole():
    page = make_page(1, "values were 12.5 and 13.75 respectively")
    m = quote_score("values were 12.5 and 13.7", page.text)
    assert "13.75" in m.span and not numbers_in("13.7", m.span)


def test_title_score_on_the_first_pages():
    pdf = read_text(text_pdf(["Journal of Chromatography A\nModeling of protein\nadsorption in ion exchange",
                              "Abstract text"]))
    good = title_score("Modeling of Protein Adsorption in Ion Exchange", pdf.joined([1, 2]))
    bad = title_score("A survey of membrane fouling in ultrafiltration", pdf.joined([1, 2]))
    assert good.score == 100.0 and bad.score < 70


def test_page_stats_for_the_unreadable_rule():
    page = make_page(1, "��ab")
    assert page.length == 5 and page.bad_share == 0.6
    assert page.unreadable(3, 0.5) and not page.unreadable(3, 0.7) and page.unreadable(10, 0.7)
    # Not calibrated: nothing is called unreadable.
    assert not page.unreadable(None, None)


def test_an_empty_page_reads_as_empty():
    pdf = read_text(text_pdf(["Some text here", ""]))
    assert pdf.pages[1].text == "" and pdf.pages[1].length == 0


def test_a_mime_wrapped_file_is_read_repaired(tmp_path):
    raw = text_pdf(["Wrapped paper title"])
    path = tmp_path / "a.pdf"
    path.write_bytes(mime_wrap(raw))
    item = {"attachments": [{"is_pdf": True, "link_mode": "imported_file", "path": str(path), "exists": True}]}
    text = item_text(item)
    assert "wrapped paper title" in text.pages[0].text
    # The repair keeps the PDF up to its last %%EOF, as ingest does (the line end after it goes with the wrapper).
    assert text.sha256_read == hashlib.sha256(raw.rstrip()).hexdigest()


def test_no_single_pdf_is_unavailable(tmp_path):
    with pytest.raises(PdfUnavailable):
        item_text({"attachments": []})
    with pytest.raises(PdfUnavailable):
        item_text({"attachments": [{"is_pdf": True, "link_mode": "imported_file", "path": str(tmp_path / "x.pdf")}]})


def test_a_long_quote_on_a_short_page_scores_low():
    # partial_ratio would align the 20-character page inside the quote and score it 100.
    page = make_page(1, "binding capacity was")
    m = quote_score("The dynamic binding capacity was 41.5 mg/mL at a residence time of 4 min", page.text)
    assert m.score < 50 and m.span == page.text


def test_an_empty_page_still_scores_0():
    assert quote_score("The dynamic binding capacity was 41.5 mg/mL", make_page(1, "").text).score == 0.0
    assert align("", "some text").score == 0.0


def test_a_page_longer_than_the_quote_is_aligned_as_before():
    m = align("capacity was 41.5", "the dynamic binding capacity was 41.5 mg/ml at 4 min")
    assert m.score == 100.0 and m.span == "capacity was 41.5"


def test_printable_glyph_codes_are_decoded():
    page = make_page(1, "values /c98/c101/c108/c111/c119 the limit")
    assert page.text == "values below the limit"
    assert page.bad_share == 0.0


def test_other_glyph_names_raise_the_bad_share():
    clean = make_page(1, "binding capacity of the resin")
    page = make_page(1, "binding /h11005 capacity /c0 of the resin")
    assert page.text == clean.text
    assert page.bad_share > clean.bad_share
    assert page.bad_share == round(2 / len(page.text), 4)


def test_a_unit_after_a_letter_is_not_a_glyph_code():
    assert make_page(1, "acceleration 9.8 m/s2").text == "acceleration 9.8 m/s2"


@pytest.mark.parametrize("quote, page", [
    ("a ratio of 11 was seen", "a ratio of 1 1 was seen"),
    ("a ratio of 1 1 was seen", "a ratio of 11 was seen"),
    ("a pH of 7.7 was held", "a pH of 7 .7 was held"),
    ("about 10¹² copies", "about 10 12 copies"),
    ("a fraction of 0.225 bound", "a fraction of .225 bound"),
    ("a fraction of .225 bound", "a fraction of 0.225 bound"),
])
def test_text_layer_breaks_inside_numbers_still_match(quote, page):
    assert numbers_in(quote, normalise(page))


def test_a_changed_digit_still_fails_after_joining():
    assert not numbers_in("a pH of 7.8 was held", normalise("a pH of 7 .7 was held"))
    assert not numbers_in("a ratio of 12 was seen", normalise("a ratio of 1 1 was seen"))


def test_a_moved_decimal_point_still_fails():
    assert not numbers_in("a yield of 4.15 g", normalise("a yield of 41.5 g"))
    assert not numbers_in("a fraction of 2.25 bound", normalise("a fraction of .225 bound"))


def test_eq_5_is_not_read_as_a_decimal():
    assert numbers("as in Eq. 5 and eq.6") == ["5", "6"]
    assert not numbers_in("a value of 0.5", normalise("as in Eq. 5"))


def test_a_table_row_still_offers_each_number():
    assert numbers_in("12", normalise("10 12 14"))


def test_a_spaced_decimal_point_joins_on_both_sides():
    assert numbers_in("r = 0.14", normalise("we found r = 0 . 14 here"))
    assert numbers_in("r = 0 . 14", normalise("we found r = 0.14 here"))


def test_a_middle_dot_is_a_decimal_point():
    assert numbers("p < 0·01") == ["0.01"]
    assert numbers_in("p < 0.01", normalise("p < 0·01"))
    assert numbers_in("p < 0·01", normalise("p < 0.01"))
    assert numbers_in("p < 0\u22c501", normalise("p < 0.01"))


def test_a_caret_between_digits_is_dropped():
    assert numbers_in("10^18 molecules", normalise("1018 molecules"))
    assert numbers_in("10¹⁸ molecules", normalise("10^18 molecules"))


def test_a_c_glyph_code_after_a_letter_is_a_glyph():
    page = make_page(1, "a 5 mol/c01 solution")
    assert page.text == "a 5 mol solution"
    assert page.bad_share > 0


def test_a_unit_with_another_name_is_unchanged():
    assert make_page(1, "speed in m/s2 units").text == "speed in m/s2 units"


def _broken_xref(data: bytes) -> bytes:
    """The same PDF with its startxref pointer wrong: pypdf warns and reads it anyway."""
    head, _, tail = data.rpartition(b"startxref")
    number = tail.split()[0]
    return head + b"startxref" + tail.replace(number, str(int(number) + 7).encode(), 1)


def test_pypdf_warnings_go_to_the_run_log_not_the_terminal(tmp_path):
    import io
    import logging
    from zotwise.console import run_console
    out, err = io.StringIO(), io.StringIO()
    with run_console(tmp_path, "R1", out, err, verbose=True):
        pdf = read_text(_broken_xref(text_pdf(["Recovered page text"])))
        logging.getLogger("pypdf._reader").error("an error line from pypdf")
        logging.getLogger("fontTools.ttLib").warning("a font notice")
    assert "recovered page text" in pdf.pages[0].text
    log = (tmp_path / "logs" / "runs" / "R1.log").read_text()
    assert "startxref" in log and "an error line from pypdf" in log and "a font notice" in log
    assert "startxref" not in err.getvalue() + out.getvalue()
    assert "pypdf" not in err.getvalue() and "font notice" not in err.getvalue()
