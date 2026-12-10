"""One "not a paper" check, shared by every feed and by the alert resolver.

A record is not a paper when its type says so (a type discovery does not keep, or a notice, retraction or
withdrawal type), or when its title is a notice or a piece of journal paratext. Sources type many of these
`journal-article` (Crossref gives a correction, a cover or an editorial board the same type as a paper), so the
title is the only sign. The patterns were chosen against the stored candidates: each catches only notices or
paratext there, and the near misses in the tests ("Correction of ...", "Cover crops ...", "Posterior ...",
"Withdrawal of ...") stay papers.

`not_a_paper` gives the reason: `notice`, `paratext` or `type`. Reasons are words, not sentences, so the cut
report can count per reason and the alert resolver can write `not a paper: <reason>`.
"""

import re
from typing import FrozenSet, Optional, Pattern, Tuple

from .worktypes import EUROPEPMC, EUROPEPMC_NOT_PAPER, kept_type

NOTICE, PARATEXT, TYPE = "notice", "paratext", "type"
REASONS = (NOTICE, PARATEXT, TYPE)

# Registry types (Crossref and OpenAlex spellings) of notices the alert resolver follows to their paper, and of
# retraction and withdrawal notices. A record of one of these types is never a paper itself.
NOTICE_TYPES: FrozenSet[str] = frozenset({"erratum", "correction", "corrigendum", "editorial-note",
                                          "expression-of-concern", "expression_of_concern", "addendum",
                                          "clarification"})
RETRACTION_TYPES: FrozenSet[str] = frozenset({"retraction", "removal"})
WITHDRAWAL_TYPES: FrozenSet[str] = frozenset({"withdrawal"})

# (reason, pattern) over the title trimmed, with runs of white space made one space, and case-folded.
TITLE_PATTERNS: Tuple[Tuple[str, Pattern[str]], ...] = tuple((reason, re.compile(p)) for reason, p in (
    # "Correction: ...", "Corrigendum to ...", "Erratum: ...", "Addendum to ...", or the bare word.
    (NOTICE, r"^(correction|corrigendum|erratum|addendum)( to\b|:|$)"),
    # PNAS's form, "Correction for Smith et al., <title>" or "Correction for Smith and Jones, <title>". The author
    # part and its comma are required: "Correction for attenuation in ..." is a paper.
    (NOTICE, r"^(correction|erratum) for [^,]{1,60}( et al\.| and [^,]+),"),
    # Springer Nature's "Author Correction: ..." and "Publisher Correction: ...".
    (NOTICE, r"^(author|publisher)('s)? correction\b"),
    # "Retraction: ...", "Retraction of ...", "Retraction Note: ...", "Retraction notice to ...".
    (NOTICE, r"^retraction( of\b| note\b| notice\b|:|$)"),
    # Elsevier's "RETRACTED: <title>" and a preprint server's "WITHDRAWN: <title>". "Withdrawal of ..." is a
    # common start of a clinical paper's title, so a withdrawal notice needs its colon.
    (NOTICE, r"^(retracted|withdrawn|withdrawal( notice)?):"),
    # "Expression of Concern: ...", "Expression of Concern for Smith et al., ...", "Expression of Concern to ...",
    # "Editorial Expression of Concern: ...", and "Notice of Retraction: ...".
    (NOTICE, r"^(editorial )?expression of concern( for\b| to\b|:|$)"),
    (NOTICE, r"^notice of (retraction|concern|withdrawal)"),
    # PLOS's "Editorial Note: <title>", which flags a concern about a paper.
    (NOTICE, r"^editorial note:"),
    # Wiley's "Issue Information", ACS's "Issue Publication Information" and "Issue Editorial Masthead".
    (PARATEXT, r"^issue (information|publication information|editorial masthead)"),
    (PARATEXT, r"^masthead\b"),
    # "Front Cover", "Back cover", "Inside Front Cover: ...", "Cover Picture: ...", "Cover Feature: ...". A
    # colon or the end must follow, so "Cover crops ..." and "Coverage ..." stay papers.
    (PARATEXT, r"^((front|back|inside front|inside back) )?cover( image| picture| feature| art)?(:|$)"),
    # "Contents list", "Table of Contents", "Contents continued", "Graphical contents ...".
    (PARATEXT, r"^(table of )?contents( list| continued)?$"),
    (PARATEXT, r"^graphical contents"),
    (PARATEXT, r"^editorial board"),
    (PARATEXT, r"^(author|authors) guidelines"),
    (PARATEXT, r"^(instructions|guide|information) for authors"),
    (PARATEXT, r"^call for papers"),
    (PARATEXT, r"^(acknowledg(e)?ment|thanks) to (the )?reviewers"),
    (PARATEXT, r"^reviewer acknowledg"),
    (PARATEXT, r"^in this issue$"),
    # "Poster list" and iGEM's "Poster: <team> <project>"; the word boundary keeps "Posterior ..." a paper.
    (PARATEXT, r"^poster\b"),
    # A supplement registered as its own record and titled only as one.
    (PARATEXT, r"^supplement(ary)? (material|materials|information)$"),
))


def folded(title: Optional[str]) -> str:
    """The title as the patterns read it: trimmed, white space made single spaces, case-folded."""
    return " ".join((title or "").split()).casefold()


def title_reason(title: Optional[str]) -> Optional[str]:
    """The reason the title alone gives, or None."""
    text = folded(title)
    if not text:
        return None
    for reason, pattern in TITLE_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def matching_pattern(title: Optional[str]) -> Optional[str]:
    """The first pattern the title matches (its source text), for counts per pattern; None for none."""
    text = folded(title)
    for _, pattern in TITLE_PATTERNS:
        if text and pattern.search(text):
            return pattern.pattern
    return None


def not_a_paper(title: Optional[str], work_type: Optional[str], source: Optional[str] = None) -> Optional[str]:
    """The reason a record is not a paper (`notice`, `paratext` or `type`), or None for a paper.

    A notice, retraction or withdrawal type is a `notice`; any other type discovery does not keep is `type`. A
    stored candidate keeps its type without the source, so `source` is optional; given as `europepmc`, the
    Europe PMC types that mark an editorial or erratum also count (its records can carry one beside "Journal
    Article")."""
    kind = (work_type or "").strip().lower()
    if kind in NOTICE_TYPES | RETRACTION_TYPES | WITHDRAWAL_TYPES:
        return NOTICE
    if not kept_type(work_type) or (source == EUROPEPMC and kind in EUROPEPMC_NOT_PAPER):
        return TYPE
    return title_reason(title)


__all__ = ["NOTICE", "NOTICE_TYPES", "PARATEXT", "REASONS", "RETRACTION_TYPES", "TITLE_PATTERNS", "TYPE",
           "WITHDRAWAL_TYPES", "folded", "matching_pattern", "not_a_paper", "title_reason"]
