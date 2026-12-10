"""Labelled samples of the Crossref title match for Scholar Alert listings.

- `alerts match-sample [--n 100] [--exclude FILE ...] [--out NAME] [--seed S]` (read-only on the store): writes
  `<data_dir>/discovery/<NAME>` (default `match_sample.tsv`), a sample of stored Crossref title matches for
  labelling, one row per distinct title, drawn with a fixed seed. Each row is scored under the title rule and
  lands in one stratum, in this order: `flip` (stored, so accepted when it was matched, and the title rule
  rejects it), `boundary` (the title rule accepts, coverage under 0.9), `above` (the rest). Up to 40% of the
  rows come from `flip`, up to 40% from `boundary`, the rest from `above`; a stratum short of its share leaves
  its places to the next one (and, when `above` runs short, back to the earlier ones), so the sample reaches n
  when it can. `stratum_size` is how many distinct titles the stratum held before drawing (rows excluded from
  drawing included, since they belong to the same population), for weighting in `alerts sample-score`.
  Rows in an `--exclude` file (by `msg_uid` and `idx`, and by title id) are never drawn. A file that already
  has a label filled in is never overwritten.
"""

import csv
import random
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .match import CROSSREF, TitleRule, _title_id, agreements, candidate_from_json, coverage, decision, \
    token_set_ratio
from .parse import split_author_line

SAMPLE_FILE = "match_sample.tsv"
SAMPLE_SEED = 56            # fixed, so the same store gives the same sample (the first sample's seed)
EXCLUDE_SEED = 5402         # the default once earlier samples are excluded (the second sample's seed)
BOUNDARY_COVERAGE = 0.9
FLIP_SHARE = 0.4            # of n, at most, from `flip`; the same again from `boundary`
BOUNDARY_SHARE = 0.4
STRATA = ("flip", "boundary", "above")
COLUMNS = ("msg_uid", "idx", "stratum", "ratio", "coverage", "shorter_tokens", "surname_agrees", "year_agrees",
           "decision_now", "reject_reason", "stratum_size",
           "alert_title", "crossref_title", "alert_authors_venue", "alert_year", "crossref_first_author",
           "crossref_year", "doi", "label")


class SampleError(Exception):
    """The sample cannot be written (a labelled file in the way)."""


@dataclass(frozen=True)
class Scored:
    """One stored Crossref match, scored again under one rule."""

    row: sqlite3.Row
    ratio: float
    coverage: float
    shorter: int
    surname_ok: bool
    year_ok: bool
    accepted: bool
    reason: Optional[str]       # why rejected (match.PEER_REVIEW, COVERAGE, ...); FRAGMENT or None when accepted
    alert_year: Optional[int]
    first_author: str
    title: str
    year: Optional[int]
    doi: str


def _stored(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute("SELECT * FROM alert_listings WHERE match = ? AND record IS NOT NULL ORDER BY msg_uid, idx",
                        (CROSSREF,)).fetchall()


def score_row(row: sqlite3.Row, rule: TitleRule) -> Scored:
    cand = candidate_from_json(row["record"])
    line = split_author_line(row["raw_authors_venue"] or "")
    title = row["raw_title"] or ""
    share, shorter = coverage(title, cand.title)
    surname_ok, year_ok = agreements(line.first_surname, line.year, cand)
    reason, accepted, _ = decision(title, line.first_surname, line.year, cand, rule)
    family = (cand.authors[0].get("family") if cand.authors else None) or ""
    return Scored(row, token_set_ratio(title, cand.title), share, shorter, surname_ok, year_ok, accepted,
                  reason, line.year, family, cand.title or "", cand.year, cand.doi or "")


def _row_title_id(row: sqlite3.Row) -> str:
    return _title_id(row["raw_title"] or "", split_author_line(row["raw_authors_venue"] or "").first_surname)


def _one_per_title(rows: Iterable[sqlite3.Row]) -> List[sqlite3.Row]:
    seen: Dict[str, sqlite3.Row] = {}
    for r in rows:
        seen.setdefault(_row_title_id(r), r)
    return list(seen.values())


@dataclass(frozen=True)
class Excluded:
    """Rows of earlier sample files: never drawn again."""

    keys: Set[Tuple[str, int]] = field(default_factory=set)
    title_ids: Set[str] = field(default_factory=set)

    @classmethod
    def from_files(cls, paths: Iterable[Path]) -> "Excluded":
        keys: Set[Tuple[str, int]] = set()
        title_ids: Set[str] = set()
        for path in paths:
            with path.open(encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f, delimiter="\t"):
                    keys.add((r["msg_uid"], int(r["idx"])))
                    line = split_author_line(r.get("alert_authors_venue") or "")
                    title_ids.add(_title_id(r.get("alert_title") or "", line.first_surname))
        return cls(keys, title_ids)

    def holds(self, row: sqlite3.Row) -> bool:
        return (row["msg_uid"], row["idx"]) in self.keys or _row_title_id(row) in self.title_ids


@dataclass(frozen=True)
class Drawn:
    """One sampled match: its stratum, the stratum's size, and the match under the title rule."""

    stratum: str
    stratum_size: int
    now: Scored


def _stratum(now: Scored) -> str:
    # Every stored match was accepted when it was made, so a rejection now is a flip.
    if not now.accepted:
        return "flip"
    if now.coverage < BOUNDARY_COVERAGE:
        return "boundary"
    return "above"


def _allocate(sizes: Dict[str, int], n: int) -> Dict[str, int]:
    """Rows per stratum: flip and boundary up to their shares, the rest above; shortfalls move on, then back."""
    caps = {"flip": round(n * FLIP_SHARE), "boundary": round(n * BOUNDARY_SHARE)}
    want: Dict[str, int] = {}
    left = n
    for name in STRATA:
        # A stratum short of its share leaves its places to the next one: the cap grows by what came before.
        cap = left if name == "above" else min(left, caps[name] + sum(caps[s] - want[s] for s in want))
        want[name] = min(sizes[name], cap)
        left -= want[name]
    for name in ("boundary", "flip"):        # `above` short: the earlier strata take the rest, so n is reached
        extra = min(left, sizes[name] - want[name])
        want[name] += extra
        left -= extra
    return want


def draw_sample(conn: sqlite3.Connection, rule: TitleRule, n: int, exclude: Excluded = Excluded(),
                seed: int = SAMPLE_SEED) -> List[Drawn]:
    """The sample, flip first, each stratum in a seeded random order."""
    by_stratum: Dict[str, List[Scored]] = {s: [] for s in STRATA}
    sizes: Counter = Counter()
    for row in _one_per_title(_stored(conn)):
        now = score_row(row, rule)
        stratum = _stratum(now)
        sizes[stratum] += 1
        if not exclude.holds(row):
            by_stratum[stratum].append(now)
    rng = random.Random(seed)
    for name in STRATA:
        rng.shuffle(by_stratum[name])
    want = _allocate({s: len(by_stratum[s]) for s in STRATA}, n)
    return [Drawn(s, sizes[s], now) for s in STRATA for now in by_stratum[s][:want[s]]]


def _cell(value: object) -> str:
    # Titles can carry tabs or line breaks from an email; one TSV row per match needs neither.
    return " ".join(str(value).split()) if value is not None else ""


def has_labels(path: Path) -> bool:
    """True when the TSV at `path` has any `label` filled in."""
    if not path.exists():
        return False
    with path.open(encoding="utf-8", newline="") as f:
        return any((r.get("label") or "").strip() for r in csv.DictReader(f, delimiter="\t"))


def write_sample(conn: sqlite3.Connection, rule: TitleRule, n: int, data_dir: Path, exclude: Excluded = Excluded(),
                 seed: int = SAMPLE_SEED, name: str = SAMPLE_FILE) -> Tuple[Path, Dict[str, int]]:
    """Writes the TSV; returns (path, rows per stratum).

    Raises:
        SampleError: When the file exists and has a label filled in.
    """
    path = data_dir / "discovery" / name
    if has_labels(path):
        raise SampleError(f"{path} has labels filled in; not overwritten (pass another --out)")
    rows = draw_sample(conn, rule, n, exclude, seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(COLUMNS)
        for d in rows:
            s = d.now
            w.writerow([_cell(v) for v in (
                s.row["msg_uid"], s.row["idx"], d.stratum, f"{s.ratio:.4f}", f"{s.coverage:.4f}", s.shorter,
                int(s.surname_ok), int(s.year_ok), "accept" if s.accepted else "reject",
                "" if s.accepted else s.reason or "", d.stratum_size,
                s.row["raw_title"], s.title, s.row["raw_authors_venue"], s.alert_year, s.first_author, s.year,
                s.doi, "")])
    return path, {name: sum(1 for d in rows if d.stratum == name) for name in STRATA}


__all__ = ["COLUMNS", "Drawn", "EXCLUDE_SEED", "Excluded", "SAMPLE_FILE", "SAMPLE_SEED", "SampleError", "draw_sample",
           "has_labels", "score_row", "write_sample"]
