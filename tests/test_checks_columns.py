"""The column-order reading of two-column pages, and the quote scored on both readings."""

import dataclasses

import pytest

from zotwise.checks.attachments import first_pages_text
from zotwise.checks.columns import Fragment, column_text
from zotwise.checks.match import number_set, quote_score, title_score
from zotwise.checks.pages import PdfText, normalise, read_text
from zotwise.checks.quotes import AS_WRITTEN, COLUMNS, score_quote

from checks_fakes import text_pdf, two_column_pdf

LEFT = ["Ion exchange resins were first made", "in the nineteen thirties from phenol", "and formaldehyde by Adams and Holmes,",
        "who saw the exchange of calcium ions", "on crushed phonograph records."]
RIGHT = ["The suppressed conductivity detector", "removed the eluent background and so", "made ion chromatography practical,",
         "though the peak efficiency was only", "a few hundred plates per column."]
QUOTE = ("in the nineteen thirties from phenol and formaldehyde by Adams and Holmes, who saw the exchange of "
         "calcium ions")
WIDTH = 612.0


def _frag(x: float, y: float, text: str, end: float = 0.0) -> Fragment:
    # About 5 pt a character at 10 pt, near Helvetica's average.
    return Fragment(x, y, end or x + 5 * len(text), 10.0, text)


def _interleaved(title: str = "") -> list:
    out = [_frag(60, 760, title, end=560)] if title else []
    for i, (a, b) in enumerate(zip(LEFT, RIGHT)):
        out += [_frag(50, 720 - 12 * i, a, end=290), _frag(320, 720 - 12 * i, b, end=560)]
    return out


def test_hand_built_columns_read_left_then_right():
    text = column_text(_interleaved(), WIDTH)
    assert text is not None
    assert text.split("\n") == LEFT + RIGHT


def test_a_single_column_page_has_no_column_reading():
    frags = [_frag(50, 720 - 12 * i, line, end=560) for i, line in enumerate(LEFT + RIGHT)]
    assert column_text(frags, WIDTH) is None
    pdf = read_text(text_pdf([" ".join(LEFT) + "\n" + " ".join(RIGHT)]))
    assert pdf.pages[0].columns is None


def test_a_full_width_title_comes_first():
    text = column_text(_interleaved("Ion exchange from Moses to modern times"), WIDTH)
    assert text is not None
    assert text.split("\n") == ["Ion exchange from Moses to modern times"] + LEFT + RIGHT


def test_too_much_full_width_text_is_not_two_columns():
    frags = _interleaved() + [_frag(50, 500 - 12 * i, "a wide table row " * 3, end=560) for i in range(4)]
    assert column_text(frags, WIDTH) is None


def test_a_title_drawn_word_by_word_is_one_spanning_run():
    # Each word its own fragment, a word space apart: merged into one run across the middle, so it spans.
    words = "Ion exchange from Moses to modern times".split()
    frags, x = [], 200.0
    for w in words:
        frags.append(Fragment(x, 760, x + 5 * len(w), 10.0, w + " "))
        x += 5 * len(w) + 3
    assert frags[0].x < WIDTH / 2 < frags[-1].x
    text = column_text(_interleaved() + frags, WIDTH)
    assert text is not None
    assert text.split("\n")[0] == " ".join(words)


@pytest.mark.parametrize("tj_gap", [False, True])
def test_an_interleaved_quote_passes_on_the_column_reading(tj_gap):
    pdf = read_text(two_column_pdf(LEFT, RIGHT, tj_gap=tj_gap))
    page = pdf.pages[0]
    assert page.columns == normalise("\n".join(LEFT + RIGHT))
    assert quote_score(QUOTE, page.text).score < 80
    assert quote_score(QUOTE, page.columns).score >= 95
    qs = score_quote(QUOTE, "PDF p. 1", pdf)
    assert qs.score is not None and qs.score >= 95 and qs.reading == COLUMNS and qs.numbers_ok


def test_without_the_column_reading_the_quote_scores_as_written():
    pdf = read_text(two_column_pdf(LEFT, RIGHT))
    qs = score_quote(QUOTE, "PDF p. 1", pdf, columns=False)
    assert qs.reading == AS_WRITTEN and qs.score is not None and qs.score < 80


def test_a_quote_read_as_written_keeps_that_reading():
    pdf = read_text(two_column_pdf(LEFT, RIGHT))
    qs = score_quote("The suppressed conductivity detector", "PDF p. 1", pdf)
    assert qs.score == 100 and qs.reading == AS_WRITTEN


def test_the_title_check_keeps_the_as_written_text():
    title = "Ion exchange from Moses to modern times"
    pdf = read_text(two_column_pdf(LEFT, RIGHT, title=title))
    assert pdf.pages[0].columns is not None
    flat = PdfText(pdf.sha256_read, [dataclasses.replace(p, columns=None) for p in pdf.pages])
    assert first_pages_text(pdf) == first_pages_text(flat) == pdf.pages[0].text
    assert title_score(title, first_pages_text(pdf)) == title_score(title, first_pages_text(flat))


def test_numbers_of_both_readings_are_offered():
    pdf = read_text(two_column_pdf(["the yield was 41.", "5 percent overall"], ["column two text here", "more"]))
    # As written, `41.` and `5` are on different lines with the other column between; the column reading joins
    # them over the line break as `41. 5`, which the joined number reading takes as 41.5.
    assert "41.5" not in number_set(pdf.all_text)
    assert "41.5" in pdf.all_numbers
