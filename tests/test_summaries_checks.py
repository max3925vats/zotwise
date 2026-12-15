"""Every check on summaries.yaml, part by part."""

import pytest

from zotwise.summaries.checks import (OutputUnreadable, check, check_explainer, check_summary, cited_keys,
                                       length_warning, parse_output, sentences)
from zotwise.summaries.due import NEW, Due
from zotwise.summaries.library import Concept
from zotwise.summaries.store import EXPLAINER, SUMMARY

from zotwise.summaries.checks import LONG_HEADINGS
from summaries_fakes import good_explainer, good_summary

PAPERS = {"A1", "B2", "C3"}
CORPUS = PAPERS | {"Z9"}


def _summary(**changes):
    return {**good_summary(["A1", "B2", "C3"]), **changes}


def _why(values_why):
    values, why = values_why
    assert values is None, "expected a failure"
    return why


def test_a_good_summary_passes_and_cited_is_what_the_text_cites():
    values, why = check_summary(_summary(cited=["A1"]), PAPERS)
    assert why is None and values["cited"] == ["A1", "C3"]


def test_line_breaks_in_a_part_are_collapsed_before_storing():
    values, why = check_summary(_summary(development="Early work [@A1].\n## Later\n- 2015: tested [@C3].",
                                         roles=["Model system\n  in theory [@A1]", "Reference [@C3]"]), PAPERS)
    assert why is None and "\n" not in values["development"] and values["roles"][0] == "Model system in theory [@A1]"


def test_citation_and_sentence_parsing():
    assert cited_keys("One [@A1]. Two [@B2; @C3] and [@ A1 ].") == ["A1", "B2", "C3", "A1"]
    assert sentences("First [@A1]. Second? Third! 3.5 stays [@A1]") == ["First [@A1].", "Second?", "Third!",
                                                                         "3.5 stays [@A1]"]


def test_a_period_after_an_abbreviation_or_an_initial_does_not_end_a_sentence():
    for abbr in ("e.g.", "i.e.", "et al.", "vs.", "cf.", "approx.", "ca.", "Fig.", "Figs.", "Eq.", "Eqs.", "Ref.",
                 "Refs.", "No.", "J."):
        assert sentences(f"Before {abbr} after [@A1]. Next [@B2].") == [f"Before {abbr} after [@A1].", "Next [@B2]."]
    assert sentences("(e.g. salt) shifts it [@A1].") == ["(e.g. salt) shifts it [@A1]."]
    # Not an abbreviation: a word ending in one, or a lower-case letter.
    assert sentences("It fell to ca. 3 in the area. Next.") == ["It fell to ca. 3 in the area.", "Next."]
    assert sentences("Seen in vitro. Next.") == ["Seen in vitro.", "Next."]



def test_a_name_ending_in_one_capital_letter_reads_as_an_initial():
    # The rule as decided: any single capital letter before a period is an initial, so "Protein A." does not end
    # a sentence and the one after it joins it. An uncited sentence after it therefore passes as cited; the rule
    # keeps "J. Smith" whole, and the trade was taken knowingly.
    assert sentences("Bound to Protein A. Elution follows [@A1].") == ["Bound to Protein A. Elution follows [@A1]."]
    assert sentences("Bound to Protein A [@A1]. Elution follows.") == ["Bound to Protein A [@A1].", "Elution follows."]


def test_the_real_sum1_abbreviation_failure_passes():
    # Experiment sum1, steric mass action model, repeat 1: "ca." split one cited sentence and failed the part.
    development = ("The 2015 paper finds that an extended Langmuir isotherm with salt as modulator fits as well as "
                   "SMA with one parameter fewer [@TEST0010]. In 2020 two simulation papers derive SMA parameters "
                   "from molecular dynamics: coarse-grained umbrella sampling with Henry constants gave a human serum "
                   "albumin saturation capacity of 0.83 mmol/L against ca. 0.9 mmol/L measured for bovine serum "
                   "albumin [@TEST0030], and all-atom simulations of \u03b1-chymotrypsin on SP Sepharose FF matched "
                   "the characteristic charge (5.1 versus 4.7) but not the steric factor (about 49 versus 28.3) "
                   "[@TEST0046].\n")
    papers = {"TEST0010", "TEST0030", "TEST0046"}
    entry = {**good_summary(["TEST0010", "TEST0046"]), "development": development}
    values, why = check_summary(entry, papers)
    assert why is None and values["development"] == " ".join(development.split())


def test_summary_cites_a_key_outside_the_concept():
    assert "Z9" in _why(check_summary(_summary(development="Early [@Z9]. Later [@A1]."), PAPERS))
    assert "Z9" in _why(check_summary(_summary(cited=["Z9"]), PAPERS))


@pytest.mark.parametrize("field", ["in_library", "development"])
def test_every_sentence_needs_a_citation(field):
    text = _summary()[field] + " An uncited claim follows here."
    assert f"{field} has a sentence without a citation" in _why(check_summary(_summary(**{field: text}), PAPERS))


def test_every_roles_bullet_needs_a_citation_and_at_most_five():
    assert "roles bullet has no citation" in _why(check_summary(_summary(roles=["Resin [@A1]", "Benchmark"]), PAPERS))
    assert "at most 5" in _why(check_summary(_summary(roles=[f"Use {i} [@A1]" for i in range(6)]), PAPERS))
    assert "non-empty list" in _why(check_summary(_summary(roles=[]), PAPERS))


def test_agreements_may_go_uncited_only_as_a_single_sentence_whatever_it_says():
    for ok in ("The papers do not disagree.", "They all agree.", "Two papers disagree on the cause [@A1; @B2].",
               "One reports ca. 0.9 and another no figure."):
        assert check_summary(_summary(agreements=ok), PAPERS)[1] is None
    assert "more than one sentence" in _why(check_summary(
        _summary(agreements="The papers do not disagree. They agree on the mechanism."), PAPERS))


@pytest.mark.parametrize("agreements", [
    # Experiment sum1, stoichiometric displacement model, repeats 1 and 2: dropped by the old no-conflict pattern.
    "The papers take the model as an established tool and do not test it against each other or against "
    "alternative isotherms.\n",
    "The papers take the model as given and do not test it against alternative isotherms or against each other.\n"])
def test_the_real_sum1_agreements_failures_pass(agreements):
    papers = {"TEST0011", "TEST0057", "TEST0005", "TEST0037"}
    values, why = check_summary({**good_summary(["TEST0011", "TEST0037"]), "agreements": agreements}, papers)
    assert why is None and values["agreements"] == agreements.strip()


def test_summary_length_is_a_warning_not_a_failure():
    short = _summary(in_library="Used [@A1].", roles=["Resin [@A1]"], development="Early [@A1].",
                     agreements="The papers do not disagree.")
    long_text = " ".join(["A long cited sentence about the concept in these papers [@A1]."] * 50)
    for entry in (short, _summary(development=long_text)):
        values, why = check_summary(entry, PAPERS)
        assert why is None
        assert "outside 40 to 450" in length_warning(SUMMARY, values)
    assert length_warning(SUMMARY, check_summary(_summary(), PAPERS)[0]) is None
    assert "em dash" in _why(check_summary(_summary(in_library="Used \u2014 mostly [@A1]. Also [@B2]."), PAPERS))


def test_good_explainers_pass():
    assert check_explainer(good_explainer("long"), "long", CORPUS)[1] is None
    assert check_explainer(good_explainer("short"), "short", CORPUS)[1] is None
    lab = {"explainer": "A name these papers give to one of their prototype resins; it has no general meaning.",
           "explainer_kind": "not_general"}
    assert check_explainer(lab, "long", CORPUS)[1] is None and check_explainer(lab, "short", CORPUS)[1] is None


def test_long_explainer_needs_its_headings():
    text = good_explainer("long")["explainer"].replace("## Pitfalls and practical notes", "## Practical notes")
    assert "Pitfalls and practical notes" in _why(check_explainer({"explainer": text, "explainer_kind": "long"},
                                                                  "long", CORPUS))


@pytest.mark.parametrize("entry,tier,warning", [
    ({"explainer": "\n".join(f"## {h}\nShort." for h in LONG_HEADINGS), "explainer_kind": "long"}, "long",
     "long explainer of 22 words, outside 800 to 1400"),
    ({"explainer": "## What it is\n" + "word " * 1500 + "\n## How it works\n## Variants and related ideas\n"
                   "## Pitfalls and practical notes", "explainer_kind": "long"}, "long", "outside 800 to 1400"),
    ({"explainer": "Too short.", "explainer_kind": "short"}, "short", "short explainer of 2 words, outside 60 to 220"),
    ({"explainer": "word " * 230, "explainer_kind": "short"}, "short", "short explainer of 230 words"),
    ({"explainer": "word " * 61, "explainer_kind": "not_general"}, "short", "not_general explainer of 61 words, over 60"),
])
def test_explainer_length_is_a_warning_not_a_failure(entry, tier, warning):
    values, why = check_explainer(entry, tier, CORPUS)
    assert why is None and warning in length_warning(EXPLAINER, values)
    for kind in ("long", "short"):
        assert length_warning(EXPLAINER, check_explainer(good_explainer(kind), kind, CORPUS)[0]) is None


def test_explainer_kind_must_match_the_tier():
    assert "a long explainer was due, got short" in _why(check_explainer(good_explainer("short"), "long", CORPUS))
    assert "not one of" in _why(check_explainer({"explainer": "x", "explainer_kind": "medium"}, "short", CORPUS))


def test_explainer_carries_no_citation_no_item_key_no_em_dash():
    base = good_explainer("short")["explainer"]
    assert "citation marker" in _why(check_explainer({"explainer": base + " [@A1]", "explainer_kind": "short"},
                                                     "short", CORPUS))
    assert "Z9" in _why(check_explainer({"explainer": base + " As in Z9.", "explainer_kind": "short"}, "short", CORPUS))
    assert "em dash" in _why(check_explainer({"explainer": base + " \u2014 end", "explainer_kind": "short"},
                                             "short", CORPUS))


def _due(key: str, summary=NEW, explainer=NEW, tier="short") -> Due:
    return Due(Concept(key, key, key, (), (), (), (), (), tuple(sorted(PAPERS))), summary, explainer, tier)


def test_entries_checked_part_by_part_against_what_was_due():
    entries = [
        {"concept_key": "both ok", **good_summary(["A1", "C3"]), **good_explainer("short")},
        {"concept_key": "summary bad", **_summary(roles=["no citation"]), **good_explainer("short")},
        {"concept_key": "summary only due", **good_summary(["A1"]), **good_explainer("short")},
        {"concept_key": "missing explainer", **good_summary(["A1"])},
        {"concept_key": "skipper", "skipped": "packet unreadable"},
        {"concept_key": "both ok", **good_summary(["A1"])},
        {"concept_key": "never due", **good_summary(["A1"])},
        "not a mapping",
    ]
    due = [_due("both ok"), _due("summary bad"), _due("summary only due", explainer=None),
           _due("missing explainer"), _due("skipper"), _due("no answer")]
    out = check(entries, due, CORPUS)
    assert set(out.kept) == {"both ok", "summary bad", "summary only due", "missing explainer"}
    assert set(out.kept["both ok"]) == {SUMMARY, EXPLAINER}
    assert set(out.kept["summary bad"]) == {EXPLAINER}
    assert set(out.kept["summary only due"]) == {SUMMARY}
    assert set(out.kept["missing explainer"]) == {SUMMARY}
    dropped = {(k, part): why for k, part, why in out.dropped}
    assert dropped[("summary bad", SUMMARY)].startswith("a roles bullet has no citation")
    assert dropped[("summary only due", EXPLAINER)] == "not due in this batch"
    assert dropped[("missing explainer", EXPLAINER)] == "due but missing"
    assert dropped[("both ok", "entry")] == "a second entry for the same concept"
    assert dropped[("never due", "entry")] == "concept not due in this batch"
    assert dropped[("no answer", "entry")] == "no entry in summaries.yaml"
    assert dropped[("not a mapping", "entry")] == "not a mapping with a concept_key"
    assert out.skipped == [("skipper", "packet unreadable")]
    assert out.off_length == []


def test_a_part_off_its_length_target_is_kept_and_listed():
    entries = [{"concept_key": "k", **good_summary(["A1"]), "explainer": "Too short.", "explainer_kind": "short"}]
    out = check(entries, [_due("k")], CORPUS)
    assert set(out.kept["k"]) == {SUMMARY, EXPLAINER} and out.dropped == []
    assert out.off_length == [("k", EXPLAINER, "short explainer of 2 words, outside 60 to 220")]


def test_a_file_that_does_not_parse_or_is_not_a_list():
    with pytest.raises(OutputUnreadable):
        parse_output("{not: yaml: [")
    with pytest.raises(OutputUnreadable):
        parse_output("concept_key: x\n")
    assert parse_output("") == []
