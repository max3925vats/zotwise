"""Equations fill checks: each check failing alone drops its entry, an id missing from the file is listed,
and the plain string LaTeX checks."""

import pytest

from zotwise.equations.checks import OutputUnreadable, check, latex_problem, parse_output

IDS = ["AAAA0001#1"]


def _entry(**kw):
    base = {"id": "AAAA0001#1", "status": "transcribed", "expression": "q = \\frac{a}{b}", "confidence": "high",
            "unlisted_symbols": [], "note": None}
    base.update(kw)
    return {k: v for k, v in base.items() if v is not ...}


def _why(entry) -> str:
    c = check([entry], IDS)
    assert c.kept == {}
    return c.dropped[0][1]


def test_a_good_entry_is_kept():
    c = check([_entry(unlisted_symbols=["\\beta"])], IDS)
    assert c.kept["AAAA0001#1"]["expression"] == "q = \\frac{a}{b}" and c.dropped == [] and c.missing == []
    assert c.kept["AAAA0001#1"]["unlisted_symbols"] == ["\\beta"]


@pytest.mark.parametrize("entry, why", [
    (_entry(expression=""), "transcribed without an expression"),
    (_entry(expression="\\frac{a}{b"), "unbalanced {}"),
    (_entry(expression="\\left( a \\right"), None),            # balanced: \right followed by nothing is fine
    (_entry(expression="\\left( a + b"), "\\left and \\right do not match"),
    (_entry(expression="\\begin{aligned} a \\end{array}"), "\\begin and \\end do not match"),
    (_entry(expression="\\begin{aligned} a"), "\\begin and \\end do not match"),
    (_entry(expression="$a = b$"), "contains $"),
    (_entry(expression="a \u2014 b"), "expression contains an em dash"),
    (_entry(confidence="medium", note="subscript \u2014 maybe i"), "note contains an em dash"),
    (_entry(status="unreadable", expression=..., confidence=..., note="blurred \u2014 scan"),
     "note contains an em dash"),
    (_entry(confidence="sure"), "confidence 'sure' is not one of high, medium, low"),
    (_entry(confidence="medium"), "confidence medium without a note"),
    (_entry(confidence="low", note=""), "confidence low without a note"),
    (_entry(status="guessed"), "status 'guessed' is not one of transcribed, ambiguous, not_on_page, unreadable"),
    (_entry(status="ambiguous", expression=..., confidence=...), "status ambiguous without a note"),
    (_entry(status="not_on_page", note="not there"), "status not_on_page with an expression"),
])
def test_each_check_failing_alone(entry, why):
    if why is None:
        assert check([entry], IDS).kept
    else:
        assert _why(entry) == why


def test_other_statuses_with_a_note_are_kept():
    c = check([_entry(status="unreadable", expression=None, confidence=None, note="page blank")], IDS)
    assert c.kept["AAAA0001#1"] == {"status": "unreadable", "note": "page blank"}


def test_ids_not_due_duplicates_and_missing():
    c = check([_entry(id="ZZZZ9999#1")], IDS)
    assert c.dropped == [("ZZZZ9999#1", "not an id of this session")] and c.missing == ["AAAA0001#1"]
    c = check([_entry(), _entry()], IDS)
    assert c.kept == {} and [w for _, w in c.dropped] == ["2 entries for one id"] * 2 and c.missing == []
    c = check([], ["AAAA0001#1", "AAAA0001#2"])
    assert c.missing == ["AAAA0001#1", "AAAA0001#2"]


def test_escaped_braces_and_arrows_are_not_groups():
    assert latex_problem("\\{ a \\} \\rightarrow b \\leftarrow c") is None
    assert latex_problem("\\left\\{ a \\right.") is None


def test_a_file_that_does_not_parse():
    with pytest.raises(OutputUnreadable):
        parse_output("{not: yaml: [")
    with pytest.raises(OutputUnreadable):
        parse_output("id: x\n")
