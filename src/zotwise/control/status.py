"""One status snapshot for the app and a chat: locks, control jobs, the last runs, usage, the corpus, holds,
schedules and the latest notes.

Every section is computed by its own function from the stores and the existing readers, never by parsing a
command's printed output, and each runs on its own: a section that fails reports its error and the others still
fill. Nothing here writes, locks or reaches past localhost.
"""

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import Config
from ..launch_agents import (AGENTS as LAUNCH_AGENTS, NIGHTLY, agent_path, configured_when, installed_daily,
                             installed_when, nightly_state)
from ..lock import DISCOVERY, LIBRARY, held_by, legacy_holder, lock_path
from ..usage import last_event, local, window
from ..usage_caps import TASKS, caps_for
from . import records
from .describe import for_sections

__all__ = ["SECTIONS", "holds", "snapshot"]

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
    return [j.describe() for j in records.list_jobs(cfg.data_dir, 50) if j.running]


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


def last_runs(cfg: Config) -> Dict[str, Any]:
    weekly = _fields(_block(_tail(cfg.data_dir / "weekly_run.log"), " start: weekly run"))
    auto = _tail(cfg.data_dir / "auto_run.log")
    auto_block = _block(auto, " start: ")
    return {
        "weekly": {"started": weekly.get("start_at"), "ended": weekly.get("end_at"), "outcome": weekly.get("end"),
                   "note": weekly.get("note"), "log": str(cfg.data_dir / "weekly_run.log")} if weekly else None,
        "sunday": _sunday_run(cfg),
        "auto_run": {"started": auto_block[0][:19] if auto_block else None, "first": auto_block[0][20:] if auto_block
                     else None, "last": auto[-1] if auto else None, "log": str(cfg.data_dir / "auto_run.log")}
        if auto else None,
    }


def _sunday_run(cfg: Config) -> Optional[Dict[str, Any]]:
    import json
    from ..discovery.store import open_store_readonly, store_path
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT run_id, start, outcome, counts FROM runs WHERE kind = 'run' "
                           "ORDER BY start DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return {"run_id": row["run_id"], "started": row["start"], "outcome": row["outcome"] or "",
            "counts": json.loads(row["counts"] or "{}")}


def _usage_event(cfg: Config) -> Tuple[Optional[Path], Optional[Dict[str, Any]], Optional[str]]:
    """(log, its last rate-limit event, "production" or "experiment"), or (None, None, None).

    An experiment's session log holds a real reading too, but an experiment can be run at any time on another
    model, so its reading stands only when it is newer than every production session log (any log outside
    experiments/, reading or not): once production work has logged since, the experiment says nothing current."""
    from ..usage import _candidates
    experiments = cfg.data_dir / "experiments"
    newest_production: Optional[float] = None
    for log in _candidates(cfg.data_dir):
        is_experiment = experiments in log.parents
        if is_experiment and newest_production is not None:
            continue
        try:
            info = last_event(log)
        except OSError:
            continue
        if not is_experiment and newest_production is None:
            newest_production = _mtime(log)
        if info is None:
            continue
        if is_experiment:
            return log, info, "experiment"
        return log, info, "production"
    return None, None, None


def usage(cfg: Config) -> Dict[str, Any]:
    now = time.time()
    log, info, kind = _usage_event(cfg)
    windows = {"five_hour": window(info, "five_hour", now), "weekly": window(info, "seven_day", now)}
    live = {k: bool(w["resets"]) for k, w in windows.items()}
    state = "none" if info is None else "current" if any(live.values()) else "stale"
    caps = {}
    for task in TASKS:
        c = caps_for(cfg, task)
        caps[task] = {"five_hour_max": c.five_hour_max, "five_hour_source": c.five_hour_source,
                      "weekly_max": c.weekly_max, "weekly_source": c.weekly_source,
                      "max_wait_hours": c.max_wait_hours, "max_wait_source": c.max_wait_source}
    resets = (info or {}).get("resetsAt")
    rejected = (info or {}).get("status") == "rejected" and (not isinstance(resets, (int, float)) or resets > now)
    return {"state": state, "status": str((info or {}).get("status") or "none"), "rejected": bool(rejected),
            "from_log": None if log is None else {"path": str(log), "kind": kind, "written": _iso(_mtime(log))},
            **{k: {"pct": w["pct"] if live[k] else None, "resets": local(w["resets"]) if live[k] else None}
               for k, w in windows.items()},
            "caps": caps}


def _state(cfg: Config) -> Optional[Dict[str, Any]]:
    from ..ingest import state as st
    from ..ingest.queue import extracted_keys
    from ..ingest.skill import skill_version
    conn = st.open_readonly(cfg.data_dir / "state.sqlite")
    if conn is None:
        return None
    try:
        version = skill_version()
        s = st.status(conn, version, extracted_keys(cfg.out_dir, version, st.verified_keys(conn, version)))
        latest = st.latest_extractions(conn)
    finally:
        conn.close()
    s["other_model"] = sorted(k for k, r in latest.items() if cfg.model and r["model_requested"]
                              and r["model_requested"] != cfg.model)
    s["latest_extraction_model"] = {k: r["model_requested"] for k, r in latest.items()}
    return s


def corpus(cfg: Config) -> Dict[str, Any]:
    from ..render.corpus import newest_per_key
    extracted = {p.stem for p in newest_per_key(cfg.out_dir)}
    s = _state(cfg) or {}
    kinds = {"failures": {r["item_key"] for r in s.get("held", [])},
             "refusals": {k for k, _ in s.get("refusal_held", [])},
             "wrong_pdf": {r["item_key"] for r in s.get("wrong_pdf", [])} - extracted,
             "shared_pdf": set(s.get("shared_pdf", [])) - extracted}
    held = set().union(*kinds.values())
    refused = s.get("refused", [])
    ever = {r["item_key"] for r in refused}
    since = {r["item_key"] for r in refused if r["extracted"]}
    other = set(s.get("other_model", []))
    return {"papers": {"extracted": len(extracted), "waiting": _waiting(cfg, extracted, held),
                       "on_hold": len(held), "on_hold_by_kind": {k: len(v) for k, v in kinds.items()},
                       "refused_waiting": len(ever - since), "refused_then_extracted": len(since),
                       "ever_refused": len(ever),
                       "extracted_with_other_model": len(other), "configured_model": cfg.model,
                       "extracted_with_other_model_and_refused_before": len(other & ever),
                       "refusal_fallback": [m for m, _ in cfg.extract_refusal_models]},
            "database": {"path": str(cfg.data_dir / "corpus.sqlite"),
                         "built": _iso(_mtime(cfg.data_dir / "corpus.sqlite"))},
            "render": {"last": _iso(_last_render(cfg))}}


def _waiting(cfg: Config, extracted: set, held: set) -> Optional[int]:
    """The papers the next ingest would queue, decided by the queue's own rule on the last saved inventory (item
    types or the extract tag, one stored PDF, no shared PDF, not extracted at any skill version, not held), within
    scope_collections. It is only as fresh as that inventory, which every ingest and `zotero inventory` rewrite."""
    import json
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


def _last_render(cfg: Config) -> Optional[float]:
    runs = cfg.data_dir / "logs" / "runs"
    stamps = [_mtime(p) for pattern in ("*-all.log", "*-render.log") for p in runs.glob(pattern)]
    found = [s for s in stamps if s is not None]
    return max(found) if found else None


def concepts(cfg: Config) -> Dict[str, Any]:
    from ..equations.due import plan
    from ..summaries.run import SummaryOptions, _plan
    summaries = _plan(cfg, SummaryOptions())
    equations = plan(cfg, cfg.equations_model)
    from ..consolidate.store import read_entries, review_path
    return {"summaries_due": len(summaries[2]), "equations_due": len(equations.due),
            "null_equations": len(equations.nulls), "merges_pending": len(read_entries(review_path(cfg)))}


def concept_map(cfg: Config) -> Dict[str, Any]:
    """The concept map's counts, from the map file alone, and the regroup proposal's text when one waits."""
    from ..conceptmap.status import counts
    out = counts(cfg)
    if out.get("proposal"):
        out["proposal_text"] = cfg.map_proposal_path.read_text(encoding="utf-8")
    return out


def discovery(cfg: Config) -> Dict[str, Any]:
    from ..discovery.store import open_store_readonly, store_path
    conn = open_store_readonly(store_path(cfg.data_dir))
    extra = {"reference_papers": _reference_papers(cfg), "add_collection": cfg.discovery_add_collection}
    if conn is None:
        return {"candidates": 0, "waiting_for_triage_about": 0, "held_for_explore": 0, "no_identifier": 0,
                "ticked_added": 0, "ticked_already": 0, "explore_runs": [], **extra}
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
        # Scored above the newest bar, outside the library, with no verdict under any prompt yet: about the triage
        # queue (the run itself also applies the weekly window and the failure limit).
        waiting = int(conn.execute(
            "SELECT COUNT(*) FROM candidates c JOIN scores s USING (cand_id) WHERE c.in_library = 0 "
            "AND s.above_bar = 1 AND s.model_version = (SELECT model_version FROM scores ORDER BY rowid DESC LIMIT 1) "
            "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id)").fetchone()[0])
        held = _count(conn, "SELECT COUNT(*) FROM held_for_explore")
        from ..discovery.cuts import no_identifier_ids
        try:
            bare = len(no_identifier_ids(conn))
        except sqlite3.OperationalError:     # a store older than the alerts tables
            bare = 0
        adds = dict(conn.execute("SELECT outcome, COUNT(*) FROM zotero_adds GROUP BY outcome").fetchall()) \
            if _count(conn, "SELECT COUNT(*) FROM sqlite_master WHERE name = 'zotero_adds'") else {}
        runs = _explore_runs(cfg, conn)
    finally:
        conn.close()
    return {"candidates": total, "waiting_for_triage_about": waiting, "held_for_explore": held, "no_identifier": bare,
            "ticked_added": int(adds.get("added", 0)), "ticked_already": int(adds.get("already", 0)),
            "explore_runs": runs, **extra}


def _explore_runs(cfg: Config, conn: Any) -> List[Dict[str, Any]]:
    """Each explore run's counts and note (vault-absolute, for the app's open button)."""
    from ..discovery.bars import active_model
    from ..discovery.explore.report import runs_summary
    from ..discovery.explore.tables import has_tables
    if not has_tables(conn):
        return []
    bar = active_model(conn, cfg)
    runs = runs_summary(conn, bar.model_version if bar else None)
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
    import json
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
        start_day, start_time = (at or when).split(" ")
        out[name] = {"installed": installed, "when": when, "source": source, "installed_when": at,
                     "next": _next(start_day, start_time, now) if installed else None,
                     "fix": None if installed and (at is None or at == when) else install}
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
    if installed:
        hour, minute = (int(x) for x in (at or when).split(":"))
        nxt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        start = (nxt if nxt > now else nxt + timedelta(days=1)).isoformat(timespec="minutes")
    fix = None if installed and (at is None or at == when) else NIGHTLY[3]
    if not cfg.discovery_collect_nightly:
        fix = "scripts/discovery_run.sh --uninstall-nightly" if installed else None
    return {"installed": installed, "when": when, "source": "config", "installed_when": at, "next": start,
            "fix": fix, "on": cfg.discovery_collect_nightly, "last": nightly_state(cfg.data_dir)}


def notes(cfg: Config) -> Dict[str, Optional[str]]:
    def newest(folder: Path) -> Optional[str]:
        found = [p for p in folder.glob("*.md") if p.is_file()]
        return str(max(found, key=lambda p: p.stat().st_mtime)) if found else None
    return {"weekly": newest(cfg.vault_root / str(cfg.runs_dir)),
            "sunday": newest(cfg.vault_root / str(cfg.discovery_dir))}


SECTIONS: Dict[str, Callable[[Config], Any]] = {
    "locks": locks, "jobs": jobs, "last_runs": last_runs, "usage": usage, "corpus": corpus, "concepts": concepts,
    "map": concept_map, "discovery": discovery, "holds": holds, "merges": merges, "schedules": schedules, "notes": notes}


def snapshot(cfg: Config, only: Optional[List[str]] = None) -> Dict[str, Any]:
    """Every section (or those named), each {"ok": true, "value": ...} or {"ok": false, "error": "..."}."""
    out: Dict[str, Any] = {"schema": 1, "taken": datetime.now().astimezone().isoformat(timespec="seconds")}
    for name, fn in SECTIONS.items():
        if only and name not in only:
            continue
        try:
            out[name] = {"ok": True, "value": fn(cfg)}
        except Exception as exc:   # noqa: BLE001  (one failing section never empties the others)
            out[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    out["describe"] = for_sections(n for n in SECTIONS if n in out)
    return out
