"""Applying checked proposals, and the pending list.

High confidence goes into concepts_merges.yaml with `decided_by: pass2-<run id>`; medium and low go to
merges_review.yaml, each with an id, for `zotwise merges accept | reject`. `merges revert RUN_ID` takes a
run's applied and pending entries back out into merges_reverted.yaml. The next render applies any change (the render
fingerprint covers concepts_merges.yaml).
"""

from typing import Any, Dict, List, Sequence, TextIO, Tuple

from ..config import Config
from ..console import alert, say
from ..ingest.extract import utc_iso
from ..render.passes import INDEX_NAME, _load_yaml
from .checks import check, verb
from .store import (accepted, append_entries, read_entries, rejected_path, remove_entries, review_path,
                    reverted_path)

_ORDER = ("absorb_into", "absorb", "broader", "narrower", "relate", "reason", "evidence", "decided_by", "confidence")


def _ordered(entry: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    merged = {**entry, **extra}
    head: Dict[str, Any] = {k: merged[k] for k in ("id", "proposed_by") if k in merged}
    return {**head, **{k: merged[k] for k in _ORDER if k in merged}}


def _names(value: Any, sep: str) -> str:
    # A model reply may hold a number, a null or a nested list where a name list belongs; the entry is dropped
    # by the checks, and the line that says so must still print, so anything is shown as written.
    if isinstance(value, list):
        return sep.join(str(n) for n in value)
    return "" if value is None else str(value)


def describe(entry: Any) -> str:
    """One line naming what an entry decides, whatever its shape: a missing key, a number, a null or a
    non-mapping prints as written rather than failing the run report."""
    if not isinstance(entry, dict):
        return str(entry)
    if "absorb_into" in entry:
        return f"absorb {_names(entry.get('absorb'), ', ')} into {_names(entry['absorb_into'], ', ')}"
    if "broader" in entry:
        return f"{_names(entry['broader'], ', ')} broader than {_names(entry.get('narrower'), ', ')}"
    if "relate" in entry:
        return f"relate {_names(entry['relate'], ' / ')}"
    return str(entry)


def apply_checked(cfg: Config, run_id: str, kept: Sequence[Dict[str, Any]]) -> Tuple[List[Dict], List[Dict]]:
    """(applied, pending). High confidence into concepts_merges.yaml, the rest to merges_review.yaml."""
    applied = [_ordered({k: v for k, v in e.items() if k != "decided_by"}, decided_by=f"pass2-{run_id}")
               for e in kept if e["confidence"] == "high"]
    pending = [_ordered({k: v for k, v in e.items() if k != "decided_by"}, id=f"{run_id}-{n}",
                        proposed_by=f"pass2-{run_id}")
               for n, e in enumerate((e for e in kept if e["confidence"] != "high"), 1)]
    append_entries(cfg.merges_path, applied)
    append_entries(review_path(cfg), pending)
    return applied, pending


def review(cfg: Config, out: TextIO) -> int:
    pending = read_entries(review_path(cfg))
    out.write(f"Pending: {len(pending)}\n")
    for e in pending:
        out.write(f"  {e.get('id')}  {verb(e)}  {describe(e)}  ({e.get('confidence')})\n"
                  f"      {e.get('reason') or ''}  [{_names(e.get('evidence'), ', ')}]\n")
    return 0


def _pick(cfg: Config, ids: Sequence[str], out: TextIO) -> Tuple[List[Dict], List[int], List[str]]:
    pending = read_entries(review_path(cfg))
    at = {e.get("id"): i for i, e in enumerate(pending)}
    unknown = [i for i in ids if i not in at]
    if unknown:
        alert(f"Not in the pending list: {', '.join(unknown)}", out)
    chosen = [i for i in dict.fromkeys(ids) if i in at]
    return pending, [at[i] for i in chosen], unknown


def accept(cfg: Config, ids: Sequence[str], out: TextIO) -> int:
    """Each chosen entry is checked again against the decisions as they stand now, then moves
    into concepts_merges.yaml with `decided_by: owner`. One that no longer passes stays pending."""
    pending, picked, unknown = _pick(cfg, ids, out)
    vocabulary = _load_yaml(cfg.index_dir / INDEX_NAME) or []
    moved: List[int] = []
    for i in picked:
        entry = accepted(pending[i])
        decided = read_entries(cfg.merges_path)
        if _ordered(entry) in decided:
            # An earlier accept wrote it and stopped before taking it off the pending list: finish that one.
            moved.append(i)
            say(f"Accepted {pending[i].get('id')}: {describe(entry)} (already in the merges file)", out)
            continue
        result = check([entry], vocabulary, decided, read_entries(rejected_path(cfg)))
        if result.dropped:
            alert(f"Kept pending {pending[i].get('id')}: {result.dropped[0][1]}", out)
            continue
        append_entries(cfg.merges_path, [_ordered(entry)])
        moved.append(i)
        say(f"Accepted {pending[i].get('id')}: {describe(entry)}", out)
    remove_entries(review_path(cfg), moved)
    return 1 if unknown or len(moved) < len(picked) else 0


def _unstamped(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in entry.items() if k != "rejected_at"}


def reject(cfg: Config, ids: Sequence[str], out: TextIO) -> int:
    """Each chosen entry moves into merges_rejected.yaml with the time it was rejected."""
    pending, picked, unknown = _pick(cfg, ids, out)
    # An earlier reject that wrote the rejected file and stopped before taking the entry off the pending list
    # is finished here, without writing it twice; the stamp differs between runs, so it is left out of the match.
    done = [_unstamped(e) for e in read_entries(rejected_path(cfg))]
    fresh = [i for i in picked if _unstamped(pending[i]) not in done]
    append_entries(rejected_path(cfg), [{**pending[i], "rejected_at": utc_iso()} for i in fresh])
    remove_entries(review_path(cfg), picked)
    for i in picked:
        again = "" if i in fresh else " (already in the rejected file)"
        say(f"Rejected {pending[i].get('id')}: {describe(pending[i])}{again}", out)
    return 1 if unknown else 0


def revert(cfg: Config, run_id: str, out: TextIO) -> int:
    """Every entry the run added to concepts_merges.yaml, and its entries still pending in merges_review.yaml,
    move to merges_reverted.yaml."""
    by = f"pass2-{run_id}"
    entries = read_entries(cfg.merges_path)
    mine = [i for i, e in enumerate(entries) if e.get("decided_by") == by]
    pending = read_entries(review_path(cfg))
    waiting = [i for i, e in enumerate(pending) if e.get("proposed_by") == by]
    if not mine and not waiting:
        alert(f"No entry in concepts_merges.yaml or merges_review.yaml comes from run {run_id}", out)
        return 1
    # Kept first, removed after, so an interruption never loses an entry.
    stamp = utc_iso()
    append_entries(reverted_path(cfg), [{**entries[i], "reverted_at": stamp} for i in mine]
                   + [{**pending[i], "reverted_at": stamp} for i in waiting])
    remove_entries(cfg.merges_path, mine)
    remove_entries(review_path(cfg), waiting)
    say(f"Reverted run {run_id}: {len(mine)} from concepts_merges.yaml, {len(waiting)} from "
        "merges_review.yaml, all kept in merges_reverted.yaml; the next render applies it", out)
    return 0
