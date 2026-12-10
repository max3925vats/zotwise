"""The hub's Summary section and the Background callout."""

from zotwise.render.summary_block import (BACKGROUND_TITLE, CiteTarget, SummaryContext, cite_text, hub_summary,
                                           link_for)
from zotwise.summaries.store import EXPLAINER, SUMMARY, Current, Stored

TARGETS = {"A1": CiteTarget("Thornell et al - 2012", "Thornell 2012"),
           "B2": CiteTarget("Quorin - 2015", "Quorin 2015")}
LINK = link_for(TARGETS, "Literature/Extractions")
H = "[[Literature/Extractions/Thornell et al - 2012|Thornell 2012]]"
P = "[[Literature/Extractions/Quorin - 2015|Quorin 2015]]"

SUMMARY_ROW = Stored("capto mmc", SUMMARY, ("A1", "B2", "C3"), "2026-10-23T08:00:00+00:00",
                     in_library="Papers use it as the reference multimodal resin [@A1; @B2].",
                     roles=("Resin in column experiments [@A1]", "Free ligand in NMR studies ([@B2])"),
                     development="Early column work [@A1]. Later NMR [@B2].",
                     agreements="The papers do not disagree.", cited=("A1", "B2"))
LONG_ROW = Stored("capto mmc", EXPLAINER, ("A1", "B2", "C3"), "2026-10-23T08:00:00+00:00",
                  explainer="## What it is\nA resin with $K_d$ terms.\n\n# How it works\nBinding.", explainer_kind="long")
LAB_ROW = Stored("capto mmc", EXPLAINER, ("A1", "B2", "C3"), "2026-10-23T08:00:00+00:00",
                 explainer="A name these papers give to one of their prototype resins.", explainer_kind="not_general")


P3 = ["A1", "B2", "C3"]


def _ctx(*rows: Stored, min_papers: int = 3) -> SummaryContext:
    c = Current()
    for r in rows:
        c.rows.setdefault(r.concept_key, {})[r.part] = r
    return SummaryContext(c, min_papers)


def test_summary_only():
    text = hub_summary(_ctx(SUMMARY_ROW), "capto mmc", P3, LINK)
    assert text.split("\n\n") == [
        "## Summary",
        f"**In your library:** Papers use it as the reference multimodal resin ({H}, {P}).",
        f"**Roles and uses**\n- Resin in column experiments ({H})\n- Free ligand in NMR studies ({P})",
        f"**How it developed:** Early column work ({H}). Later NMR ({P}).",
        "**Agreements and conflicts:** The papers do not disagree.",
        "*From 3 papers, 2026-10-23.*",
    ]
    assert "[!info]" not in text


def test_explainer_only_renders_the_callout_without_a_summary_heading():
    text = hub_summary(_ctx(LONG_ROW), "capto mmc", P3, LINK)
    assert text.splitlines() == [f"> [!info]- {BACKGROUND_TITLE}", "> ### What it is", "> A resin with $K_d$ terms.",
                                 ">", "> ### How it works", "> Binding."]


def test_both_summary_then_callout():
    text = hub_summary(_ctx(SUMMARY_ROW, LONG_ROW), "capto mmc", [*P3, "D4", "E5"], LINK)
    assert text.startswith("## Summary\n\n") and "*From 3 papers, 2026-10-23.*\n\n> [!info]- Background" in text


def test_not_general_is_the_same_callout_with_its_line():
    text = hub_summary(_ctx(SUMMARY_ROW, LAB_ROW), "capto mmc", P3, LINK)
    assert text.endswith(f"> [!info]- {BACKGROUND_TITLE}\n> A name these papers give to one of their prototype resins.")


def test_a_cited_key_gone_from_the_corpus_is_plain_text():
    assert cite_text("Shown before [@A1; @GONE].", LINK) == f"Shown before ({H}, GONE (not in library))."


def test_prose_is_escaped_and_citations_are_not():
    assert cite_text("A *bold* claim_x [@A1]", LINK) == f"A \\*bold\\* claim\\_x ({H})"


def test_below_the_threshold_and_without_text():
    # Below 3 papers the explainer always renders; the summary renders while
    # every paper it cites (A1, B2) is still in the concept, and is hidden once one has left.
    both = hub_summary(_ctx(SUMMARY_ROW, LONG_ROW), "capto mmc", ["A1", "B2"], LINK)
    assert both.startswith("## Summary") and "[!info]- Background" in both
    hidden = hub_summary(_ctx(SUMMARY_ROW, LONG_ROW), "capto mmc", ["A1"], LINK)
    assert "## Summary" not in hidden and hidden.startswith("> [!info]- Background")
    # At or above the threshold the summary renders as before, a cited paper gone shown as plain text.
    assert hub_summary(_ctx(SUMMARY_ROW), "capto mmc", ["A1", "C3", "D4"], LINK).startswith("## Summary")
    assert hub_summary(_ctx(SUMMARY_ROW), "another concept", P3, LINK) == ""
    assert hub_summary(None, "capto mmc", P3, LINK) == ""


def test_text_under_a_retired_key_renders_for_the_concept_now_holding_it():
    ctx = _ctx(SUMMARY_ROW).resolved([("capto mmc resin", ["Capto MMC resin", "Capto MMC"], ["A1", "B2", "C3"])])
    assert hub_summary(ctx, "capto mmc resin", P3, LINK).startswith("## Summary")
    # Other papers: not a rename but a merge, and every cited paper is the concept's: it renders.
    ctx = _ctx(SUMMARY_ROW).resolved([("capto mmc resin", ["Capto MMC resin", "Capto MMC"], ["A1", "B2", "D4"])])
    assert hub_summary(ctx, "capto mmc resin", ["A1", "B2", "D4"], LINK).startswith("## Summary")
    # A cited paper (B2) not in the concept: nothing.
    ctx = _ctx(SUMMARY_ROW).resolved([("capto mmc resin", ["Capto MMC resin", "Capto MMC"], ["A1", "C3", "D4"])])
    assert hub_summary(ctx, "capto mmc resin", ["A1", "C3", "D4"], LINK) == ""


def test_citations_already_in_parentheses_get_no_second_pair():
    assert cite_text("used ([@A1]; [@B2]).", LINK) == f"used ({H}; {P})."
    assert cite_text("(e.g. [@A1])", LINK) == f"(e.g. {H})"
    assert cite_text("([@A1]) then [@B2]", LINK) == f"({H}) then ({P})"
