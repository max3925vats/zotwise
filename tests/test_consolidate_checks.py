"""Every check on proposals.yaml, each dropping one entry with its reason."""

from pathlib import Path

import pytest

from zotwise.consolidate.checks import ProposalsUnreadable, check, parse_proposals

VOCAB = [
    {"canonical": "multimodal chromatography", "aliases": ["mixed-mode chromatography"]},
    {"canonical": "multimodal cation-exchange chromatography", "aliases": []},
    {"canonical": "cation-exchange chromatography", "aliases": [], "broader": ["chromatography"]},
    {"canonical": "chromatography", "aliases": [], "narrower": ["cation-exchange chromatography"]},
    {"canonical": "Fab fragment", "aliases": []},
    {"canonical": "Fc fragment", "aliases": []},
    {"canonical": "HIC", "aliases": []},
    {"canonical": "hydrophobic interaction chromatography", "aliases": []},
]
EV = {"evidence": ["Fennimore et al. 2015"], "confidence": "high"}


def absorb(target, *names, **kw):
    return {"absorb_into": target, "absorb": list(names), **EV, **kw}


def broader(high, *low, **kw):
    return {"broader": high, "narrower": list(low), **EV, **kw}


def relate(*names, **kw):
    return {"relate": list(names), **EV, **kw}


def _reasons(proposals, decisions=(), rejected=()):
    result = check(proposals, VOCAB, list(decisions), list(rejected))
    return result.kept, [why for _, why in result.dropped]


def test_a_clean_file_passes_whole():
    good = [absorb("hydrophobic interaction chromatography", "HIC"),
            broader("multimodal chromatography", "multimodal cation-exchange chromatography"),
            relate("Fab fragment", "Fc fragment")]
    kept, dropped = _reasons(good)
    assert kept == good and dropped == []


def test_unparseable_or_non_list_fails_the_run():
    with pytest.raises(ProposalsUnreadable):
        parse_proposals("- absorb_into: [unclosed\n")
    with pytest.raises(ProposalsUnreadable):
        parse_proposals("absorb_into: x\n")
    assert parse_proposals("# nothing decided\n") == []


@pytest.mark.parametrize("entry, why", [
    ("just a string", "not a mapping"),
    ({"absorb_into": "HIC", "absorb": ["Fab fragment"], "evidence": ["x"]}, "confidence"),
    ({**absorb("HIC", "Fab fragment"), "confidence": "certain"}, "confidence"),
    ({**absorb("HIC", "Fab fragment"), "evidence": []}, "evidence"),
    ({"absorb_into": "HIC", "absorb": ["Fab fragment"], "confidence": "high"}, "evidence"),
    ({**relate("Fab fragment", "Fc fragment"), "typo": 1}, "unknown key"),
    (relate("Fab fragment"), "at least two"),
    ({**broader("HIC", "Fab fragment"), "relate": ["a", "b"]}, "exactly one"),
])
def test_merges_syntax_validation_plus_confidence_and_evidence(entry, why):
    kept, dropped = _reasons([entry, relate("Fab fragment", "Fc fragment")])
    assert len(kept) == 1 and len(dropped) == 1 and why in dropped[0]


def test_every_name_must_be_in_the_vocabulary():
    kept, dropped = _reasons([absorb("ion exchange", "HIC"), broader("HIC", "size exclusion"),
                              relate("Fab fragment", "Fc fragment")])
    assert dropped == ["not in the vocabulary: ion exchange", "not in the vocabulary: size exclusion"]
    assert len(kept) == 1


def test_an_alias_counts_as_in_the_vocabulary():
    kept, _ = _reasons([broader("mixed-mode chromatography", "multimodal cation-exchange chromatography")])
    assert len(kept) == 1


def test_names_already_one_concept_are_dropped():
    _, dropped = _reasons([relate("multimodal chromatography", "mixed-mode chromatography")])
    assert dropped == ["its names are already one concept"]


def test_a_pair_already_decided_in_any_verb_is_dropped():
    decisions = [relate("Fab fragment", "Fc fragment"), broader("chromatography", "HIC")]
    kept, dropped = _reasons([absorb("Fab fragment", "Fc fragment"), relate("HIC", "chromatography"),
                              broader("multimodal chromatography", "multimodal cation-exchange chromatography")],
                             decisions)
    assert dropped == ["pair already decided in decisions.yaml: Fab fragment / Fc fragment",
                       "pair already decided in decisions.yaml: HIC / chromatography"]
    assert len(kept) == 1


def test_a_rejected_proposal_is_never_made_again_in_any_verb():
    rejected = [{**absorb("hydrophobic interaction chromatography", "HIC"), "id": "r-1", "proposed_by": "pass2-r",
                 "rejected_at": "2026-10-16T00:00:00Z"}]
    _, dropped = _reasons([relate("HIC", "hydrophobic interaction chromatography")], rejected=rejected)
    assert dropped == ["pair already decided in rejected.yaml: HIC / hydrophobic interaction chromatography"]


def test_absorbing_a_name_decisions_already_absorbed_is_dropped():
    decisions = [absorb("multimodal chromatography", "mixed-mode chromatography")]
    _, dropped = _reasons([absorb("HIC", "mixed-mode chromatography")], decisions)
    assert dropped == ["already absorbed in decisions.yaml: mixed-mode chromatography"]


def test_one_name_absorbed_into_two_targets_drops_both():
    kept, dropped = _reasons([absorb("HIC", "Fab fragment"), absorb("Fc fragment", "Fab fragment"),
                              relate("chromatography", "multimodal chromatography")])
    assert len(kept) == 1 and len(dropped) == 2 and all("two targets" in d for d in dropped)


def test_a_relate_through_an_absorbed_name_refers_to_its_survivor():
    # Fab fragment is HIC in this file, so the relate is HIC / Fc fragment.
    good = [absorb("HIC", "Fab fragment"), relate("Fab fragment", "Fc fragment")]
    kept, dropped = _reasons(good)
    assert kept == good and dropped == []


def test_an_absorbed_name_kept_apart_from_its_own_survivor_drops_both():
    kept, dropped = _reasons([absorb("HIC", "Fab fragment"), relate("Fab fragment", "HIC"),
                              relate("Fab fragment", "Fc fragment")])
    assert len(kept) == 1 and len(dropped) == 2 and all("kept separate" in d for d in dropped)
    # Two names absorbed into one survivor and kept apart by a broader: the same contradiction.
    kept, dropped = _reasons([absorb("HIC", "Fab fragment", "Fc fragment"), broader("Fab fragment", "Fc fragment")])
    assert kept == [] and all("kept separate" in d for d in dropped)


def test_a_repeat_after_resolution_drops_the_second():
    kept, dropped = _reasons([absorb("HIC", "Fab fragment"), relate("HIC", "Fc fragment"),
                              relate("Fab fragment", "Fc fragment")])
    assert len(kept) == 2 and dropped == ["repeats entry 2"]


RUN_FIXTURE = Path(__file__).parent / "fixtures" / "consolidate_run_20261022T213406Z.yaml"
RUN_NAMES = ["C180 buckyball", "C180 fullerene", "C60 fullerene", "CM Sepharose Fast Flow", "Fab fragment",
             "Q Sepharose Fast Flow", "SP Sepharose", "SP Sepharose FF", "SP Sepharose Fast Flow", "SP Sepharose HP",
             "Willard-Chandler instantaneous interface", "antibody Fab fragment", "antigen-binding fragment",
             "fragment antigen-binding domain", "immunoglobulin G Fab fragment", "instantaneous interface",
             "instantaneous interface method"]


def test_the_entries_run_20261022T213406Z_dropped_all_pass_with_the_session_survivor():
    proposals = parse_proposals(RUN_FIXTURE.read_text(encoding="utf-8"))
    vocab = [{"canonical": n, "aliases": []} for n in RUN_NAMES]
    result = check(proposals, vocab, [], [])
    assert result.dropped == [] and result.kept == proposals
    # The session's later entries sometimes used the absorbed name: it refers to the survivor.
    late = relate("SP Sepharose FF", "SP Sepharose HP")
    assert check([*proposals, late], vocab, [], []).dropped == [(late, "repeats entry 11")]
    late = relate("SP Sepharose FF", "C60 fullerene")
    assert check([*proposals, late], vocab, [], []).dropped == []
    # A real contradiction still drops: the absorbed name related to its own survivor.
    bad = relate("C180 buckyball", "C180 fullerene")
    dropped = check([*proposals, bad], vocab, [], []).dropped
    assert [e for e, _ in dropped] == [proposals[0], bad]


def test_one_pair_in_two_verbs_drops_both_and_a_repeat_drops_the_second():
    kept, dropped = _reasons([relate("HIC", "chromatography"), broader("chromatography", "HIC")])
    assert kept == [] and all("two verbs" in d for d in dropped)
    kept, dropped = _reasons([relate("Fab fragment", "Fc fragment"), relate("Fc fragment", "Fab fragment")])
    assert len(kept) == 1 and dropped == ["repeats entry 1"]


def test_a_broader_cycle_with_the_existing_relations_is_dropped():
    # The vocabulary already says chromatography is broader than cation-exchange chromatography.
    kept, dropped = _reasons([broader("cation-exchange chromatography", "chromatography")])
    assert kept == [] and dropped == ["broader cycle with the existing and proposed relations"]


def test_a_broader_cycle_among_proposals_drops_the_entry_closing_it():
    kept, dropped = _reasons([broader("HIC", "Fab fragment"), broader("Fab fragment", "Fc fragment"),
                              broader("Fc fragment", "HIC")])
    assert len(kept) == 2 and dropped == ["broader cycle with the existing and proposed relations"]


def test_an_absorb_that_would_close_a_cycle_is_dropped():
    kept, dropped = _reasons([absorb("chromatography", "cation-exchange chromatography")])
    assert kept == [] and dropped == ["would make a broader cycle once absorbed"]


def test_describe_names_an_entry_whatever_its_names_are():
    from zotwise.consolidate.apply import describe
    assert describe({"absorb_into": 7, "absorb": [3, "a"]}) == "absorb 3, a into 7"
    assert describe({"broader": 5, "narrower": ["b", 2]}) == "5 broader than b, 2"
    assert describe({"relate": ["a", 4]}) == "relate a / 4"
    assert describe({"absorb_into": "x", "absorb": "not a list"}) == "absorb not a list into x"


@pytest.mark.parametrize("entry", [
    {"absorb_into": "x", "absorb": [3]},
    {"absorb_into": 7, "absorb": ["x"]},
    {"broader": 5, "narrower": ["x"]},
    {"broader": "x", "narrower": ["y", 2]},
    {"relate": ["x", 4]},
])
def test_a_proposal_with_any_name_not_a_string_is_dropped(entry):
    got = check([{**entry, "reason": "r", "evidence": ["E"], "confidence": "high"}], [], [], [])
    assert not got.kept and got.dropped[0][1] == NOT_TEXT


NOT_TEXT = "a name is not text (an unquoted comma in a list?)"


def test_an_unquoted_comma_in_a_flow_list_drops_the_entry_with_its_own_reason():
    # YAML reads `[1,2-diaminoethane]` as the number 1 and the string 2-diaminoethane.
    rows = parse_proposals("""\
- absorb_into: ethylenediamine
  absorb: [1,2-diaminoethane]
  reason: 1,2-diaminoethane is the systematic name of ethylenediamine
  evidence: [Fennimore et al. 2015]
  confidence: high
""")
    assert rows[0]["absorb"] == [1, "2-diaminoethane"]
    got = check(rows, [{"canonical": "ethylenediamine", "aliases": []}], [], [])
    assert not got.kept and [why for _, why in got.dropped] == [NOT_TEXT]


@pytest.mark.parametrize("entry", [
    {"absorb_into": None, "absorb": ["x"]},
    {"absorb_into": "x", "absorb": [["nested"]]},
    {"absorb_into": "x", "absorb": [None]},
    {"broader": "x", "narrower": [{"a": 1}]},
    {"relate": ["x", 1.5]},
    {"relate": ["x", True]},
])
def test_any_name_yaml_did_not_read_as_text_gets_the_same_reason(entry):
    got = check([{**entry, "reason": "r", "evidence": ["E"], "confidence": "high"}], [], [], [])
    assert not got.kept and got.dropped[0][1] == NOT_TEXT


@pytest.mark.parametrize("entry, why", [
    ({"absorb_into": "x", "absorb": "not a list"}, "name list must be a list of strings"),
    ({"absorb_into": "", "absorb": ["y"]}, "absorb_into must be one name"),
    ({"relate": ["only one"]}, "relate needs at least two names"),
])
def test_shape_problems_keep_their_own_reasons(entry, why):
    got = check([{**entry, "reason": "r", "evidence": ["E"], "confidence": "high"}], [], [], [])
    assert got.dropped[0][1] == why


ODD = [
    {}, {"absorb_into": "x"}, {"absorb": ["a"]}, {"broader": "x"}, {"narrower": ["a"]}, {"relate": None},
    {"absorb_into": None, "absorb": None}, {"absorb_into": ["x", ["y"]], "absorb": [[1, [2]], None, {"k": 3}]},
    {"broader": {"a": 1}, "narrower": 7}, {"relate": "a string"}, {"relate": [None, None]},
    {"absorb_into": 1.5, "absorb": [b"bytes"]}, {"evidence": None, "confidence": 3},
    None, 7, "text", ["a", 1], 3.2,
]


@pytest.mark.parametrize("entry", ODD)
def test_describe_prints_an_entry_of_any_shape(entry):
    from zotwise.consolidate.apply import describe
    assert isinstance(describe(entry), str)


@pytest.mark.parametrize("entry", ODD)
def test_check_drops_an_entry_of_any_shape_with_a_reason(entry):
    got = check([entry], VOCAB, [], [])
    assert not got.kept and isinstance(got.dropped[0][1], str) and got.dropped[0][1]
