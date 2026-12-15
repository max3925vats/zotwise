"""The caption rule that picks a mixed input's pages: a label, then a figure number or a valid roman numeral, never
an ordinary word made of the numeral letters."""

from zotwise.ingest.page_choice import has_caption


def test_words_of_numeral_letters_are_not_figure_numbers() -> None:
    for line in ("Table mix of buffers", "Figure did not change", "Scheme mild conditions", "Table civil data",
                 "Figureiv is here", "Table vvvv"):
        assert not has_caption(line), line


def test_numbers_and_roman_numerals_still_count() -> None:
    for line in ("Table IV Parameters", "TABLE xii", "Figure 3: curves", "Fig. 3. Breakthrough", "Fig.3 curves",
                 "Table ix.", "Scheme 1 The route", "Figure 12", "Table XXXIX", "Figure 2a Isotherms"):
        assert has_caption(line), line


def test_a_text_layer_that_drops_the_space_before_a_digit_still_counts() -> None:
    # pypdf often joins the label and its number; a roman numeral still needs the space ("Figureiv" stays out).
    for line in ("Table1 Parameters", "Figure2 Isotherms", "Scheme3", "Fig4 curves"):
        assert has_caption(line), line
