"""The alert title rule's fragment and notice checks. Synthetic titles only."""

from zotwise.discovery.alerts.match import (COVERAGE, FRAGMENT, NOTICE, PEER_REVIEW, SHORT_TITLE, TitleRule,
                                             crossref_accepts, decision, is_fragment, is_notice, reject_reason)
from zotwise.discovery.store import Candidate

RULE3 = TitleRule()
CHAPTER = "Unravelling the nature of adsorption across charged ligand surfaces in mixed mode exchange media"
PIECE = "Unravelling the nature of adsorption across charged ligand"
PAPER = "Mass transfer in multimodal resins under overloaded conditions"


def _cand(title, family="Holloway", year=2021, doi="10.1/x", work_type="book-chapter"):
    return Candidate(title=title, doi=doi, year=year, authors=({"family": family, "given": "B"},),
                     work_type=work_type)


def test_the_defaults():
    assert (RULE3.min_ratio, RULE3.min_coverage) == (0.92, 0.75)


def test_a_chapter_fragment_is_accepted_by_the_fragment_check():
    # Coverage alone rejects it; with the year off as well, the fragment check does not save it.
    assert decision(PIECE, "Holloway", 2016, _cand(CHAPTER), RULE3)[:2] == (COVERAGE, False)
    assert decision(PIECE, "Holloway", 2021, _cand(CHAPTER), RULE3)[:2] == (FRAGMENT, True)
    assert crossref_accepts(PIECE, "Holloway", 2021, _cand(CHAPTER), RULE3)[0]


def test_a_fragment_with_another_year_is_rejected():
    assert not crossref_accepts(PIECE, "Holloway", 2016, _cand(CHAPTER), RULE3)[0]


def test_a_fragment_with_no_alert_year_is_accepted():
    assert crossref_accepts(PIECE, "Holloway", None, _cand(CHAPTER), RULE3)[0]


def test_a_fragment_needs_the_surname():
    assert not crossref_accepts(PIECE, "Okafor", 2021, _cand(CHAPTER), RULE3)[0]


def test_a_two_word_fragment_is_rejected():
    assert not is_fragment("Untangling complexity", "Untangling complexity in resins")
    reason, accepted, _ = decision("Untangling complexity", "Holloway", 2021,
                                   _cand("Untangling complexity in resins and membranes"), RULE3)
    assert not accepted and reason in (COVERAGE, SHORT_TITLE)


def test_words_out_of_order_or_with_a_gap_are_no_fragment():
    assert is_fragment("adsorption across charged ligand surfaces", CHAPTER)
    assert not is_fragment("adsorption across ligand surfaces charged", CHAPTER)
    assert not is_fragment("nature of adsorption charged ligand", CHAPTER)


def test_a_fragment_with_an_ellipsis_is_still_a_fragment():
    assert is_fragment(PIECE + " …", CHAPTER)


def test_a_fragment_never_undoes_a_peer_review_rejection():
    review = _cand("Review for " + CHAPTER, work_type="peer-review", doi="10.1/x/review1")
    reason, accepted, _ = decision("Review for " + PIECE, "Holloway", 2021, review, RULE3)
    assert (reason, accepted) == (PEER_REVIEW, False)


def test_notices():
    assert is_notice("Correction to: " + PAPER)
    assert is_notice("Editorial Note: " + PAPER)
    assert is_notice("CORRIGENDUM to " + PAPER)
    assert is_notice("Expression of concern: " + PAPER)
    assert is_notice("Notice of Retraction " + PAPER)
    assert is_notice("<i>Erratum</i>: " + PAPER)               # after the plain-text step
    assert not is_notice("Correctional facility outbreaks and vaccine uptake")
    assert not is_notice("Retractable column hardware for pilot plants")
    assert not is_notice(PAPER)


def test_a_correction_against_the_paper_is_rejected_either_way_round():
    assert reject_reason(PAPER, "Holloway", 2021, _cand("Correction to: " + PAPER), RULE3)[0] == NOTICE
    assert reject_reason("Corrigendum to " + PAPER, "Holloway", 2021, _cand(PAPER), RULE3)[0] == NOTICE
    assert reject_reason(PAPER, "Holloway", 2021, _cand("Editorial Note: " + PAPER), RULE3)[0] == NOTICE


def test_a_plain_match_is_accepted():
    assert decision(PAPER, "Holloway", 2021, _cand(PAPER), RULE3)[:2] == (None, True)


def test_a_correction_matched_to_a_correction_stays_accepted():
    assert decision("Correction to " + PAPER, "Holloway", 2021, _cand("Correction to " + PAPER), RULE3)[1]
    assert crossref_accepts("Correction to " + PAPER, "Holloway", 2021, _cand("Correction to " + PAPER), RULE3)[0]
