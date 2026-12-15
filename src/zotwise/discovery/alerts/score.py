"""`alerts sample-score FILE ...`: scores labelled match samples against the title rules.
Read-only, no store needed.

A labelled file is a `match-sample` TSV with `label` filled in: `correct`, `wrong` or `same_work` (a preprint,
dataset or other record of the same work, counted as correct). For rule 1 as stored (`decision_now`) and rule 2
(`decision_rule2`, when the file has it) it gives the share of wrong matches each rejects and the share of
correct matches each rejects: plain, per stratum, and stratum-weighted, each row weighted by its stratum's
`stratum_size` over the stratum's rows in the sample. The gate on rule 2 is on the weighted point estimates:
wrong rejected at least 0.90 and correct rejected at most 0.03. A 95% Wilson interval is shown for information;
for a weighted share it uses the effective sample size (Kish: the squared sum of weights over the sum of
squared weights). With several files, each is scored, then all of them together: each file's rows are weighted
by that file's own strata, and the weighted totals are added. A file without `stratum_size` (the
first sample) gets plain shares on its own, and in the combined line each of its rows weighs 1.

When the discovery store is there, each row is also re-scored under the title rule from its stored listing
(`msg_uid`, `idx`) and candidate record, the store opened read-only; the gate is then judged on the title rule.
A row whose listing or record is no longer stored is skipped and counted. `decision_now` is the decision the
file was written with (rule 1 in the early samples, the title rule since).
"""

import csv
import dataclasses
import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .match import TitleRule
from .sample import score_row

CORRECT_LABELS = frozenset({"correct", "same_work"})
WRONG_LABELS = frozenset({"wrong"})
GATE_WRONG = 0.90           # a rule must reject at least this share of wrong matches
GATE_CORRECT = 0.03         # and at most this share of correct ones
Z95 = 1.959964


class LabelError(Exception):
    """A labelled file with an unknown or empty label, or without the columns a score needs."""


@dataclass(frozen=True)
class Labelled:
    """One labelled row."""

    line: int                   # line number in its file (the header is line 1)
    key: str                    # msg_uid #idx
    stratum: str
    stratum_size: Optional[int]
    correct: bool
    now_rejects: bool
    rule2_rejects: Optional[bool]
    msg_uid: str = ""
    idx: int = 0
    source: str = ""            # the file's full path: weights are per file and stratum, and two folders can
    # each hold a sample of the same name
    rescored_rejects: Optional[bool] = None     # under `--rule N`, from the store


@dataclass(frozen=True)
class Share:
    count: int                  # rows rejected
    total: int                  # rows in the group
    share: Optional[float]      # None when the group is empty
    low: Optional[float]
    high: Optional[float]


def wilson(p: float, n: float) -> Tuple[float, float]:
    """95% Wilson score interval for a share p over n (n may be an effective size)."""
    if n <= 0:
        return 0.0, 1.0
    centre = (p + Z95 ** 2 / (2 * n)) / (1 + Z95 ** 2 / n)
    half = Z95 * math.sqrt(p * (1 - p) / n + Z95 ** 2 / (4 * n * n)) / (1 + Z95 ** 2 / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def read_labelled(path: Path) -> List[Labelled]:
    """The rows of one labelled file.

    Raises:
        LabelError: When a label is unknown or empty (naming the rows), or a needed column is missing.
    """
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        fields = reader.fieldnames or []
        for need in ("msg_uid", "idx", "stratum", "decision_now", "label"):
            if need not in fields:
                raise LabelError(f"{path.name}: no {need} column")
        rows, bad = [], []
        for line, r in enumerate(reader, start=2):
            key = f"{r['msg_uid']} #{r['idx']}"
            label = (r["label"] or "").strip()
            if label not in CORRECT_LABELS | WRONG_LABELS:
                bad.append(f"line {line} ({key}): {label or 'empty'}")
                continue
            size = (r.get("stratum_size") or "").strip()
            two = (r.get("decision_rule2") or "").strip()
            rows.append(Labelled(line, key, r["stratum"], int(size) if size else None, label in CORRECT_LABELS,
                                 r["decision_now"] == "reject", (two == "reject") if two else None,
                                 r["msg_uid"], int(r["idx"]), str(path)))
    if bad:
        raise LabelError(f"{path.name}: labels must be correct, wrong or same_work; " + "; ".join(bad))
    return rows


Weights = Dict[Tuple[str, str], float]
NOW, RULE2, RESCORED = "now_rejects", "rule2_rejects", "rescored_rejects"


def _weights(rows: Sequence[Labelled]) -> Optional[Weights]:
    """(file, stratum) -> weight: the stratum size over its rows in that file. A file without stratum_size
    weighs 1 a row; None when no file has it (plain shares only)."""
    if all(r.stratum_size is None for r in rows):
        return None
    unsized = {r.source for r in rows if r.stratum_size is None}
    sizes: Dict[Tuple[str, str], int] = defaultdict(int)
    counts: Dict[Tuple[str, str], int] = defaultdict(int)
    for r in rows:
        sizes[(r.source, r.stratum)] = max(sizes[(r.source, r.stratum)], r.stratum_size or 0)
        counts[(r.source, r.stratum)] += 1
    return {k: 1.0 if k[0] in unsized else sizes[k] / counts[k] for k in counts}


def share(rows: Sequence[Labelled], pick: str, correct: bool, weights: Optional[Weights] = None) -> Share:
    """The share of the correct (or wrong) rows that a decision (`pick`: NOW, RULE2 or RESCORED) rejects;
    weighted when `weights` is given."""
    group = [r for r in rows if r.correct == correct]
    rejects = [bool(getattr(r, pick)) for r in group]
    count = sum(rejects)
    if not group:
        return Share(0, 0, None, None, None)
    if weights is None:
        p = count / len(group)
        return Share(count, len(group), p, *wilson(p, len(group)))
    w = [weights[(r.source, r.stratum)] for r in group]
    p = sum(wi for wi, rej in zip(w, rejects) if rej) / sum(w)
    n_eff = sum(w) ** 2 / sum(wi * wi for wi in w)
    return Share(count, len(group), p, *wilson(p, n_eff))


def _fmt(s: Share, places: int) -> str:
    if s.share is None:
        return f"{s.count}/{s.total} (n/a)"
    return f"{s.count}/{s.total} ({s.share:.{places}f}, 95% {s.low:.{places}f} to {s.high:.{places}f})"


def gate_line(wrong: Share, correct: Share, name: str = "rule 2") -> str:
    ok = (wrong.share is not None and correct.share is not None and wrong.share >= GATE_WRONG
          and correct.share <= GATE_CORRECT)
    w = "n/a" if wrong.share is None else f"{wrong.share:.2f}"
    c = "n/a" if correct.share is None else f"{correct.share:.3f}"
    return (f"gate ({name}): wrong rejected {w} >= {GATE_WRONG:.2f} and correct rejected {c} <= "
            f"{GATE_CORRECT:.2f}: {'PASS' if ok else 'FAIL'}")


def _rule_lines(rows: Sequence[Labelled], pick: str, name: str, weights: Optional[Weights]) -> List[str]:
    lines = [f"  {name}: wrong rejected {_fmt(share(rows, pick, False), 2)}, "
             f"correct rejected {_fmt(share(rows, pick, True), 3)}"]
    for stratum in sorted({r.stratum for r in rows}):
        part = [r for r in rows if r.stratum == stratum]
        lines.append(f"    {stratum} ({len(part)} rows): wrong rejected {_fmt(share(part, pick, False), 2)}, "
                     f"correct rejected {_fmt(share(part, pick, True), 3)}")
    if weights is not None:
        lines.append(f"    weighted: wrong rejected {_fmt(share(rows, pick, False, weights), 2)}, "
                     f"correct rejected {_fmt(share(rows, pick, True, weights), 3)}")
    return lines


def _gate(rows: Sequence[Labelled], pick: str, name: str, weights: Optional[Weights]) -> str:
    if weights is None:
        return f"  gate ({name}): not judged (it is on the weighted shares, which need stratum_size)"
    return "  " + gate_line(share(rows, pick, False, weights), share(rows, pick, True, weights), name)


def score_lines(name: str, rows: Sequence[Labelled], rescored: bool = False, skipped: int = 0) -> List[str]:
    """The report for one file (or several together). With `rescored`, the rows carry `rescored_rejects` and
    the gate is judged on the title rule; `skipped` rows had no stored listing to re-score."""
    n_correct = sum(r.correct for r in rows)
    lines = [f"{name}: {len(rows)} rows, correct {n_correct} (same_work counted as correct), "
             f"wrong {len(rows) - n_correct}"]
    if skipped:
        lines.append(f"  skipped {skipped} rows: listing or record no longer stored, so not re-scored")
    weights = _weights(rows)
    if weights is None:
        lines.append("  no stratum_size column: plain shares only (weighting needs it)")
    elif any(r.stratum_size is None for r in rows):
        lines.append("  rows of a file without stratum_size weigh 1 each in the weighted shares")
    lines += _rule_lines(rows, NOW, "as written (decision_now)", weights)
    has_rule2 = all(r.rule2_rejects is not None for r in rows)
    if has_rule2:
        lines += _rule_lines(rows, RULE2, "rule 2 (decision_rule2)", weights)
    if rescored:
        lines += _rule_lines(rows, RESCORED, "the title rule (re-scored from the store)", weights)
        lines.append(_gate(rows, RESCORED, "the title rule", weights))
        return lines
    if not has_rule2:
        lines.append("  no store to re-score from and no decision_rule2 column: no gate")
        return lines
    lines.append(_gate(rows, RULE2, "rule 2", weights))
    return lines


def rescore(rows: Sequence[Labelled], conn: sqlite3.Connection, rule: TitleRule) -> Tuple[List[Labelled], int]:
    """The rows with `rescored_rejects` under `rule`, from each row's stored listing and record; (rows, how many
    were skipped because the listing or its record is no longer stored). Reads only."""
    out: List[Labelled] = []
    skipped = 0
    for r in rows:
        row = conn.execute("SELECT * FROM alert_listings WHERE msg_uid = ? AND idx = ?", (r.msg_uid, r.idx)).fetchone()
        if row is None or not row["record"]:
            skipped += 1
            continue
        out.append(dataclasses.replace(r, rescored_rejects=not score_row(row, rule).accepted))
    return out, skipped


def score_files(paths: Sequence[Path], rule: Optional[TitleRule] = None,
                conn: Optional[sqlite3.Connection] = None) -> List[str]:
    """Every file, then all together when there are several. With `rule` (and `conn`, the store opened
    read-only), each row is re-scored under the title rule first.

    Raises:
        LabelError: As read_labelled.
    """
    per_file = []
    for p in paths:
        rows, skipped = read_labelled(p), 0
        if rule is not None:
            if conn is None:
                raise ValueError("re-scoring under a rule needs the discovery store")
            rows, skipped = rescore(rows, conn, rule)
        per_file.append((p, rows, skipped))
    lines: List[str] = []
    for path, rows, skipped in per_file:
        lines += score_lines(path.name, rows, rule is not None, skipped)
    if len(per_file) > 1:
        lines += score_lines(f"all {len(per_file)} files together", [r for _, rows, _ in per_file for r in rows],
                             rule is not None, sum(s for _, _, s in per_file))
    return lines


__all__ = ["GATE_CORRECT", "GATE_WRONG", "LabelError", "Labelled", "Share", "gate_line", "read_labelled", "score_files",
           "rescore", "score_lines", "share", "wilson"]
