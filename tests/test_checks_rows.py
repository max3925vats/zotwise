"""Row checks: quote, number, parameter, attachment and duplicate checks, and checks.sqlite."""

import sqlite3

from zotwise.checks import store
from zotwise.checks.duplicates import duplicates
from zotwise.checks.pages import read_text
from zotwise.checks.quotes import FOUND, NO_PAGE, NOT_FOUND, NOT_VERIFIABLE, NUMBER_MISMATCH, PAGE_OUT_OF_RANGE, \
    QuoteScore, cited_pages, quote_outcome, score_quote
from zotwise.checks.rows import PARAMETERS, RESULTS, Thresholds, check_paper, check_result_row

from checks_fakes import text_pdf

T = Thresholds(quote=85.0, title=80.0, min_chars=20, max_bad_share=0.3, suspect_rows=2, suspect_share=0.33)
PAGE_5 = ("Results\nThe dynamic binding capacity of resin A was 41.5 mg/mL at a residence\n"
          "time of 4 min, higher than resin B.")
TABLE_6 = "Table 1. Isotherm parameters\nResin A  qmax 120.3  Kd 0.85\nResin B  qmax 98.7  Kd 1.20"
PDF = read_text(text_pdf(["Title page of the paper\nAuthors and affiliations here", "Intro text " * 5,
                          "Methods text " * 5, "More methods " * 5, PAGE_5, TABLE_6, ""]))


def test_pdf_page_citations_are_parsed_from_real_locations():
    real = "p. 59; PDF p. 6; 4.2. Determination of SMA parameters ...; Table 1"
    assert cited_pages(real) == [6]
    assert cited_pages("Section 3, PDF pp. 4-6; PDF p. 9") == [4, 5, 6, 9]
    assert cited_pages("PDF pp. 7–8") == [7, 8]
    assert cited_pages("p. 4573; Figure 2") == []


def test_a_quote_on_its_page_is_found():
    row = {"evidence_quote": "binding capacity of resin A was 41.5 mg/mL at a residence time of 4 min",
           "evidence_location": "Results, PDF p. 5"}
    outcome, score, pages = check_result_row(row, PDF, T)
    assert outcome == FOUND and score == 100.0 and pages == "4,5,6"


def test_a_quote_on_a_neighbouring_page_is_found():
    row = {"evidence_quote": "binding capacity of resin A was 41.5 mg/mL", "evidence_location": "PDF p. 4"}
    assert check_result_row(row, PDF, T)[0] == FOUND


def test_a_changed_number_at_a_high_word_score_is_a_number_mismatch():
    row = {"evidence_quote": "binding capacity of resin A was 45.1 mg/mL at a residence time of 4 min",
           "evidence_location": "PDF p. 5"}
    outcome, score, _ = check_result_row(row, PDF, T)
    assert outcome == NUMBER_MISMATCH and score >= 90


def test_a_moved_decimal_point_is_a_number_mismatch():
    row = {"evidence_quote": "binding capacity of resin A was 4.15 mg/mL at a residence time of 4 min",
           "evidence_location": "PDF p. 5"}
    assert check_result_row(row, PDF, T)[0] == NUMBER_MISMATCH


def test_a_quote_not_on_its_pages_is_not_found():
    row = {"evidence_quote": "ultrafiltration flux declined sharply after three diafiltration volumes",
           "evidence_location": "PDF p. 2"}
    outcome, score, _ = check_result_row(row, PDF, T)
    assert outcome == NOT_FOUND and score < 85


def test_a_quote_with_no_pdf_page_is_no_page_and_one_beyond_the_pdf_is_page_out_of_range():
    assert check_result_row({"evidence_quote": "x was 1", "evidence_location": "p. 59"}, PDF, T)[0] == NO_PAGE
    # A page was cited, so "no page" would mislead: the PDF has no such page.
    out = check_result_row({"evidence_quote": "x was 1", "evidence_location": "PDF p. 40"}, PDF, T)
    assert out[0] == PAGE_OUT_OF_RANGE and out[2] == ""
    # One cited page inside the PDF is enough to search: page 5 is in, page 40 is past the end, and both are cited.
    assert cited_pages("PDF p. 5; PDF p. 40") == [5, 40]
    assert check_result_row({"evidence_quote": "x was 1", "evidence_location": "PDF p. 5; PDF p. 40"}, PDF, T)[0] \
        not in (NO_PAGE, PAGE_OUT_OF_RANGE)


def test_a_quote_on_an_unreadable_page_is_not_verifiable():
    row = {"evidence_quote": "anything at all", "evidence_location": "PDF p. 7"}
    assert check_result_row(row, PDF, T)[0] == NOT_VERIFIABLE


def test_the_outcome_needs_no_threshold_to_score():
    qs = score_quote("binding capacity of resin A was 41.5 mg/mL", "PDF p. 5", PDF)
    assert qs.status == "scored" and qs.numbers_ok and quote_outcome(qs, 99.0) == FOUND


def test_the_quote_threshold_boundary():
    # A score equal to the threshold passes, so a quote right at the bar is not lost; just below it is not_found
    # whether or not the numbers are there, and number_mismatch needs the score at or above it.
    at = lambda score, numbers: quote_outcome(QuoteScore("scored", score, numbers, (5,)), 85.0)  # noqa: E731
    assert at(85.0, True) == FOUND and at(85.0, False) == NUMBER_MISMATCH
    assert at(84.99, True) == NOT_FOUND and at(84.99, False) == NOT_FOUND


def test_a_table_value_without_a_quote_is_checked_on_its_page():
    found = {"value": "qmax = 120.3 mg/mL", "evidence_location": "PDF p. 6; Table 1"}
    missing = {"value": "qmax = 210.3 mg/mL", "evidence_location": "PDF p. 6; Table 1"}
    assert check_result_row(found, PDF, T)[0] == FOUND
    assert check_result_row(missing, PDF, T)[0] == NOT_FOUND
    assert check_result_row({"value": "3", "evidence_location": "Table 2"}, PDF, T)[0] == NO_PAGE
    assert check_result_row({"value": "3", "evidence_location": "PDF p. 40; Table 2"}, PDF, T)[0] \
        == PAGE_OUT_OF_RANGE


def test_a_figure_value_or_one_on_an_unreadable_page_is_not_verifiable():
    assert check_result_row({"value": "42", "evidence_location": "PDF p. 5; Figure 3"}, PDF, T)[0] == NOT_VERIFIABLE
    assert check_result_row({"value": "42", "evidence_location": "PDF p. 5; Scheme 1"}, PDF, T)[0] == NOT_VERIFIABLE
    assert check_result_row({"value": "42", "evidence_location": "PDF p. 7; Table 3"}, PDF, T)[0] == NOT_VERIFIABLE
    # Neither a quote, a table nor a figure: no check applies.
    assert check_result_row({"value": "42", "evidence_location": "PDF p. 5"}, PDF, T) is None


def test_parameters_are_checked_anywhere_in_the_pdf():
    record = {"quantitative_results": [], "key_parameters": [
        {"name": "Kd", "value": "0.85"}, {"name": "k", "value": "7.77"}, {"name": "mode", "value": "linear"}]}
    result = check_paper({"title": "Title page of the paper"}, record, PDF, T)
    assert [(r.field, r.position, r.outcome) for r in result.rows] == [
        (PARAMETERS, 1, FOUND), (PARAMETERS, 2, NOT_FOUND), (PARAMETERS, 3, NOT_VERIFIABLE)]


def test_check_paper_numbers_rows_as_the_corpus_does_and_runs_the_attachment_check():
    record = {"quantitative_results": ["not an object", {"value": "1"},
                                       {"evidence_quote": "resin A was 41.5 mg/mL", "evidence_location": "PDF p. 5"}],
              "key_parameters": []}
    result = check_paper({"title": "Title page of the paper"}, record, PDF, T)
    assert [(r.field, r.position, r.outcome) for r in result.rows] == [(RESULTS, 2, FOUND)]
    assert result.attachment.outcome == "title_found"


def test_duplicates_share_a_doi_or_a_pdf_hash_and_only_items_in_zotero_count():
    records = {"A": {"bib": {"doi": "10.1/X"}, "source": {"pdf_sha256": "s1"}},
               "B": {"bib": {"doi": "https://doi.org/10.1/x"}, "source": {"pdf_sha256": "s2"}},
               "C": {"bib": {}, "source": {"pdf_sha256": "s2"}},
               "D": {"bib": {"doi": "10.1/x"}, "source": {}}}
    assert duplicates(records, {"A", "B", "C"}) == {"A": ["B"], "B": ["A", "C"], "C": ["B"]}


def test_the_store_replaces_a_paper_and_rechecks_only_on_change(tmp_path):
    path = tmp_path / "checks.sqlite"
    conn = store.connect(path)
    store.write_paper(conn, "K1", [(RESULTS, 1, NOT_FOUND, 50.0, "4,5,6")], "title_found", 99.0, "t1", "sha", "x1")
    store.write_paper(conn, "K1", [(RESULTS, 2, FOUND, 100.0, "5")], "title_found", 99.0, "t2", "sha", "x1")
    store.write_duplicates(conn, {"K1": ["K2"]})
    conn.commit()
    done = store.checked(conn)
    assert not store.is_due(done, "K1", "sha", "x1")
    assert store.is_due(done, "K1", "sha2", "x1") and store.is_due(done, "K1", "sha", "x2")
    assert store.is_due(done, "K9", "sha", "x1")
    conn.close()
    assert store.read_outcomes(path) == {("K1", RESULTS, 2): (FOUND, 100.0, "5")}
    assert store.paper_rows(store.open_readonly(path))["K1"]["duplicate_of"] == "K2"
    assert store.read_outcomes(tmp_path / "none.sqlite") == {}


def test_a_store_at_another_version_reads_as_nothing_checked_and_is_rebuilt(tmp_path):
    path = tmp_path / "checks.sqlite"
    conn = store.connect(path)
    store.write_paper(conn, "K1", [(RESULTS, 1, FOUND, 100.0, "5")], None, None, "t", "s", "x")
    conn.execute("UPDATE meta SET value = '0' WHERE key = 'version'")
    conn.commit()
    conn.close()
    assert store.read_outcomes(path) == {}
    conn = store.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM row_checks").fetchone()[0] == 0
    assert isinstance(conn, sqlite3.Connection)
