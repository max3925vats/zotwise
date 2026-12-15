"""The report's numbers, as pure functions of the experiment's records.

Overlap is shared over union throughout. A pair where both sides are empty has no overlap to measure and
is left out of the mean, not counted as agreement. Every mean carries the count it rests on.
"""

import itertools
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from ..ingest.input_modes import PDF
from ..render.concepts import BUCKETS, concept_name, normalize
from .plan import MANIFEST, Arm, read_manifest
from ..ingest.queue import read_record

logger = logging.getLogger(__name__)

# (label, JSON field) in the report's order.
ARRAYS: Tuple[Tuple[str, str], ...] = (
    ("key citations", "key_citations"), ("results", "quantitative_results"), ("parameters", "key_parameters"),
    ("equations", "key_equations"), ("exhibits", "exhibits"), ("materials", "materials_systems"),
    ("assumptions", "assumptions"), ("limitations", "limitations"), ("open questions", "open_questions"),
    ("concepts", "concepts"))
SETS = ("key citation strings", "concept names", "result values", "parameter values")
AGREEMENT = ("study_type", "scale", "overall_confidence")
# The keys every manifest line of an extraction experiment carries; a line without one is not read.
REQUIRED = ("arm", "item_key", "repeat", "outcome", "model_requested", "effort", "skill_version", "skill_hash")

# arm name -> item key -> repeat -> record
Runs = Dict[str, Dict[str, Dict[int, Dict[str, Any]]]]


@dataclass(frozen=True)
class Stat:
    """A mean with its range and the number of values it rests on."""

    mean: Optional[float]
    low: Optional[float]
    high: Optional[float]
    n: int


def stat(values: Iterable[Optional[float]]) -> Stat:
    got = [v for v in values if v is not None]
    if not got:
        return Stat(None, None, None, 0)
    return Stat(sum(got) / len(got), min(got), max(got), len(got))


def jaccard(a: FrozenSet[Any], b: FrozenSet[Any]) -> Optional[float]:
    union = a | b
    return len(a & b) / len(union) if union else None


def mean_pairwise(sets: Sequence[FrozenSet[Any]]) -> Stat:
    return stat(jaccard(a, b) for a, b in itertools.combinations(sets, 2))


def _norm(value: Any) -> str:
    return " ".join(str(value).split()).casefold() if value is not None else ""


def _dicts(record: Dict[str, Any], field: str) -> List[Dict[str, Any]]:
    value = record.get(field)
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def count(record: Dict[str, Any], field: str) -> int:
    value = record.get(field)
    if field == "concepts":
        return sum(len(value.get(b) or []) for b in BUCKETS) if isinstance(value, dict) else 0
    return len(value) if isinstance(value, list) else 0


def value_set(record: Dict[str, Any], which: str) -> FrozenSet[Any]:
    """One of SETS for one record. Values are value and units, whitespace and case normalized; concept names
    are compared as the hub index normalizes them (the identity a hub is keyed by)."""
    if which == "key citation strings":
        return frozenset(c["reference_string"] for c in _dicts(record, "key_citations")
                         if isinstance(c.get("reference_string"), str))
    if which == "concept names":
        raw = record.get("concepts")
        concepts: Dict[str, Any] = raw if isinstance(raw, dict) else {}
        return frozenset(normalize(concept_name(x)) for b in BUCKETS for x in concepts.get(b) or []
                         if concept_name(x))
    field = "quantitative_results" if which == "result values" else "key_parameters"
    return frozenset((_norm(x.get("value")), _norm(x.get("units"))) for x in _dicts(record, field)
                     if x.get("value") is not None)


def agreement_value(record: Dict[str, Any], field: str) -> Any:
    if field == "overall_confidence":
        quality = record.get("quality")
        return quality.get(field) if isinstance(quality, dict) else None
    return record.get(field)


def load_runs(root: Path) -> Tuple[Runs, Dict[str, Arm], Dict[str, Dict[str, int]], List[Dict[str, Any]]]:
    """Every kept run under the experiment, by arm, paper and repeat; the arms as the manifest records them;
    per arm the outcome counts of the latest manifest line per run; and the manifest itself.

    Only runs whose latest manifest line is ok count. A model mismatch keeps its JSON on disk but is
    left out of every number, and counted. A line lacking a key every line carries (a hand edit, a line from
    another tool) is left out of everything, with a warning, rather than ending the report."""
    every = read_manifest(root)
    manifest = [row for row in every if _well_formed(row)]
    skipped = len(every) - len(manifest)
    if skipped:
        logger.warning("%s: %d manifest line(s) without the keys every line carries were left out", root / MANIFEST,
                       skipped)
    latest: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
    arms: Dict[str, Arm] = {}
    for row in manifest:
        latest[(row["arm"], row["item_key"], int(row["repeat"]))] = row
        # A line without `input` is the pdf mode; the arm name carries any other as prefix.
        mode = row.get("input") or PDF
        bare = ("" if mode == PDF else f"{mode}_") + f"{row['model_requested']}_{row['effort']}"
        arms[row["arm"]] = Arm(row["model_requested"], row["effort"], Path(row.get("skill_dir") or ""),
                               row["skill_version"], row["skill_hash"], row["arm"] == bare, mode,
                               row.get("skill_name") or "paper-extract")
    runs: Runs = {}
    outcomes: Dict[str, Dict[str, int]] = {}
    for (arm, key, n), row in sorted(latest.items()):
        outcomes.setdefault(arm, {})
        outcomes[arm][row["outcome"]] = outcomes[arm].get(row["outcome"], 0) + 1
        if row["outcome"] != "ok":
            continue
        record = read_record(root / arm / f"{key}.{n}.json")
        if record is not None:
            runs.setdefault(arm, {}).setdefault(key, {})[n] = record
    return runs, arms, outcomes, manifest


def _well_formed(row: Dict[str, Any]) -> bool:
    if any(row.get(k) is None for k in REQUIRED):
        return False
    try:
        int(row["repeat"])
    except (TypeError, ValueError):
        return False
    return True


def coverage(by_arm: Dict[str, List[FrozenSet[Any]]]) -> Tuple[Dict[str, Stat], Dict[str, Optional[float]]]:
    """For one paper: per arm, the share of the arm's union each run captured; and the share of the union
    over all arms each arm's union captured."""
    unions = {arm: frozenset().union(*sets) for arm, sets in by_arm.items()}
    everything = frozenset().union(*unions.values()) if unions else frozenset()
    within = {arm: stat(len(s) / len(unions[arm]) if unions[arm] else None for s in sets)
              for arm, sets in by_arm.items()}
    across = {arm: (len(u) / len(everything) if everything else None) for arm, u in unions.items()}
    return within, across
