"""`zotwise ingest adopt`: chosen experiment runs become
production extractions without running the model again.

Every pair is checked before anything is written; one refusal adopts nothing. An adopted run's JSON is
copied byte for byte to out/<version>/<key>.json (never over an existing file), then an ok `extractions`
row and a run log line with outcome `adopted` are written from the run's manifest line. No render here:
the next ingest or `zotwise all` renders.
"""

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, TextIO, Tuple, cast

from ..console import alert, say
from ..config import Config
from ..experiment.plan import PlanError, candidate, check_name, read_manifest, skill_hash
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from ..render.errors import RenderError
from ..render.zotero_meta import load_snapshot
from . import api_route
from . import state as st
from .extract import OK, utc_iso, utc_stamp
from .queue import read_record
from .report import append_log
from .skill import SKILL_DIR, SkillError, skill_version

ADOPTED = "adopted"


class AdoptError(ValueError):
    """The command cannot run as given: a bad pair, an unknown experiment or arm, no inventory."""


@dataclass(frozen=True)
class Pick:
    """One KEY=REPEAT pair, with the run's JSON and its manifest line once found."""

    key: str
    repeat: int
    source: Path
    line: Optional[Dict[str, Any]]


def parse_pairs(pairs: Sequence[str]) -> List[Tuple[str, int]]:
    """KEY=REPEAT strings, in the order given.

    Raises:
        AdoptError: A pair without '=', a repeat that is not a positive integer, or a key named twice.
    """
    out: List[Tuple[str, int]] = []
    for pair in pairs:
        key, sep, rep = pair.partition("=")
        if not sep or not key or not rep.isdigit() or int(rep) < 1:
            raise AdoptError(f"{pair!r}: expected KEY=REPEAT, the repeat a whole number from 1")
        out.append((key, int(rep)))
    keys = [k for k, _ in out]
    twice = sorted({k for k in keys if keys.count(k) > 1})
    if twice:
        raise AdoptError(f"named more than once: {', '.join(twice)}; a paper adopts one run")
    return out


def _latest_lines(root: Path, arm: str) -> Dict[Tuple[str, int], Dict[str, Any]]:
    """The last manifest line per (key, repeat) in this arm: a run that failed and was run again is
    judged by its latest outcome, as the experiment report counts it."""
    latest: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for row in read_manifest(root):
        if row.get("arm") == arm:
            # Every manifest line carries item_key (str) and repeat (int); .get only types them as optional.
            latest[cast(Tuple[str, int], (row.get("item_key"), row.get("repeat")))] = row
    return latest


def refusal(pick: Pick, version: str, pinned_hash: str, out_dir: Path, snapshot: Dict[str, Any],
            in_batch: AbstractSet[str] = frozenset()) -> Optional[str]:
    """Why this pick cannot be adopted, or None. The checks run in a fixed order and the first that fails is named.
    `in_batch`: papers in an open ingest Batch API batch, whose reply would later be stored as their extraction."""
    if pick.key in in_batch:
        return "in an open ingest Batch API batch; adopt it once that batch is collected"
    line = pick.line
    if line is None:
        return "no manifest line for this run"
    if line.get("outcome") != OK:
        return f"the run's outcome was {line.get('outcome')}, not ok"
    if line.get("skill_version") != version:
        return f"the run is at skill {line.get('skill_version')}, production is pinned at {version}"
    if line.get("skill_hash") != pinned_hash:
        return f"the run's skill hash {str(line.get('skill_hash'))[:8]} differs from the pinned copy's {pinned_hash[:8]}"
    if (out_dir / f"{pick.key}.json").exists():
        return f"a current-version JSON already exists: {out_dir.name}/{pick.key}.json"
    item = snapshot.get(pick.key)
    if item is None:
        return "not in the current inventory"
    c = candidate(item)
    if c is None or not c.sha256_zotero:
        return "no single PDF with a hash in the current inventory"
    if c.sha256_zotero != line.get("sha256_zotero"):
        return (f"the PDF changed since the run: inventory {c.sha256_zotero[:8]}, "
                f"run {str(line.get('sha256_zotero'))[:8]}")
    # Not one of the adoption rules, but nothing can be copied without it; an ok run always left one.
    if read_record(pick.source) is None:
        return f"the run's JSON is missing or does not parse: {pick.source.name}"
    return None


def _extracted_at(pick: Pick) -> Optional[str]:
    """The manifest has no extracted_at; the JSON carries the runner-supplied one (skill 0.6.0 onward)."""
    source = (read_record(pick.source) or {}).get("source")
    value = source.get("extracted_at") if isinstance(source, dict) else None
    return value if isinstance(value, str) else None


def _adopt_one(conn, cfg: Config, pick: Pick, version: str, run_id: str, origin: str,
               out: Optional[TextIO] = None, committed: Optional[List[str]] = None) -> Path:
    """Copy one run's JSON into the corpus and record it. `committed` collects the key once the row is
    committed, so a caller that sees an error afterwards knows whether the pair was kept."""
    line = pick.line or {}
    dest = cfg.out_dir / version / f"{pick.key}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # "xb": byte for byte, and never over a file that appeared since the check. A failure here made nothing.
    with dest.open("xb") as fh:
        fh.write(pick.source.read_bytes())
    try:
        extracted_at = _extracted_at(pick)
        reason = f"adopted from {origin}/{pick.source.name}"
        st.record_extraction(conn, {
            "run_id": run_id, "item_key": pick.key, "skill_version": version, "json_path": str(dest),
            "model_requested": line.get("model_requested"), "effort": line.get("effort"),
            "models_served": line.get("models_served") or [], "model_mismatch": 0,
            "sha256_zotero": line.get("sha256_zotero"), "sha256_read": line.get("sha256_read"),
            "extracted_at": extracted_at, "outcome": OK, "reason": reason}, commit=False)
        # Committed before the log line, as ingest records a paper: a failed commit then leaves no `adopted` line
        # for a paper with no row and no JSON.
        conn.commit()
        if committed is not None:
            committed.append(pick.key)
    except BaseException:
        # The copy above made this file (it never overwrites), so removing it cannot lose anyone else's JSON; left
        # in place, it would be a current-version JSON with no extractions row behind it.
        conn.rollback()
        dest.unlink(missing_ok=True)
        raise
    try:
        append_log(cfg.data_dir / "run_log.jsonl", {
            "type": "paper", "ts": utc_iso(), "run_id": run_id, "skill_version": version,
            "model_requested": line.get("model_requested"), "effort": line.get("effort"), "item_key": pick.key,
            "outcome": ADOPTED, "reason": reason, "served": line.get("models_served") or [],
            "sha256_zotero": line.get("sha256_zotero"), "sha256_read": line.get("sha256_read"),
            "extracted_at": extracted_at, "json_path": str(dest), "pages": line.get("pages"),
            "experiment_run_id": line.get("run_id")})
    except OSError as exc:
        # The row and the JSON are the record and are kept; only the weekly note's line for this paper is missing.
        alert(f"adopted {pick.key}={pick.repeat}, but its run log line was not written: {exc}", out)
    return dest


def run_adopt(cfg: Config, experiment: str, arm: str, pairs: Sequence[str], out: Optional[TextIO] = None) -> int:
    """0 when every pair was adopted; 1 when the command or any pair was refused (nothing adopted)."""
    out = out or sys.stdout
    try:
        check_name(experiment)
        wanted = parse_pairs(pairs)
        version = skill_version()
        root = cfg.data_dir / "experiments" / experiment
        if not (root / arm).is_dir():
            raise AdoptError(f"no arm {arm!r} in experiment {experiment!r} ({root / arm} missing)")
        snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
    except (AdoptError, PlanError, RenderError, SkillError) as exc:
        alert(f"{exc}; nothing adopted", out)
        return 1
    pinned_hash = skill_hash(SKILL_DIR)
    out_dir = cfg.out_dir / version
    run_id = utc_stamp()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with locks(cfg.data_dir, (LIBRARY,), f"ingest adopt {run_id}", lambda m: say(m, out)):
            # Checked under the lock, so no ingest can write a current-version JSON between check and copy.
            latest = _latest_lines(root, arm)
            picks = [Pick(k, n, root / arm / f"{k}.{n}.json", latest.get((k, n))) for k, n in wanted]
            in_batch = api_route.open_keys(cfg.data_dir)
            refused = [(p, why) for p in picks
                       if (why := refusal(p, version, pinned_hash, out_dir, snapshot, in_batch)) is not None]
            if refused:
                for p, why in refused:
                    alert(f"refused {p.key}={p.repeat}: {why}", out)
                alert(f"Nothing adopted ({len(refused)} of {len(picks)} refused).", out)
                return 1
            conn = st.connect(cfg.data_dir / "state.sqlite")
            done = 0
            committed: List[str] = []
            try:
                for p in picks:
                    try:
                        dest = _adopt_one(conn, cfg, p, version, run_id, f"{experiment}/{arm}", out, committed)
                    except BaseException:
                        # The pairs before this one stay adopted (each has its JSON and row, and a log line
                        # unless writing it failed). This pair is kept when the error came after its commit.
                        kept = p.key in committed
                        alert(f"Stopped at {p.key}={p.repeat}: {done + kept} of {len(picks)} pairs adopted; "
                              + ("its JSON and row were kept (the error came before its run log line)" if kept
                                 else "nothing of that pair was kept") + ".", out)
                        raise
                    done += 1
                    say(f"adopted {p.key}={p.repeat} -> {dest.parent.name}/{dest.name}", out)
            finally:
                conn.close()
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    say(f"Adopted {len(picks)} at skill {version}; they render on the next ingest or `zotwise all`.", out)
    return 0
