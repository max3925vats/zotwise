"""Equation label normalization: printed labels to ids, display labels and block ids."""

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set

from .md import esc

logger = logging.getLogger(__name__)

_LEADING_WORD = re.compile(r"^\s*(equation|eqn|eq)\b\.?", re.IGNORECASE)
# The label token. Section-style numbers keep every part (otherwise "(2.2)" and "(2.4)" both cut to 2),
# and an appendix label keeps its letter ("(A.1)" would have collided with "(1)"); "(A 1)" is A1, like S1.
# Up to four letters, so a Roman-numeral section keeps all of them (one paper's "(II.1)" and "(III.1)" collided).
# A hyphen joins parts like a dot (one paper prints "eq 2-1").
_TOKEN = re.compile(r"[A-Za-z]{0,4}[. ]?\d+(?:[.-]\d+)*[a-z]?")
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")


def _block_id(ident: str) -> str:
    # Obsidian block ids allow only letters, digits and dashes: 2.4 is ^eq-2-4, A.1 is ^eq-a-1.
    return f"eq-{ident.lower().replace('.', '-')}"


def _raw_block_id(raw: str) -> str:
    # A colliding label's id: lower case, every run of characters other than letters and digits one dash
    # ("eq 2-2" is eq-eq-2-2).
    return "eq-" + _NOT_ALNUM.sub("-", raw.lower()).strip("-")


@dataclass(frozen=True)
class EqLabel:
    """Equation identity within one record.

    `norm` is the block id the parsed label would have; `raw` marks an equation whose parsed id
    collided with another, so it carries its printed label instead.
    """

    id: str        # e.g. "3a", "S1", "u2", "2.4", "A.1", "III.1"; the printed label when raw
    display: str   # e.g. "Eq. 3a", "Unnumbered eq. 2"; raw, eq word and brackets cut ("eq 2-2" is "Eq. 2-2")
    block_id: str  # e.g. "eq-3a", "eq-2-4", "eq-eq-2-2", "eq-eq-2-2-b"
    norm: str
    raw: bool = False


def _stripped(raw: str) -> str:
    # Strip the leading eq/eqn/equation word, then surrounding brackets and periods.
    return _LEADING_WORD.sub("", raw).strip().strip("()[]. ")


def _text(raw: Any) -> Optional[str]:
    # A label that is not a string (a bare number) reads as its text, so one odd record cannot stop a build.
    return None if raw is None else raw if isinstance(raw, str) else str(raw)


def parse_label(raw: Any) -> Optional[str]:
    """Return the label id, or None when no digit-bearing token exists."""
    text = _text(raw)
    if text is None:
        return None
    text = _stripped(text)
    match = _TOKEN.search(text)
    # A space between the letter and the number is dropped from the id ("(A 1)" is A1).
    return match.group(0).replace(" ", "") if match else None


def assign_labels(equations: List[Dict[str, Any]], citekey: str, warn: bool = True) -> List[EqLabel]:
    """Normalize every label in record order.

    A collision does not fail the note: the colliding equations keep
    their raw printed label as id, and a warning names the paper and both labels so new formats
    can still be added to the parse. `warn` is off for callers that re-derive labels the render
    already reported (the corpus database).
    """
    parsed: List[EqLabel] = []
    unnumbered = 0
    for eq in equations:
        ident = parse_label(eq.get("label"))
        if ident is None:
            unnumbered += 1
            ident = f"u{unnumbered}"
            parsed.append(EqLabel(id=ident, display=f"Unnumbered eq. {unnumbered}", block_id=_block_id(ident),
                                  norm=_block_id(ident)))
        else:
            parsed.append(EqLabel(id=ident, display=f"Eq. {ident}", block_id=_block_id(ident), norm=_block_id(ident)))

    # Compared as block ids: lowercased, so "S1" and "s1" would collide in Obsidian, and "2.1" with "2-1".
    first_raw: Dict[str, str] = {}
    colliding: Set[str] = set()
    for eq, lab in zip(equations, parsed):
        raw = _text(eq.get("label"))
        shown = raw if raw is not None else "<null>"
        if lab.norm in first_raw:
            colliding.add(lab.norm)
            if warn:
                logger.warning("equation label collision in %s: %r and %r both normalize to %s",
                               citekey, first_raw[lab.norm], shown, lab.id)
        else:
            first_raw[lab.norm] = shown
    if not colliding:
        return parsed

    # Equations outside a collision keep their ids; they are reserved first so a raw id never takes one.
    taken = {lab.block_id for lab in parsed if lab.norm not in colliding}
    out: List[EqLabel] = []
    for eq, lab in zip(equations, parsed):
        raw = _text(eq.get("label"))
        # A null label is never a parsed id, so an unnumbered equation keeps its u-id.
        if lab.norm not in colliding or raw is None:
            out.append(lab)
            continue
        base = _raw_block_id(raw)
        block, n = base, 0
        while block in taken:
            # Later ones get -b, -c in record order.
            n += 1
            block = f"{base}-{chr(ord('a') + n)}"
        taken.add(block)
        out.append(EqLabel(id=raw, display=f"Eq. {esc(_stripped(raw))}", block_id=block, norm=lab.norm, raw=True))
    return out


def resolve_derived_from(raw: str, labels: List[EqLabel], citekey: str, in_table: bool = False) -> str:
    """Render one derived_from entry as a block ref, or flag it as not in record or ambiguous.

    One aliased link form wherever a block reference renders, in the block's
    Derived from line and in the equation index table. The only difference is that a
    table cell writes the alias pipe as `\\|`, since an unescaped pipe ends the cell.
    That is table construction, not escaping of record text.
    """
    ident = parse_label(raw)
    wanted = _block_id(ident) if ident is not None else None
    # An unresolved raw label is interpolated record text, so it is escaped.
    shown = f"Eq. {ident}" if ident is not None else esc(str(raw))
    # An entry naming a colliding id could mean either equation: no link, so no wrong edge is drawn.
    if wanted is not None and any(lab.raw and lab.norm == wanted for lab in labels):
        return f"{shown} (ambiguous)"
    by_norm = {lab.norm: lab for lab in labels if not lab.raw}
    if wanted is not None and wanted in by_norm:
        lab = by_norm[wanted]
        return table_link(lab) if in_table else block_link(lab)
    if not in_table:
        # Logged once, from the block; the table resolves the same entries again.
        logger.warning("derived_from unresolved in %s: %r", citekey, raw)
    return f"{shown} (not in record)"


def block_link(lab: EqLabel) -> str:
    """Aliased block link in prose, displaying the equation's label."""
    return f"[[#^{lab.block_id}|{lab.display}]]"


def table_link(lab: EqLabel) -> str:
    """The same aliased link for a table cell, alias pipe escaped so the row holds."""
    return f"[[#^{lab.block_id}\\|{lab.display}]]"
