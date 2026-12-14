"""Title-only monitoring: every run report and the trial give, separately for
title-only candidates and the rest, the share above the bar and the verdict mix after triage.
"""

import sqlite3
from collections import Counter
from typing import AbstractSet, Dict, Iterable, List, Optional, Sequence, Tuple

from .inputs import VERDICTS

KINDS = ((0, "with abstract"), (1, "title only"))


def above_shares(conn: sqlite3.Connection, version: str, skip: AbstractSet[int]) -> Dict[int, Tuple[int, int]]:
    """title_only (0 or 1) -> (scored, above the bar) under the version, leaving out what a cut removes."""
    out = {0: (0, 0), 1: (0, 0)}
    rows = conn.execute("SELECT s.cand_id, c.title_only, s.above_bar FROM scores s JOIN candidates c USING (cand_id) "
                        "WHERE s.model_version = ? AND c.in_library = 0", (version,)).fetchall()
    for r in rows:
        if int(r[0]) in skip:
            continue
        k = int(bool(r[1]))
        scored, above = out[k]
        out[k] = (scored + 1, above + int(bool(r[2])))
    return out


def mix_line(counts: Counter, verdicts: Sequence[str] = VERDICTS) -> str:
    """The verdict mix in the order `verdicts` gives, those of the skill that ran (inputs.verdicts_for)."""
    total = sum(counts[v] for v in verdicts)
    if not total:
        return "none"
    return ", ".join(f"{v} {counts[v]} ({100 * counts[v] / total:.0f}%)" for v in verdicts)


def split_mix(pairs: Iterable[Tuple[int, Optional[str]]]) -> Dict[int, Counter]:
    """(title_only, verdict) pairs -> verdict counts per kind; a missing verdict is not counted."""
    out: Dict[int, Counter] = {0: Counter(), 1: Counter()}
    for title_only, verdict in pairs:
        if verdict:
            out[int(bool(title_only))][verdict] += 1
    return out


def title_only_lines(conn: sqlite3.Connection, version: str, skip: AbstractSet[int],
                     run_id: Optional[str] = None, verdicts: Sequence[str] = VERDICTS) -> List[str]:
    shares = above_shares(conn, version, skip)
    pairs = []
    if run_id is not None:
        pairs = conn.execute("SELECT c.title_only, t.verdict FROM triage t JOIN candidates c USING (cand_id) "
                             "WHERE t.run_id = ?", (run_id,)).fetchall()
    mix = split_mix((r[0], r[1]) for r in pairs)
    lines = ["Title only or not:"]
    for k, name in KINDS:
        scored, above = shares[k]
        share = f"{100 * above / scored:.1f}%" if scored else "-"
        lines.append(f"  {name}: above the bar {above} of {scored} ({share}); verdicts this run: {mix_line(mix[k], verdicts)}")
    return lines
