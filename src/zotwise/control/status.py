"""One status snapshot for the app and a chat: locks, control jobs, the last runs, usage, the corpus, holds,
schedules and the latest notes.

Every section is computed by its own function from the stores and the existing readers, never by parsing a
command's printed output, and each runs on its own: a section that fails reports its error and the others still
fill. Nothing here writes, locks or reaches past localhost.
"""

import json
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import Config
from ..launch_agents import (AGENTS as LAUNCH_AGENTS, NIGHTLY, agent_path, configured_when, installed_daily,
                             installed_when, nightly_state)
from ..lock import DISCOVERY, LIBRARY, held_by, legacy_holder, lock_path
from ..usage import local, window
from ..usage_caps import TASKS, caps_for
from .. import auto_log
from ..waiting import (WEEKLY_FIX, WEEKLY_START, discovery_run_live, log_wait, stopped_by_signal, waiting_runs,
                       weekly_block, weekly_log_tail)
from . import records, results, versions      # at import: the commit this process loaded is read when it starts
from .describe import for_sections
from .history import runs_history

__all__ = ["SECTIONS", "STATUS_SCHEMA", "holds", "snapshot"]

# Raised whenever a key is renamed or its meaning changes, so an app built for the older keys says it needs a
# newer zotwise instead of reading a renamed number as missing. 2: the discovery and usage keys renamed.
STATUS_SCHEMA = 2

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _iso(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes") if ts else None


def _mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def locks(cfg: Config) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for domain in (LIBRARY, DISCOVERY):
        path = lock_path(cfg.data_dir, domain)
        holder = held_by(path)
        out[domain] = None if holder is None else {"holder": holder, "since": _iso(_mtime(path))}
    out["legacy"] = legacy_holder(cfg.data_dir)
    return out


def jobs(cfg: Config) -> List[Dict[str, Any]]:
    # describe() works out the state once; filtering on `running` first would ask `ps` twice per live job, on
    # every 30-second refresh of the app.
    described = (j.describe() for j in records.list_jobs(cfg.data_dir, 50))
    return [d for d in described if d["state"] == "running"]


def _block(lines: List[str], start_marker: str) -> List[str]:
    """The lines of the last block that begins with `start_marker` (a script log appends one block per run)."""
    starts = [i for i, line in enumerate(lines) if start_marker in line]
    return lines[starts[-1]:] if starts else []


def _fields(block: List[str]) -> Dict[str, str]:
    """`2026-12-01 18:31:34 end: completed` lines as {"end": "completed", ...}; the last of each key wins."""
    out: Dict[str, str] = {}
    for line in block:
        head, _, value = line.partition(": ")
        parts = head.split(" ", 2)
        if len(parts) == 3 and value:
            out[parts[2]] = value
            out[f"{parts[2]}_at"] = f"{parts[0]} {parts[1]}"
    return out


def _tail(path: Path, n: int = 400) -> List[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


# How a weekly block with no end line whose process is gone reads, wherever it is shown.
NO_END_LINE = "stopped (no end line)"


def last_runs(cfg: Config) -> Dict[str, Any]:
    weekly_lines = weekly_log_tail(cfg.data_dir)
    weekly = _fields(_block(weekly_lines, WEEKLY_START))
    block = weekly_block(weekly_lines, time.time()) if weekly else None
    state = block["state"] if block else None
    auto = _tail(cfg.data_dir / "auto_run.log")
    auto_block = next((b for b in reversed(auto_log.blocks(auto)) if b.started), None)
    sunday = _sunday_run(cfg)
    named = _weekly_note(cfg, weekly)
    # A note the log names but that is no longer on disk (moved or deleted by hand) is not given as the run's
    # note: the app's open button and a chat would point at a file that is gone.
    note = named if named and Path(named).is_file() else None
    weekly_result = results.weekly_result(state, block["end"] if block else weekly.get("end"),
                                          _block(weekly_lines, WEEKLY_START))
    auto_result = results.auto_result(auto_block.lines if auto_block else [], auto_live(cfg, auto_block))
    if sunday is not None:
        results.with_result(sunday, results.discovery_result(
            sunday["parts"], discovery_run_live(cfg.data_dir, sunday["run_id"], time.time())))
        # The feeds that failed in a partial run: the screens show its why in amber, as a run that needs a look.
        from ..discovery.outcome import failed_feeds
        sunday["feeds_partial"] = failed_feeds(sunday["outcome"]) if sunday["outcome"].startswith("partial: ") \
            else []
    return {
        # A block with no end line is running only while the process its start line names lives; once that is
        # gone (a restart or logout killed it) it reads stopped, with its last line's time and the way to run again.
        "weekly": {"started": weekly.get("start_at"), "ended": weekly.get("end_at"),
                   "outcome": NO_END_LINE if state == "stopped" else weekly.get("end"),
                   "state": state, "pid": block["pid"] if block else None,
                   "last_line_at": block["last_line_at"] if block else None,
                   # A run stopped by a signal (an unload, a logout, a stop from the app) wrote its end line, but
                   # nothing resumes it either.
                   "fix": WEEKLY_FIX if state == "stopped" or stopped_by_signal(weekly.get("end")) else None,
                   "note": note, "note_gone": bool(named) and note is None,
                   "log": str(cfg.data_dir / "weekly_run.log"),
                   "result": weekly_result[0], "result_why": weekly_result[1]}
        if weekly else None,
        "sunday": sunday,
        "auto_run": {"started": auto_block.lines[0][:19] if auto_block else None,
                     "first": auto_block.lines[0][20:] if auto_block else None,
                     "last": auto_block.lines[-1] if auto_block else auto[-1], "log": str(cfg.data_dir / "auto_run.log"),
                     "result": auto_result[0], "result_why": auto_result[1]}
        if auto else None,
        # A scheduled run waiting for usage holds no lock: read from its log's waiting line, so no screen calls it
        # idle.
        "waiting": waiting_runs(cfg.data_dir, Path(sunday["log"]) if sunday else None, time.time()),
    }


def auto_live(cfg: Config, block: Optional[auto_log.Block]) -> bool:
    """Whether an auto run block with no end line is still going. A backlog run's lines name its process, which
    decides. auto_run.sh records none: its run is going while it waits for usage (its waiting line names a live
    process) or while the zotwise command it runs holds a lock under that command's name (`ingest run <id>`,
    `summaries ...`)."""
    if block is None:
        return False
    if block.pid is not None:
        return block.live
    if log_wait(block.lines, time.time()) is not None:
        return True
    command = block.lines[0][20:].partition("start: ")[2].split(" ", 1)[0]
    if not command:
        return False
    for domain in (LIBRARY, DISCOVERY):
        holder = held_by(lock_path(cfg.data_dir, domain)) or ""
        name = holder.split(" ", 2)[2] if holder.startswith("pid ") and holder.count(" ") >= 2 else holder
        if name.split(" ", 1)[0] == command:
            return True
    return False


def _weekly_note(cfg: Config, fields: Dict[str, str]) -> Optional[str]:
    """The note the last weekly run's own block names (the script logs it absolute), or None when that run wrote
    none (yet)."""
    note = fields.get("note")
    if not note:
        return None
    path = Path(note)
    return str(path if path.is_absolute() else cfg.vault_root / path)


def _sunday_run(cfg: Config) -> Optional[Dict[str, Any]]:
    """The newest real discovery run: its outcome in parts (the row's outcome is the feeds' alone), its own note
    and its run log."""
    from ..discovery.outcome import run_outcome
    from ..discovery.status import fetching_run
    from ..discovery.store import open_store_readonly, store_path
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        return None
    try:
        # A run writes its `runs` row as it starts; the discovery lock's holder names a run in the moment before
        # that (or one an older zotwise started, which wrote its row when the feeds ended), as discovery status reads.
        fetching = fetching_run(conn, cfg.data_dir)
        row = conn.execute("SELECT run_id, start, outcome, counts FROM runs WHERE kind = 'run' "
                           "ORDER BY start DESC LIMIT 1").fetchone()
        counts = json.loads(row["counts"] or "{}") if row is not None else {}
        triaged = None
        if row is not None and not isinstance(counts.get("triage"), dict):
            # No triage record yet: still triaging, or stopped before it could write one; its verdicts so far.
            try:
                triaged = int(conn.execute("SELECT COUNT(DISTINCT cand_id) FROM triage WHERE run_id = ?",
                                           (row["run_id"],)).fetchone()[0])
            except sqlite3.OperationalError:     # a store from before the triage tables
                triaged = None
    finally:
        conn.close()
    if fetching is not None:
        run_id = fetching[0]
        started = datetime.strptime(run_id[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).isoformat()
        return {"run_id": run_id, "started": started, "started_local": _local_iso(started), "outcome": "",
                "parts": run_outcome(None, {}), "counts": {}, "note": None,
                "log": str(cfg.data_dir / "logs" / "runs" / f"{run_id}.log")}
    if row is None:
        return None
    log = cfg.data_dir / "logs" / "runs" / f"{row['run_id']}.log"
    # "not finished" only while the run holds its lock or waits for usage (holding none); after that, stopped.
    parts = run_outcome(row["outcome"] or "", counts, triaged,
                        live=discovery_run_live(cfg.data_dir, row["run_id"], time.time()))
    note = parts["note"]
    return {"run_id": row["run_id"], "started": row["start"], "started_local": _local_iso(row["start"]),
            "outcome": row["outcome"] or "", "parts": parts, "counts": counts,
            "note": str(cfg.vault_root / note) if note else None,
            "log": str(log)}


def _local_iso(text: Optional[str]) -> Optional[str]:
    """A stored UTC ISO time in local time, to the minute, like every other time on the status."""
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).astimezone().isoformat(timespec="minutes")
    except ValueError:
        return text


def _usage_event(cfg: Config) -> Tuple[Optional[Path], Optional[Dict[str, Any]], Optional[str]]:
    """(log, its last rate-limit event, "production" or "experiment"), or (None, None, None), by the rule every
    cap check uses (usage.newest_reading), so the status never shows a reading the caps do not act on."""
    from ..usage import newest_reading
    return newest_reading(cfg.data_dir)


def _log_source(cfg: Config, log: Path, kind: Optional[str]) -> str:
    """What wrote the log, in a word: "map" for data/logs/map/..., "extraction" for a paper's session log under a
    skill version's folder, "experiment" for one under experiments/."""
    if kind == "experiment":
        return "experiment"
    try:
        parts = log.relative_to(cfg.data_dir).parts
    except ValueError:
        return "session"
    if len(parts) > 2 and parts[0] == "logs":
        name = parts[1]
        return "extraction" if name[:1].isdigit() else name
    return parts[0] if len(parts) > 1 else "session"


def _reset_passed(info: Optional[Dict[str, Any]], name: str, now: float) -> bool:
    """The reading had this window, and its reset time has passed since: a new window, not a missing reading."""
    raw = ((info or {}).get("unifiedWindows") or {}).get(name)
    at = raw.get("resetsAt") if isinstance(raw, dict) else None
    return isinstance(at, (int, float)) and not isinstance(at, bool) and at <= now


def usage(cfg: Config) -> Dict[str, Any]:
    now = time.time()
    log, info, kind = _usage_event(cfg)
    names = {"five_hour": "five_hour", "weekly": "seven_day"}
    windows = {k: window(info, raw, now) for k, raw in names.items()}
    live = {k: bool(w["resets"]) for k, w in windows.items()}
    state = "none" if info is None else "current" if any(live.values()) else "stale"
    caps = {}
    over: Dict[str, List[str]] = {}
    for task in TASKS:
        c = caps_for(cfg, task)
        caps[task] = {"five_hour_max": c.five_hour_max, "five_hour_source": c.five_hour_source,
                      "weekly_max": c.weekly_max, "weekly_source": c.weekly_source,
                      "max_wait_hours": c.max_wait_hours, "max_wait_source": c.max_wait_source}
        # At or over a cap, no new session of this task starts (usage.decide); only a live window counts.
        over[task] = [k for k, cap in (("five_hour", c.five_hour_max), ("weekly", c.weekly_max))
                      if live[k] and windows[k]["pct"] >= cap]
    resets = (info or {}).get("resetsAt")
    rejected = (info or {}).get("status") == "rejected" and (not isinstance(resets, (int, float)) or resets > now)
    written = _mtime(log) if log is not None else None
    return {"state": state, "status": str((info or {}).get("status") or "none"), "rejected": bool(rejected),
            "rejected_until": local(int(resets)) if rejected and isinstance(resets, (int, float)) else None,
            "from_log": None if log is None else {
                "path": str(log), "kind": kind, "source": _log_source(cfg, log, kind), "written": _iso(written),
                "age_hours": None if written is None else round((now - written) / 3600, 2)},
            **{k: {"pct": w["pct"] if live[k] else None, "resets": local(w["resets"]) if live[k] else None,
                   "reset_since_reading": _reset_passed(info, names[k], now)}
               for k, w in windows.items()},
            "caps": caps, "over": over}


def _state(cfg: Config) -> Optional[Dict[str, Any]]:
    from ..ingest import state as st
    from ..ingest.queue import extracted_keys
    from ..ingest.skill import skill_version
    conn = st.open_readonly(cfg.data_dir / "state.sqlite")
    if conn is None:
        return None
    try:
        version = skill_version()
        done = extracted_keys(cfg.out_dir, version, st.verified_keys(conn, version))
        s = st.status(conn, version, done)
        latest = _latest_kept(conn)
    finally:
        conn.close()
    s["extracted_keys"] = done
    s["other_model"] = sorted(k for k, r in latest.items() if cfg.model and r["model_requested"]
                              and r["model_requested"] != cfg.model)
    s["latest_extraction_model"] = {k: r["model_requested"] for k, r in latest.items()}
    return s


def _latest_kept(conn: sqlite3.Connection) -> Dict[str, sqlite3.Row]:
    """The newest extraction row per paper whose JSON is still the paper's: a rerun that ended in a model mismatch
    moved its JSON to _invalid/ and kept the earlier one, so that rerun's model is not the paper's model."""
    try:
        rows = conn.execute("""SELECT * FROM extractions WHERE id IN (
                                   SELECT MAX(id) FROM extractions WHERE outcome IN ('ok', 'model_mismatch')
                                   AND COALESCE(json_path, '') NOT LIKE '%/_invalid/%' GROUP BY item_key)""")
        return {r["item_key"]: r for r in rows}
    except sqlite3.OperationalError:    # a state database from before the extractions table
        return {}


def _age_hours(path: Path) -> Optional[float]:
    at = _mtime(path)
    return None if at is None else round((time.time() - at) / 3600, 2)


def _per_model(latest: Dict[str, Any], extracted: set) -> Dict[str, int]:
    """Extracted papers per requested model of the newest kept extraction, most first. A paper whose extraction was
    never recorded has no model to count under."""
    counts = Counter(m for k, m in latest.items() if m and k in extracted)
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def _refused_elsewhere(latest: Dict[str, Any], refused: List[Dict[str, Any]], model: Optional[str]) -> int:
    """Extracted papers that a model other than the one that extracted them refused, the configured model's own
    extractions left out. The fallback list plays no part: a former main model can be on it, and would then count
    most of the library."""
    return len({r["item_key"] for r in refused if r["extracted"] and latest.get(r["item_key"])
                and latest[r["item_key"]] not in (model, r["model"])})


def corpus(cfg: Config) -> Dict[str, Any]:
    s = _state(cfg) or {}
    # One definition of extracted, the ingest's (a valid JSON from a kept extraction, or a valid one at another
    # skill version), for the count and for every hold filter alike. Without a state database there is no kept
    # extraction to tell apart, so every JSON on disk counts.
    if "extracted_keys" in s:
        extracted = set(s["extracted_keys"])
    else:
        from ..render.corpus import newest_per_key
        extracted = {p.stem for p in newest_per_key(cfg.out_dir)}
    kinds = {"failures": {r["item_key"] for r in s.get("held", [])},
             "refusals": {k for k, _ in s.get("refusal_held", [])},
             "wrong_pdf": {r["item_key"] for r in s.get("wrong_pdf", [])} - extracted,
             "shared_pdf": set(s.get("shared_pdf", [])) - extracted}
    held = set().union(*kinds.values())
    refused = s.get("refused", [])
    ever = {r["item_key"] for r in refused}
    since = {r["item_key"] for r in refused if r["extracted"]}
    other = set(s.get("other_model", []))
    latest = s.get("latest_extraction_model", {})
    return {"papers": {"extracted": len(extracted), "waiting": _waiting(cfg, extracted, held),
                       "on_hold": len(held), "on_hold_by_kind": {k: len(v) for k, v in kinds.items()},
                       "refused_waiting": len(ever - since), "refused_then_extracted": len(since),
                       "ever_refused": len(ever),
                       "extracted_with_other_model": len(other), "configured_model": cfg.model,
                       "extracted_with_other_model_and_refused_before": len(other & ever),
                       "extracted_by_model": _per_model(latest, extracted),
                       "refused_then_extracted_elsewhere": _refused_elsewhere(latest, refused, cfg.model),
                       "refusal_fallback": [m for m, _ in cfg.extract_refusal_models],
                       "inventory_age_hours": _age_hours(cfg.zotero_out_dir / "inventory.json"),
                       "inventory_version": _inventory_version(cfg),
                       "weekly_max_papers": cfg.weekly_run.max_papers,
                       "state_age_hours": _age_hours(cfg.data_dir / "state.sqlite")},
            "database": {"path": str(cfg.data_dir / "corpus.sqlite"),
                         "built": _iso(_mtime(cfg.data_dir / "corpus.sqlite"))},
            "render": _last_render(cfg)}


def _inventory_version(cfg: Config) -> Optional[int]:
    """The Zotero library version the snapshot was taken at, read as `zotero inventory --if-changed` reads it, so
    the app's "is the snapshot current" and the check that retakes it agree."""
    from ..zotero.command import _snapshot_version
    return _snapshot_version(cfg.zotero_out_dir / "inventory.json")


def _waiting(cfg: Config, extracted: set, held: set) -> Optional[int]:
    """The papers the next ingest would queue, decided by the queue's own rule on the last saved inventory (item
    types or the extract tag, one stored PDF, no shared PDF, not extracted at any skill version, not held), within
    scope_collections. It is only as fresh as that inventory, which every ingest and `zotero inventory` rewrite."""
    from ..ingest import state as st
    from ..ingest.collections import CollectionError, in_scope, resolve
    from ..ingest.queue import decide, extracted_elsewhere, shared_hashes
    from ..ingest.skill import skill_version
    try:
        inventory = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
        items = inventory["items"]
    except (OSError, ValueError, KeyError):
        return None
    version = skill_version()
    conn = st.open_readonly(cfg.data_dir / "state.sqlite")
    try:
        verified = st.verified_keys(conn, version) if conn is not None else set()
        wrong = st.wrong_pdf_holds(conn) if conn is not None else {}
    finally:
        if conn is not None:
            conn.close()
    shared, elsewhere = shared_hashes(items), extracted_elsewhere(cfg.out_dir, version)
    out_dir = cfg.out_dir / version
    keys: Optional[set] = None
    if cfg.scope_collections:
        try:
            keys = set(resolve(cfg.scope_collections, inventory.get("collections", [])))
        except CollectionError:
            keys = None
    waiting = 0
    for item in items:
        if keys is not None and not in_scope(item, keys):
            continue
        if decide(item, shared, held, out_dir, verified, cfg.item_types, cfg.extract_tag, elsewhere,
                  wrong).reason is None:
            waiting += 1
    return waiting


def _last_render(cfg: Config) -> Dict[str, Optional[str]]:
    """The last render that succeeded in the configured vault, as every render step records it."""
    from ..render.last_render import read
    got = read(cfg.data_dir) or {}
    at = got.get("at")
    return {"last": datetime.fromisoformat(at).astimezone().isoformat(timespec="minutes") if at else None,
            "by": got.get("by")}


def concepts(cfg: Config) -> Dict[str, Any]:
    from ..equations.due import plan
    from ..summaries.run import SummaryOptions, _plan
    summaries = _plan(cfg, SummaryOptions())
    equations = plan(cfg, cfg.equations_model)
    from ..consolidate.store import read_entries, review_path
    return {"summaries_due": len(summaries[2]), "summaries_refused": len(summaries[4]) + len(summaries[5]),
            "equations_due": len(equations.due), "null_equations": len(equations.nulls),
            "equations_stored": len(equations.stored),
            "equations_no_page_or_pdf": len(equations.no_page) + len(equations.no_pdf),
            "merges_pending": len(read_entries(review_path(cfg)))}


def concept_map(cfg: Config) -> Dict[str, Any]:
    """The concept map's counts, from the map file alone, and the regroup proposal's text when one waits."""
    from ..conceptmap.status import counts
    out = counts(cfg)
    if out.get("proposal"):
        out["proposal_text"] = cfg.map_proposal_path.read_text(encoding="utf-8")
    return out


def discovery(cfg: Config) -> Dict[str, Any]:
    """Discovery's counts, each from the reader `discovery status` uses, so the two screens agree: the weekly
    triage queue itself (queue.due_now), the papers held out of weekly triage and the explore run they belong to,
    explore-only and backlog-only papers on their own lines, every "above the bar" under the bar in use."""
    from ..discovery import queue
    from ..discovery.adds.command import TICKED_LEFT
    from ..discovery.store import open_store_readonly, state_value, store_path
    conn = open_store_readonly(store_path(cfg.data_dir))
    extra = {"reference_papers": _reference_papers(cfg), "add_collection": cfg.discovery_add_collection}
    if conn is None:
        return {"candidates": 0, "waiting_for_triage": None, "held_out_of_weekly": 0, "held_above_bar": 0,
                "held_explore_run": None, "explore_only": 0, "backlog_only": 0, "no_identifier": 0,
                "ticked_added": 0, "ticked_already": 0, "ticked_left": None, "explore_runs": [], "lookback_to_triage": 0,
                "backlog_to_triage": None,
                "store": {"total": 0, "weekly": 0, "backlog_only": 0, "lookback": 0, "slimmed": 0},
                "store_file_mb": None, "free_inside_mb": None, "collected_through": {}, **extra}
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
        # The cut set reads the whole store and the app polls this: worked out once for the three counts that
        # leave cut papers out. None (a store too old for a cut) lets each work it out, or fail, as it would alone.
        removal = queue.cut_removal(cfg, conn)
        gone = None if removal is None else set(removal.union(cfg.discovery_cuts))
        waiting = queue.due_now(cfg, conn, gone=gone)
        held = queue.held_out(cfg, conn)
        from ..discovery.cuts import no_identifier_ids
        try:
            bare = len(no_identifier_ids(conn))
        except sqlite3.OperationalError:     # a store older than the alerts tables
            bare = 0
        adds = dict(conn.execute("SELECT outcome, COUNT(*) FROM zotero_adds GROUP BY outcome").fetchall()) \
            if _count(conn, "SELECT COUNT(*) FROM sqlite_master WHERE name = 'zotero_adds'") else {}
        left = state_value(conn, TICKED_LEFT)
        ticked_left = int(left) if left is not None else None
        runs = _explore_runs(cfg, conn, removal)
        explore_only, backlog_only = queue.explore_only(conn, cfg, gone), queue.backlog_only(conn, cfg, gone)
        backlog = _backlog_to_triage(cfg, conn, removal)
        from ..discovery.store import slimmed
        seen = slimmed(conn)
        store = {"total": total, "weekly": _weekly_papers(conn, gone, seen), "backlog_only": backlog_only,
                 "lookback": held["held"], "slimmed": len(seen)}
        file_mb, free_mb = _file_sizes(conn)
        through = _collected_through(cfg, conn)
    finally:
        conn.close()
    # The look-back is the held papers' explore run: its own count of what its triage would take now.
    lookback = next((int(r["to_triage"]) for r in runs if r["name"] == held["explore_run"]), 0)
    return {"candidates": total, "waiting_for_triage": waiting, "held_out_of_weekly": held["held"],
            "held_above_bar": held["above_bar"], "held_explore_run": held["explore_run"],
            "explore_only": explore_only, "backlog_only": backlog_only, "no_identifier": bare,
            "ticked_added": int(adds.get("added", 0)), "ticked_already": int(adds.get("already", 0)),
            "ticked_left": ticked_left,
            "explore_runs": runs, "lookback_to_triage": lookback, "backlog_to_triage": backlog,
            "store": store, "store_file_mb": file_mb, "free_inside_mb": free_mb, "collected_through": through,
            **extra}


# A dated feed further behind the newest run than this has failed for a week of runs: the screens show it amber.
FEED_BEHIND_DAYS = 7


def _collected_through(cfg: Config, conn: Any) -> Dict[str, Dict[str, Any]]:
    """Each configured dated feed's collected-through day and how many days it is behind the day of the newest
    run that asked the feeds (a real run or a nightly collect; today before any). A feed that failed keeps its old
    day, so a feed far behind is one that keeps failing."""
    from ..discovery.collect import DATED_FEEDS, collected_through
    from ..discovery.outcome import feed_names
    row = conn.execute("SELECT MAX(start) FROM runs WHERE kind = 'run' OR (kind = 'dry_run' AND counts LIKE "
                       "'%\"collect\": true%')").fetchone()
    try:
        run_day = datetime.fromisoformat(row[0]).astimezone().date() if row and row[0] else date.today()
    except ValueError:
        run_day = date.today()
    out: Dict[str, Dict[str, Any]] = {}
    for feed in (f for f in DATED_FEEDS if f in cfg.discovery_feeds):
        day = collected_through(conn, feed)
        behind = (run_day - day).days if day else None
        out[feed] = {"name": feed_names([feed]), "day": day.isoformat() if day else None, "behind_days": behind,
                     "late": behind is not None and behind > FEED_BEHIND_DAYS}
    return out


def _backlog_to_triage(cfg: Config, conn: Any, removal: Any) -> Optional[int]:
    """Backlog and backfill papers waiting for their triage: the window queue those triages take from
    (windows.queue: a window's members, not in the library, not a seen record, not triaged, not failed twice, not
    in an open backlog batch, less what triage skips: the cuts that are on and pending Batch API batches), over
    every alert date and every month, under the bar in use, above it. Those piles are disjoint from the weekly
    queue (no weekly sighting) and from the look-back (whose papers have one). None when it cannot be told: no bar,
    no pinned triage skill, or a store from before a table it reads.

    The queue's own rows carry each paper's whole record and are read once per source; the app polls this, so the
    same tests are run here once, on ids alone (a test holds the two to the same answer)."""
    from ..discovery.backlog.windows import ALERTS, BACKFILL, OPEN, Window, _in_open_batches, members
    from ..discovery.bars import active_model
    from ..discovery.explore.triage import triage_skip
    from ..discovery.store import NOT_SLIMMED
    from ..discovery.triage.inputs import prompt_hash
    from ..discovery.triage.store import FAILS_TO_GIVE_UP
    from ..discovery.triage.subscription import TRIAGE_SKILL_DIR, skill_missing, skill_version
    from ..experiment.plan import skill_hash
    if skill_missing(TRIAGE_SKILL_DIR):
        return None
    try:
        bar = active_model(conn, cfg)
        if bar is None:
            return None
        phash = prompt_hash(skill_hash(TRIAGE_SKILL_DIR), skill_version(TRIAGE_SKILL_DIR))
        # A source no run has sighted a paper for has no members; asking anyway reads every sighting for nothing.
        sources = [ALERTS] + ([BACKFILL] if _count(conn, "SELECT COUNT(*) FROM runs WHERE kind = 'backfill'") else [])
        ids = set().union(*(members(conn, Window(0, "0001-01-01", "9999-12-31", OPEN, source=source))
                            for source in sources))
        ids -= triage_skip(cfg, conn, removal) | _in_open_batches(conn)
        rows = conn.execute(
            "SELECT c.cand_id FROM candidates c JOIN scores s USING (cand_id) "
            f"WHERE s.model_version = ? AND s.above_bar = 1 AND c.in_library = 0 AND {NOT_SLIMMED} "
            "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id) "
            "AND NOT EXISTS (SELECT 1 FROM triage_failures f WHERE f.cand_id = c.cand_id AND f.prompt_hash = ? "
            "AND f.fails >= ?)", (bar.model_version, phash, FAILS_TO_GIVE_UP)).fetchall()
        return len({int(r[0]) for r in rows} & ids)
    except sqlite3.OperationalError:
        return None


def _weekly_papers(conn: Any, gone: Optional[set], seen: set) -> int:
    """Store papers a weekly run saw: a weekly sighting (a run of a kind the weekly queue counts as weekly),
    outside the library, not held for the look-back and not a seen record (`seen`), less the cut papers (`gone`),
    as backlog_only leaves them out."""
    from ..discovery.lookback import held_ids
    from ..discovery.store import _NOT_WEEKLY_KINDS
    try:
        sighted = {int(r[0]) for r in conn.execute(
            "SELECT DISTINCT g.cand_id FROM sightings g LEFT JOIN runs r ON r.run_id = g.run_id "
            "WHERE COALESCE(r.kind, '') NOT IN " + _NOT_WEEKLY_KINDS)}
        library = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")}
    except sqlite3.OperationalError:
        return 0        # a store from before the sightings or runs tables
    return len(sighted - library - held_ids(conn) - seen - set(gone or ()))


def _file_sizes(conn: Any) -> Tuple[Optional[float], Optional[float]]:
    """The store file's size and the space freed inside it (what a compact gives back), in MB, from SQLite's own
    page counts on the read-only connection: no file is stat'ed or opened to write."""
    try:
        pages, free, size = (int(conn.execute(f"PRAGMA {p}").fetchone()[0])
                             for p in ("page_count", "freelist_count", "page_size"))
    except sqlite3.OperationalError:
        return None, None
    return round(pages * size / 1e6, 1), round(free * size / 1e6, 1)


def _explore_runs(cfg: Config, conn: Any, removal: Any = None) -> List[Dict[str, Any]]:
    """Each explore run's counts and note (vault-absolute, for the app's open button). `removal`: the cut set the
    section already worked out, so the runs do not work it out again."""
    from ..discovery.bars import active_model
    from ..discovery.explore.report import runs_summary
    from ..discovery.explore.tables import has_tables
    if not has_tables(conn):
        return []
    bar = active_model(conn, cfg)
    runs = runs_summary(cfg, conn, bar.model_version if bar else None, removal)
    for r in runs:
        r["note"] = str(cfg.vault_root / str(r["note"])) if r["note"] else None
    return runs


def _count(conn: Any, sql: str) -> int:
    """One count; 0 on a store older than the table it reads (a read-only open does not migrate)."""
    try:
        return int(conn.execute(sql).fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def _reference_papers(cfg: Config) -> Optional[int]:
    """Library papers in the Reference collections, from the last Zotero snapshot; None when none are named or the
    snapshot cannot say."""
    if not cfg.discovery_reference_collections:
        return None
    from ..discovery.reference import CollectionError, reference_keys
    try:
        inv = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
        return len(reference_keys(cfg.discovery_reference_collections, list(inv.get("collections") or []),
                                  list(inv.get("items") or [])))
    except (OSError, ValueError, AttributeError, CollectionError):
        return None


def merges(cfg: Config) -> Dict[str, Any]:
    """The pending merge proposals (each id is what accept and reject take) and the consolidate runs whose
    applied merges a revert can take back out, newest first."""
    from ..consolidate.apply import describe as what
    from ..consolidate.checks import verb
    from ..consolidate.store import read_entries, review_path
    pending = [{"id": e.get("id"), "verb": verb(e), "what": what(e), "confidence": e.get("confidence"),
                "reason": e.get("reason") or "", "evidence": list(e.get("evidence") or [])}
               for e in read_entries(review_path(cfg))]
    counts: Dict[str, int] = {}
    for e in read_entries(cfg.merges_path):
        by = str(e.get("decided_by") or "")
        if by.startswith("pass2-"):
            counts[by[len("pass2-"):]] = counts.get(by[len("pass2-"):], 0) + 1
    runs = [{"run_id": r, "applied": n} for r, n in sorted(counts.items(), reverse=True)]
    return {"pending": pending, "runs": runs}


def holds(cfg: Config) -> Dict[str, Any]:
    """Every hold and refusal with its reason and the action that clears it."""
    s = _state(cfg)
    if s is None:
        return {"holds": [], "refusals_ever": [], "note": "no state database yet"}
    out: List[Dict[str, Any]] = []
    out += [{"key": r["item_key"], "kind": "failures", "reason": f"{r['count']} failures, last: {r['last_reason']}",
             "clear_with": "ingest.clear_hold"} for r in s["held"]]
    out += [{"key": k, "kind": "refusals", "reason": f"refused on {', '.join(m)}",
             "clear_with": "ingest.refused (with another model)"} for k, m in s["refusal_held"]]
    out += [{"key": r["item_key"], "kind": "wrong_pdf", "reason": f"the PDF looks like another paper (title score "
             f"{r['score']}, {r['checked_at']})", "clear_with": "ingest.release"} for r in s["wrong_pdf"]]
    out += [{"key": k, "kind": "shared_pdf", "reason": "the same PDF is attached to another item",
             "clear_with": "fix the attachment in Zotero"} for k in s["shared_pdf"]]
    latest = s.get("latest_extraction_model", {})
    refusals = [{"key": r["item_key"], "model": r["model"], "count": r["count"], "reason": r["last_reason"],
                 "extracted_since": r["extracted"], "extracted_with": latest.get(r["item_key"]) if r["extracted"]
                 else None, "held_now": bool(r["held"]) and not r["extracted"]} for r in s["refused"]]
    # The app names a paper by its title; the key stays for every command.
    titles = _titles(cfg)
    for row in (*out, *refusals):
        row["title"] = titles.get(row["key"])
    return {"holds": out, "refusals_ever": refusals}


def _titles(cfg: Config) -> Dict[str, str]:
    """Item key -> title from the last Zotero inventory; empty when there is none or it is unreadable."""
    try:
        inventory = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    items = inventory.get("items") if isinstance(inventory, dict) else None
    return {i["item_key"]: i["title"] for i in items or [] if isinstance(i, dict) and i.get("item_key") and i.get("title")}


def _next(weekday: str, hhmm: str, now: datetime) -> str:
    hour, minute = (int(x) for x in hhmm.split(":"))
    day = WEEKDAYS.index(weekday)
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=(day - now.weekday()) % 7)
    if at <= now:
        at += timedelta(days=7)
    return at.isoformat(timespec="minutes")


def _next_or_none(weekday: str, hhmm: str, now: datetime) -> Optional[str]:
    """The next start, or None when the day or time cannot be read (a hand-edited config), so the other
    schedules still show."""
    try:
        return _next(weekday, hhmm, now)
    except ValueError:
        return None


def schedules(cfg: Config) -> Dict[str, Any]:
    now = datetime.now().astimezone()
    out: Dict[str, Any] = {}
    for name, label, _what, install in LAUNCH_AGENTS:
        plist = agent_path(Path.home(), label)
        installed = plist.exists()
        when = configured_when(cfg, name)
        source = "config" if name == "weekly" else cfg.discovery_run.source
        # launchd starts an agent at the time it was installed with, which may differ from the config until it
        # is installed again; the next run comes from that time. An uninstalled agent has no next run.
        at = installed_when(plist) if installed else None
        start_day, _, start_time = (at or "").partition(" ")
        # An installed agent whose own time cannot be read has no known next start: the config's time is not the
        # one launchd starts it at.
        out[name] = {"installed": installed, "when": when, "source": source, "installed_when": at,
                     "next": _next_or_none(start_day, start_time, now) if at else None,
                     # An installed agent whose time cannot be read may start at any time: reinstalling fixes it.
                     "fix": None if installed and at == when else install}
    out[NIGHTLY[0]] = nightly_schedule(cfg, now)
    return out


def nightly_schedule(cfg: Config, now: datetime) -> Dict[str, Any]:
    """The nightly collect: the same fields as the weekly agents, `when` a daily HH:MM, plus whether
    discovery_collect_nightly is on and the last night's result."""
    plist = agent_path(Path.home(), NIGHTLY[1])
    installed = plist.exists()
    when = cfg.discovery_collect_time
    at = installed_daily(plist) if installed else None
    start = None
    if at:
        try:
            hour, minute = (int(x) for x in at.split(":"))
            nxt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            start = (nxt if nxt > now else nxt + timedelta(days=1)).isoformat(timespec="minutes")
        except ValueError:
            # A hand-edited time that cannot be read: no next run, and the other schedules still show.
            start = None
    fix = None if installed and at == when else NIGHTLY[3]
    if not cfg.discovery_collect_nightly:
        fix = "scripts/discovery_run.sh --uninstall-nightly" if installed else None
    last = nightly_state(cfg.data_dir)
    if last is not None:
        # A night is finished or an error by its exit code; a partial one (some feeds failed) is finished, with
        # the failed feeds as its why, shown in amber.
        last["state"] = "finished" if last["code"] == 0 else "error"
        last["result_why"] = results.partial_why(last["partial"]) if last["partial"] and last["code"] == 0 \
            else "" if last["code"] == 0 else f"exit {last['code']}"
    return {"installed": installed, "when": when, "source": "config", "installed_when": at, "next": start,
            "fix": fix, "on": cfg.discovery_collect_nightly, "last": last}


def notes(cfg: Config, runs: Optional[Dict[str, Any]] = None) -> Dict[str, Optional[str]]:
    """Each last run's own note, from its own record (the weekly log block, the discovery run's row), never the
    newest file in the folder, which can be a trial note or an older run's; with why there is none. `runs` is the
    snapshot's own last_runs when it has one, so the discovery store and the run logs are read once."""
    runs = last_runs(cfg) if runs is None else runs
    weekly, sunday = runs.get("weekly"), runs.get("sunday")
    return {"weekly": weekly["note"] if weekly else None,
            "weekly_state": "written" if weekly and weekly["note"] else
            "the last run's note is no longer in the vault" if weekly and weekly.get("note_gone") else
            "the last run wrote no note" if weekly else "no weekly run yet",
            "sunday": sunday["note"] if sunday else None,
            "sunday_state": "written" if sunday and sunday["note"] else
            "the last run wrote no note" if sunday else "no discovery run yet"}


def zotwise(cfg: Config) -> Dict[str, Any]:
    """This zotwise: its version, the commit this process loaded and the repository's commit now."""
    return versions.section()


SECTIONS: Dict[str, Callable[[Config], Any]] = {
    "zotwise": zotwise, "locks": locks, "jobs": jobs, "last_runs": last_runs, "usage": usage, "corpus": corpus, "concepts": concepts,
    "map": concept_map, "discovery": discovery, "holds": holds, "merges": merges, "schedules": schedules, "notes": notes,
    "runs_history": runs_history}


def snapshot(cfg: Config, only: Optional[List[str]] = None) -> Dict[str, Any]:
    """Every section (or those named), each {"ok": true, "value": ...} or {"ok": false, "error": "..."}."""
    out: Dict[str, Any] = {"schema": STATUS_SCHEMA,
                           "taken": datetime.now().astimezone().isoformat(timespec="seconds")}
    for name, fn in SECTIONS.items():
        if only and name not in only:
            continue
        try:
            runs = out.get("last_runs") or {}
            if name == "notes" and fn is notes and runs.get("ok"):
                out[name] = {"ok": True, "value": notes(cfg, runs["value"])}
                continue
            if name == "runs_history" and runs.get("ok"):
                # The sections already read give the scheduled runs and the merges, so the stores are read once.
                value = {k: (out.get(k) or {}).get("value") if (out.get(k) or {}).get("ok") else None
                         for k in ("schedules", "merges")}
                out[name] = {"ok": True, "value": runs_history(cfg, runs["value"], value["schedules"], value["merges"])}
                continue
            out[name] = {"ok": True, "value": fn(cfg)}
        except Exception as exc:   # noqa: BLE001  (one failing section never empties the others)
            out[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    out["describe"] = for_sections(n for n in SECTIONS if n in out)
    return out
