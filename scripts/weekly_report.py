"""Decisions and readings for scripts/weekly_run.sh, so they are unit-tested in Python.

    uv run python scripts/weekly_report.py settings
    uv run python scripts/weekly_report.py usage
    uv run python scripts/weekly_report.py gates
    uv run python scripts/weekly_report.py auto-step --code N --from-line N
    uv run python scripts/weekly_report.py code-step --step NAME --code N [--since ISO] [--said FILE]
    uv run python scripts/weekly_report.py add-step --code N --since ISO
    uv run python scripts/weekly_report.py plist --repo DIR --path DIRS
    uv run python scripts/weekly_report.py check-gate --since ISO
    uv run python scripts/weekly_report.py report --state FILE

Every command prints shell-readable `key=value` lines, except `plist`, which prints the launchd plist. Only
`report` writes: the run note in the vault (`runs_dir`) and one `weekly` line in run_log.jsonl. The config is
config.toml at the repo root, or the file AUTO_RUN_CONFIG names (the tests' temp one), as in auto_usage.py.
`gates` reads the library through zotwise; WEEKLY_RUN_FACTS names a JSON file to read instead (the tests,
whose temp library is not built).
"""

import argparse
import json
import os
import plistlib
import re
import signal
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auto_usage  # noqa: E402  (a sibling script, not a package)
import weekly_note  # noqa: E402

from zotwise.config import REPO_ROOT, Config, ConfigError, load_config  # noqa: E402
from zotwise.consolidate.session import REFUSED  # noqa: E402
from zotwise.control.results import REFUSED_PARTWAY  # noqa: E402
from zotwise.exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE  # noqa: E402
from zotwise.launch_agents import STOP_GRACE_SECONDS  # noqa: E402
from zotwise.usage_caps import caps_for  # noqa: E402
from zotwise.waiting import boot_time  # noqa: E402

LABEL = "com.zotwise.weekly"
# Zotero's local API, when config.toml names none (config.example.toml's value).
ZOTERO_API = "http://localhost:23119/api/users/0"
# auto_run.sh's own decision lines that end a step, after the timestamp.
WEEKLY_CAP = "stop: weekly cap reached"
# auto_run.sh's stop lines on subscription usage: the weekly cap, the 5-hour window (a wait past max_wait_hours or
# no reset time) and a usage limit zotwise met while the reading shows none. A later step on the Batch API route
# reads no subscription usage, so none of these keeps it from running.
SUBSCRIPTION_STOPS = (WEEKLY_CAP, "stop: 5-hour ", "stop: zotwise stopped on a usage limit")
# `zotwise check --items`'s refusal when the thresholds or match rules changed since the stored results: it deletes
# nothing, and a full `zotwise check` clears it.
CHECK_REFUSED = "check --items refused: the thresholds or match rules changed since the stored results"
# auto_run.sh's stop line when zotwise itself exited with a code auto_run.sh does not wait out or give way on:
# `stop: zotwise exited 1; its full output: ...` (exit 2 adds `, claude is not logged in` on a line before it).
_ZOTWISE_EXITED = re.compile(r"^zotwise exited (\d+)[;,]")
# auto_run.sh's stop when zotwise exited 0 but every batch of the run failed: nothing was stored, so it broke.
_EVERY_BATCH_FAILED = re.compile(r"^(?:group \d+: )?exit 0 but all \d+ batches failed")


def broke(code: int) -> bool:
    """Whether a step's exit code means something broke: 1, 2, 4 or any code zotwise does not use. A usage cap
    (3), a lock another run holds (5) and a signal (128 plus its number) are stops, not breakage."""
    return code not in (EXIT_OK, EXIT_LIMIT, EXIT_LOCK) and code <= 128


def _failed(why: str, code: int) -> Dict[str, str]:
    """A step that broke: `failed`, with the exit code the run's end line names."""
    return {"status": "failed", "why": why, "code": str(code)}


def config() -> Config:
    return load_config(Path(os.environ.get("AUTO_RUN_CONFIG") or REPO_ROOT / "config.toml"))


def settings(cfg: Config) -> Dict[str, Any]:
    w = cfg.weekly_run
    return {"weekday": w.weekday, "weekday_number": w.weekday_number, "hour": w.hour, "minute": w.minute,
            "time": w.time, **step_caps(cfg), "max_papers": w.max_papers, "data_dir": cfg.data_dir,
            "zotero_api": (cfg.zotero_api or ZOTERO_API).rstrip("/"),
            "add_collection": cfg.discovery_add_collection,
            # Each step follows its route key; a batch_api step is capped by
            # api_usd_cap_per_run instead of the usage thresholds.
            "extract_route": cfg.extract_route, "summary_route": cfg.summary_route,
            "equations_route": cfg.equations_route, "api_usd_cap": f"{cfg.api_usd_cap_per_run:g}",
            # Each step's refusal fallback list, as its dry run says it ("off" while empty).
            **{f"fallback_{step}": _fallback(models) for step, models in (
                ("ingest", cfg.extract_refusal_models), ("consolidate", cfg.consolidate_refusal_models),
                ("summaries", cfg.summary_refusal_models), ("equations", cfg.equations_refusal_models))}}


# The weekly run's model steps, each run within its own task's caps.
CAP_STEPS = ("ingest", "consolidate", "summaries", "equations")


def step_caps(cfg: Config) -> Dict[str, str]:
    """Each step's caps and where each came from, as `<step>_five`, `<step>_five_from`, `<step>_weekly`, ...,
    `<step>_wait` (hours) and `<step>_wait_from`."""
    out: Dict[str, str] = {}
    for step in CAP_STEPS:
        c = caps_for(cfg, step)
        out.update({f"{step}_five": f"{c.five_hour_max:g}", f"{step}_five_from": c.five_hour_source,
                    f"{step}_weekly": f"{c.weekly_max:g}", f"{step}_weekly_from": c.weekly_source,
                    f"{step}_wait": f"{c.max_wait_hours:g}", f"{step}_wait_from": c.max_wait_source})
    return out


def _fallback(models: Sequence[Any]) -> str:
    return ", ".join(f"{m}:{e}" for m, e in models) or "off"


def usage(data_dir: Path, weekly_max: float, now: float) -> Dict[str, Any]:
    """Both windows' percent, when they were read (the time of the log the reading comes from, "" with none:
    the last session may have ended hours before), and whether the weekly cap is reached (auto_run.sh's own
    rule)."""
    r = auto_usage.reading(data_dir, now)
    d = auto_usage.decide(r, 100.0, weekly_max, 1e9, now)
    try:
        at = auto_usage.local(Path(r["log"]).stat().st_mtime) if r["log"] else ""
    except OSError:
        at = ""
    return {"five": r["five_hour"]["pct"], "weekly": r["seven_day"]["pct"], "at": at,
            "weekly_cap": 1 if d["reason"] == "weekly" else 0,
            "message": d["message"] if d["reason"] == "weekly" else ""}


def start_cap(cfg: Config) -> Dict[str, str]:
    """Why a weekly run started by hand stops before its first step, "" when it may start: its first model
    step's caps (ingest's), by the rule the control layer's start check uses. Ingest on the Batch API route reads
    no subscription usage, so nothing stops the start; the later steps check their own caps."""
    from zotwise.sessions import thresholds_for
    if cfg.extract_route == "batch_api":
        return {"stop": ""}
    rule = thresholds_for(cfg, "ingest", None, None)
    # The script takes no cap options, so the line names the cap and where it is set, not a flag to pass it.
    return {"stop": "" if rule.off else (rule.stop_reason(cfg.data_dir, flag=False) or "")}


def _consolidate_new(cfg: Config) -> int:
    """Concept names flagged `new` in consolidate's vocabulary: no merge decision names them, and their first
    paper arrived after the last consolidate run (from the inputs `--dry-run` builds)."""
    from zotwise.consolidate.inputs import VOCABULARY, build_inputs
    from zotwise.consolidate.run import last_run
    with tempfile.TemporaryDirectory(prefix="zotwise-weekly-") as tmp:
        build_inputs(cfg, Path(tmp), last_run(cfg))
        rows = (Path(tmp) / VOCABULARY).read_text(encoding="utf-8").splitlines()[1:]
    return sum(1 for row in rows if row.split("\t")[-1] == "new")


def _summaries_due(cfg: Config) -> int:
    """Concepts a plain `zotwise summaries` run would take: due, less those refused on summary_model, plus those
    going straight to the refusal fallback (none while summary_refusal_models is empty)."""
    from zotwise.summaries.run import SummaryOptions, _plan
    plan = _plan(cfg, SummaryOptions())
    return len(plan[2]) + len(plan[5])


def _equations_due(cfg: Config) -> int:
    """Null equations a plain `zotwise equations fill` run would take: due, less those refused on equations_model."""
    from zotwise.equations.due import plan
    from zotwise.equations.run import split_direct
    p = plan(cfg, cfg.equations_model)
    # Equations going straight to the refusal fallback are due too (none while the list is empty).
    return len(p.due) + len(split_direct(cfg, p, cfg.equations_refusal_models)[0])


def gates(cfg: Config) -> Dict[str, Any]:
    """consolidate_new, summaries_due and equations_due, with `*_error` when one cannot be read: its step is then
    recorded as stopped with that error, so the run fails and the note says why, while the other steps still
    run."""
    override = os.environ.get("WEEKLY_RUN_FACTS")
    if override:
        facts = json.loads(Path(override).read_text())
        out_facts: Dict[str, Any] = {"consolidate_new": facts.get("consolidate_new", 0),
                                     "summaries_due": facts.get("summaries_due", 0),
                                     "equations_due": facts.get("equations_due", 0)}
        out_facts.update({k: v for k, v in facts.items() if k.endswith("_error")})
        return out_facts
    out: Dict[str, Any] = {}
    for key, read in (("consolidate_new", _consolidate_new), ("summaries_due", _summaries_due),
                      ("equations_due", _equations_due)):
        try:
            out[key] = read(cfg)
        except Exception as exc:  # noqa: BLE001  any library error stops only this step and names it; never a crash
            out[key], out[f"{key}_error"] = 0, f"{type(exc).__name__}: {exc}"
    return out


def refused(cfg: Config, run_ids: Sequence[str]) -> Dict[str, Any]:
    """Concepts marked refused by this run's summaries runs, and `summaries status`'s lines for them, retry
    command included."""
    override = os.environ.get("WEEKLY_RUN_FACTS")
    if override:
        facts = json.loads(Path(override).read_text())
        return {"count": facts.get("concepts_refused", 0), "lines": facts.get("refused_lines", [])}
    if not run_ids:
        return {"count": 0, "lines": []}
    from zotwise.summaries.library import library_moves, load_library
    from zotwise.summaries.refused import marks_in_library, status_lines
    from zotwise.summaries.store import read_current
    try:
        lib = load_library(cfg)
        moves = library_moves(read_current(cfg.summaries_path).written_from(), lib)
        every = marks_in_library(cfg.summaries_path, lib, moves)
        marks = [m for m in every if m.run_id in set(run_ids)]
    except Exception as exc:  # noqa: BLE001  the note says it could not read them, and still gets written
        return {"count": 0, "lines": [f"could not read the refused concepts ({exc}); run `uv run zotwise summaries status`"]}
    return {"count": len({m.concept_key for m in marks}),
            "lines": status_lines(marks, cfg.summary_refusal_models, every) if marks else []}


def _message(line: str) -> str:
    """An auto_run.log line without its `YYYY-MM-DD HH:MM:SS ` stamp."""
    parts = line.split(" ", 2)
    return parts[2] if len(parts) == 3 else line


def auto_step(log_lines: Sequence[str], code: int) -> Dict[str, str]:
    """One auto_run.sh step's result from its exit code and the auto_run.log lines it wrote:
    exit 0 is done, or stopped when it reached the weekly cap; any other exit stopped, why from its last stop
    line, or failed when that line says zotwise broke (its own exit code, since auto_run.sh exits 1 for every
    stop) or every batch failed, or auto_run.sh itself broke. `cap` marks a stop on subscription usage, which a
    later step on the Batch API route does not read."""
    said = [_message(x) for x in log_lines if x.strip()]
    stops = [x for x in said if x.startswith("stop: ")]
    if code == 0:
        cap = [x for x in stops if x.startswith(WEEKLY_CAP)]
        if cap:
            return {"status": "stopped", "why": cap[-1][len("stop: "):], "cap": "1"}
        done = [x for x in said if x.startswith("done: ")]
        return {"status": "ok", "why": done[-1][len("done: "):] if done else ""}
    if code == EXIT_UNREACHABLE:
        return _failed("auto_run.sh refused its arguments (exit 2)", code)
    if not stops:
        # No stop line: auto_run.sh itself ended early, by a signal (a stop) or by breaking.
        why = f"auto_run.sh exited {code}"
        return _failed(why, code) if broke(code) else {"status": "stopped", "why": why}
    why = stops[-1][len("stop: "):]
    exited = _ZOTWISE_EXITED.match(why)
    if exited and broke(int(exited.group(1))):
        return _failed(why, int(exited.group(1)))
    if _EVERY_BATCH_FAILED.match(why):
        return _failed(why, code)
    step = {"status": "stopped", "why": why}
    if stops[-1].startswith(SUBSCRIPTION_STOPS):
        step["cap"] = "1"
    return step


def code_step(step: str, code: int, said: str = "") -> Dict[str, str]:
    """A step run as one zotwise command (consolidate, check, render), by its exit code; `said`, what the
    command printed on stderr, tells a refused check from a failed one. Consolidate's exit 3 is a stop on
    subscription usage (`cap`), as auto_step marks one. Exit 1, 2 or 4 broke: `failed`, with its code."""
    if code == 0:
        return {"status": "ok", "why": ""}
    if step == "check" and code == 1 and CHECK_REFUSED in said:
        # Not a failure: the stored results stay as they were until a full check.
        return {"status": "stopped", "why": f"zotwise {CHECK_REFUSED}; run a full `zotwise check`"}
    why = {3: "stopped on a usage limit", 4: "refused: the check thresholds are not set",
           5: "stopped: another zotwise run holds a lock"}.get(code, f"exited {code}; see its run log")
    if code == 2:
        # Only consolidate starts a model session; for the others 2 is Zotero unreachable or refused arguments.
        why = ("claude is not logged in or not found (log in: claude auth login)" if step == "consolidate"
               else "could not reach Zotero, or refused its arguments (exit 2); see its run log")
    if broke(code):
        return _failed(f"zotwise {step} {why}", code)
    out = {"status": "stopped", "why": f"zotwise {step} {why}"}
    if step == "consolidate" and code == 3:
        out["cap"] = "1"
    return out


def consolidate_step(cfg: Config, code: int, since: str) -> Dict[str, str]:
    """code_step for consolidate, and `partial` when its run since `since` applied some parts but not all:
    `parts 4 of 10 applied; part 5 refused`, with the session's
    reason. A partial step stops the later model steps as a stopped one does. One that ended at a usage limit or cap
    (exit 3) keeps the cap mark: it is a subscription stop, so a Batch API step later in the run still runs."""
    step = code_step("consolidate", code)
    runs = [e for e in weekly_note.read_lines(cfg.data_dir / "run_log.jsonl")
            if e.get("type") == "consolidate" and str(e.get("started") or "") >= since]
    if not runs:
        return step
    line = runs[-1]
    total, applied = weekly_note._int(line.get("parts_total")), weekly_note._int(line.get("parts_applied"))
    reason = line.get("reason")
    detail = " ".join(x for x in (str(line.get("parts") or ""), f"({reason})" if reason else "") if x)
    if code == EXIT_STOP and line.get("outcome") == REFUSED and applied < total:
        # A safety refusal exits 1 as an error does, but nothing broke: the parts before it stay applied and the
        # rest wait for the next run. So it stops the run instead of failing it, and records no exit code.
        return {"status": "partial" if applied else "stopped",
                "why": REFUSED_PARTWAY + (f": {detail}" if detail else "")}
    if not (0 < applied < total):
        return step
    out = {"status": "partial", "why": detail}
    if code == 3:
        out["cap"] = "1"
    if broke(code):
        # Still partial in the note (some parts did apply), but the exit code says it broke: the run fails.
        out["code"] = str(code)
    return out


def merges_applied(cfg: Config, since: str) -> int:
    """The merges consolidate applied since `since` (ISO UTC), a part-finished run's included: above 0, the notes and
    the concept index are rendered before the summaries step reads what is due from that index."""
    return sum(weekly_note._int(e.get("applied")) for e in weekly_note.read_lines(cfg.data_dir / "run_log.jsonl")
               if e.get("type") == "consolidate" and str(e.get("started") or "") >= since)


# `zotwise discovery add-ticked` exit codes other than 0, as the note says them.
ADD_EXITS = {2: "Zotero did not answer", 5: "a lock was still held"}


def _when(iso: str) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def adds_since(cfg: Config, since: str) -> Dict[str, int]:
    """Ticked papers recorded since the run began, by outcome (added, already), from the discovery store opened
    read-only; none when there is no store yet. Compared as times: the store's stamps carry microseconds and an
    offset, the run's start a Z."""
    import sqlite3
    from zotwise.discovery.store import store_path
    path, start = store_path(cfg.data_dir), _when(since)
    counts = {"added": 0, "already": 0}
    if not path.exists() or start is None:
        return counts
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT outcome, added_at FROM zotero_adds").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return counts
    for outcome, added_at in rows:
        when = _when(str(added_at or ""))
        if outcome in counts and when is not None and when >= start:
            counts[outcome] += 1
    return counts


# The result line, anywhere in a line: in the command's run log it follows the time and level.
_ADD_LINE = re.compile(r"Ticked papers: (\d+) added to Zotero, (\d+) already in Zotero(?:, (\d+) with no identifier, not added)?")
_LEFT = re.compile(r"Ticked papers: .*?, (\d+ ticked lines? left)\b")
# The add-ticked command's run log: <UTC stamp>-discovery-add-ticked.log in logs/runs.
ADD_LOG_SUFFIX = "-discovery-add-ticked.log"


def add_ticked_said(cfg: Config, since: str) -> str:
    """The run log of the first add-ticked run started at or after `since` (ISO UTC), or "" when there is none:
    it keeps the command's result line whatever reached the terminal (a terminal, --quiet). The first, as the
    weekly run adds the ticks right after its preconditions; a hand run later in the week's run comes after."""
    start = since.replace("-", "").replace(":", "")
    runs = cfg.data_dir / "logs" / "runs"
    try:
        logs = sorted(p for p in runs.glob(f"*{ADD_LOG_SUFFIX}") if p.name[:len(start)] >= start)
    except OSError:
        return ""
    return _said(logs[0]) if logs else ""


def add_step(cfg: Config, code: int, since: str, said: Optional[str] = None) -> Dict[str, str]:
    """The add-ticked step: what it added this run, or that it failed (then the ticks wait for the next run,
    and nothing else stops). The command's own result line gives the counts, read from its run log unless `said`
    is given: the store holds neither the papers skipped for want of an identifier nor a paper ticked twice in one
    run."""
    if not cfg.discovery_add_collection:
        return {"status": "skipped", "why": "off (discovery_add_collection is empty)"}
    if code in ADD_EXITS:
        return {"status": "failed", "why": f"{ADD_EXITS[code]}; the ticks wait for the next run"}
    if said is None:
        said = add_ticked_said(cfg, since)
    n = adds_since(cfg, since)
    counts = f"{n['added']} added to Zotero, {n['already']} already in Zotero"
    said_line = _ADD_LINE.search(said)
    if said_line:
        counts = f"{said_line.group(1)} added to Zotero, {said_line.group(2)} already in Zotero"
        if said_line.group(3):
            counts += f", {said_line.group(3)} with no identifier, not added"
        left = _LEFT.search(said)
        if left:
            counts += f", {left.group(1)} (its run log names them)"
    if code == 0:
        return {"status": "ok", "why": counts}
    if code == 1:
        return {"status": "failed", "why": f"{counts}; the rest wait for the next run (a Zotero write or the library read failed; see its run log)"}
    return {"status": "failed", "why": f"{counts}; exited {code}, the rest wait for the next run"}


def check_gate(cfg: Config, since: str) -> Dict[str, Any]:
    """Step 5b: whether the check thresholds are set, and this run's new extractions (kept
    JSONs: ok or model mismatch), from the paper lines of the ingest runs started since the weekly run began."""
    lines = weekly_note.read_lines(cfg.data_dir / "run_log.jsonl")
    runs = {e.get("run_id") for e in lines if e.get("type") == "run" and str(e.get("started") or "") >= since}
    keys = [str(e.get("item_key")) for e in lines if e.get("type") == "paper" and e.get("run_id") in runs
            and e.get("outcome") in ("ok", "model_mismatch")]
    return {"configured": int(cfg.checks_configured), "keys": " ".join(dict.fromkeys(keys)),
            "stale": int(check_stale(cfg))}


def check_stale(cfg: Config) -> bool:
    """Whether `check --items` would be refused: results are stored and were decided under other thresholds or
    match rules (a full check redoes them). The store opened read-only; none, or unset thresholds, is not stale."""
    import sqlite3
    from zotwise.checks import store
    from zotwise.checks.rows import thresholds
    from zotwise.checks.run import _stale
    t = thresholds(cfg)
    if t is None:
        return False
    try:
        conn = store.open_readonly(cfg.checks_path)
    except sqlite3.Error:
        return False
    if conn is None:
        return False
    try:
        return _stale(conn, t)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def plist(cfg: Config, repo: Path, path: str) -> bytes:
    """The launchd agent: the schedule from [weekly_run], the repo as working directory, PATH so `uv` and
    `claude` resolve, stdout and stderr to <data_dir>/logs/weekly_launchd.log."""
    w = cfg.weekly_run
    log = str(cfg.data_dir / "logs" / "weekly_launchd.log")
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": ["/bin/bash", str(repo / "scripts" / "weekly_run.sh"), "--now"],
        "WorkingDirectory": str(repo),
        "EnvironmentVariables": {"PATH": path},
        "StartCalendarInterval": {"Weekday": w.weekday_number, "Hour": w.hour, "Minute": w.minute},
        "StandardOutPath": log, "StandardErrorPath": log,
        "RunAtLoad": False,
        "ExitTimeOut": STOP_GRACE_SECONDS,
    })


def read_state(path: Path) -> Dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value        # the last value of a key wins: a step can be recorded again
    return out


def _float(value: Optional[str]) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def run_logs(data_dir: Path, since_epoch: float) -> List[str]:
    """The zotwise run logs written during this run."""
    runs = data_dir / "logs" / "runs"
    if not runs.is_dir():
        return []
    return sorted(str(p) for p in runs.glob("*.log") if p.stat().st_mtime >= since_epoch)


def weekly_batch_spans(auto: List[str], state: Dict[str, str]) -> List[Tuple[datetime, datetime]]:
    """The batch spans of the weekly run's own steps, so a hand run in a batch started by hand is still named.
    The run's own auto_run.sh copies its lines to a file of the run's (`autocopy`): those are its batches, even
    where a hand batch wrote into auto_run.log between them (during a wait for the 5-hour window, which holds no
    lock); no copy written means no model step ran. Without a copy the run's recorded line ranges of auto_run.log
    are read (`autospan_<step>=FROM,TO`); a state marked `autospans` with no range means no model step ran, so no
    batch is this run's; a state without the mark (an older run) reads every line."""
    if state.get("autocopy"):
        try:
            own = Path(state["autocopy"]).read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []
        except OSError:
            own = None
        if own is not None:
            return weekly_note.batch_spans(own)
    ranges = []
    for key, value in state.items():
        first, sep, last = value.partition(",")
        if key.startswith("autospan_") and sep and first.isdigit() and last.isdigit():
            ranges.append((int(first), int(last)))
    if not ranges:
        return [] if state.get("autospans") else weekly_note.batch_spans(auto)
    return [span for first, last in sorted(ranges) for span in weekly_note.batch_spans(auto[first:last])]


def previous_without_end(cfg: Config, state: Dict[str, str]) -> Optional[Dict[str, str]]:
    """The run before this one, when its block of weekly_run.log has no end line and it is no longer running (its
    process is gone, it started before the last boot, or it names no process and is too old to be running): its
    start and the time of its last line. Read from the lines the log had when this run began (`log_from`)."""
    try:
        upto = int(state.get("log_from") or 0)
        lines = (cfg.data_dir / "weekly_run.log").read_text(encoding="utf-8", errors="replace").splitlines()[:upto]
    except (OSError, ValueError):
        return None
    return weekly_note.previous_without_end(lines, _alive, boot_time())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True        # another user's process: it exists
    except OSError:
        return False
    return True


def report(cfg: Config, state: Dict[str, str], now: float) -> Dict[str, str]:
    """Writes the `weekly` line, then the note; returns the note's path and the notification line. The line
    first: a run stopped by a signal may be cut short, and the line is what status and a later run read."""
    started = state["started"]
    ended = datetime.fromtimestamp(now).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    ended_utc = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    steps = {name: {"status": state[f"step_{name}"], "why": state.get(f"why_{name}", ""),
                    **({"code": state[f"code_{name}"]} if state.get(f"code_{name}") else {})}
             for name in weekly_note.STEPS if f"step_{name}" in state}
    run_lines = weekly_note.read_lines(cfg.data_dir / "run_log.jsonl")
    week = weekly_note.week_of(run_lines, started)
    try:
        auto = (cfg.data_dir / "auto_run.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        auto = None
    weekly_note.mark_hand_runs(week, run_lines, started, None if auto is None else weekly_batch_spans(auto, state))
    ref = refused(cfg, week.summaries_run_ids)
    links = weekly_note.note_names(cfg.vault_root / cfg.layout.paper_dir, week.ok, cfg.corpus_db_path,
                                   cfg.vault_root)
    before = {"five": _float(state.get("usage_before_five")), "weekly": _float(state.get("usage_before_weekly")),
              "at": state.get("usage_before_at", "")}
    u = usage(cfg.data_dir, caps_for(cfg, "ingest").weekly_max, now)
    after = {"five": u["five"], "weekly": u["weekly"], "at": u["at"]}
    start_epoch = datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
    logs = [str(cfg.data_dir / "weekly_run.log"), str(cfg.data_dir / "auto_run.log"),
            *run_logs(cfg.data_dir, start_epoch)]
    date = datetime.fromtimestamp(start_epoch).astimezone().strftime("%Y-%m-%d")
    note = cfg.vault_root / cfg.runs_dir / f"Weekly run {date}.md"
    previous = previous_without_end(cfg, state)
    line = weekly_note.weekly_line(started, ended_utc, steps, week, ref["count"], before, after, str(note))
    if previous:
        line["previous_without_end"] = previous
    with (cfg.data_dir / "run_log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")
    note.parent.mkdir(parents=True, exist_ok=True)
    # Machine-written: the same day run twice replaces its note.
    note.write_text(weekly_note.note_text(started, ended_utc, steps, week, links, ref["lines"], before, after,
                                          logs, waiting_lines(cfg, now), open_batch_lines(cfg),
                                          bool(cfg.extract_refusal_models), logs_line(cfg), previous),
                    encoding="utf-8")
    out = weekly_note.outcome(steps)
    return {"note": str(note), "outcome": str(out["outcome"]), "end": weekly_note.end_line(out), "ended": ended,
            "notification": weekly_note.notification(week, ref["count"], out)}


def during_note(note: Path, sig: str, notification: str) -> Dict[str, str]:
    """A signal during the note step: the note says so under its outcome (when it was written), and so does the
    notification."""
    if note.is_file():
        note.write_text(weekly_note.mark_during_note(note.read_text(encoding="utf-8"), sig), encoding="utf-8")
    return {"notification": weekly_note.during_note_notification(notification, sig)}


def ignore_signals() -> None:
    """The note and the run log line are written whatever signal comes: the weekly run waits for them (launchd's
    ExitTimeOut bounds the whole), and the app's Stop reaches this process as well as the run."""
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)


def logs_line(cfg: Config) -> str:
    """The logs' size and whether transcripts wait to be slimmed; a failure to read them never stops the note."""
    from zotwise.logs.inventory import weekly_line
    try:
        return weekly_line(cfg.data_dir)
    except OSError as exc:
        return f"Logs: size unknown ({type(exc).__name__}: {exc})."


def open_batch_lines(cfg: Config) -> List[str]:
    """Batch API batches still open (collected by the next run of their kind), one line each."""
    from zotwise.batch_api import BatchStore
    lines = []
    for kind in ("ingest", "summaries", "equations", "consolidate"):
        for b in BatchStore(cfg.data_dir, kind).pending():
            lines.append(f"- {kind}: batch {b['batch_id']}, {len(b.get('items', {}))} requests, submitted "
                         f"{b.get('submitted_at', '')}; the next {kind} run collects it")
    return lines


def waiting_lines(cfg: Config, now: float) -> List[str]:
    """Discovery saves still without a PDF, from the store and the inventory ingest
    just wrote. Never stops the report: unreadable means none listed."""
    from zotwise.discovery.waiting import waiting_for_pdf
    from zotwise.discovery.waiting import waiting_lines as lines_for
    try:
        items = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))["items"]
    except (OSError, KeyError, ValueError):
        return []
    today = datetime.fromtimestamp(now).astimezone().date()
    return lines_for(waiting_for_pdf(cfg.data_dir, items, today))


def _said(path: Optional[Path]) -> str:
    """What a step printed, from the file the script kept; "" when there is none or it cannot be read."""
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _print(pairs: Dict[str, Any]) -> None:
    for key, value in pairs.items():
        # One line per value, so the shell can read each with a plain `while read`.
        sys.stdout.write(f"{key}={str(value).replace(chr(10), ' ')}\n")


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="weekly_report.py")
    parser.add_argument("--now", type=float, help="Unix seconds (tests)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("settings", "gates"):
        sub.add_parser(name)
    sub.add_parser("start-cap", help="why a run started by hand stops at its start (empty: it may start)")
    u = sub.add_parser("usage")
    u.add_argument("--task", choices=CAP_STEPS, default="ingest", help="whose weekly cap decides weekly_cap")
    a = sub.add_parser("auto-step")
    a.add_argument("--code", type=int, required=True)
    a.add_argument("--from-line", type=int, required=True, help="auto_run.log lines before the step")
    c = sub.add_parser("code-step")
    c.add_argument("--step", required=True)
    c.add_argument("--code", type=int, required=True)
    c.add_argument("--since", help="the weekly run's start, ISO UTC: consolidate reads its parts from run_log.jsonl")
    c.add_argument("--said", type=Path, help="a file holding what the command printed on stderr")
    t = sub.add_parser("add-step")
    t.add_argument("--code", type=int, required=True)
    t.add_argument("--since", required=True, help="the weekly run's start, ISO UTC")
    p = sub.add_parser("plist")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--path", required=True, help="PATH for the agent")
    g = sub.add_parser("check-gate")
    g.add_argument("--since", required=True, help="the weekly run's start, ISO UTC")
    r = sub.add_parser("report")
    r.add_argument("--state", type=Path, required=True)
    d = sub.add_parser("during-note", help="a signal came during the note step: say so in the note and notification")
    d.add_argument("--note", type=Path, required=True)
    d.add_argument("--signal", required=True, help="its name, such as SIGTERM")
    d.add_argument("--notification", required=True, help="the notification the report gave")
    args = parser.parse_args(argv)
    if args.cmd in ("report", "during-note"):
        ignore_signals()
    if args.cmd == "code-step" and not (args.step == "consolidate" and args.since):
        _print(code_step(args.step, args.code, _said(args.said)))
        return 0
    if args.cmd == "during-note":
        _print(during_note(args.note, args.signal, args.notification))
        return 0
    try:
        cfg = config()
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    now = args.now if args.now is not None else time.time()
    if args.cmd == "settings":
        _print(settings(cfg))
    elif args.cmd == "start-cap":
        _print(start_cap(cfg))
    elif args.cmd == "usage":
        _print(usage(cfg.data_dir, caps_for(cfg, args.task).weekly_max, now))
    elif args.cmd == "gates":
        _print(gates(cfg))
    elif args.cmd == "auto-step":
        log = cfg.data_dir / "auto_run.log"
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines() if log.exists() else []
        _print(auto_step(lines[args.from_line:], args.code))
    elif args.cmd == "add-step":
        _print(add_step(cfg, args.code, args.since))
    elif args.cmd == "check-gate":
        _print(check_gate(cfg, args.since))
    elif args.cmd == "code-step":
        _print({**consolidate_step(cfg, args.code, args.since),
                "applied": str(merges_applied(cfg, args.since))})
    elif args.cmd == "plist":
        sys.stdout.write(plist(cfg, args.repo, args.path).decode("utf-8"))
    else:
        _print(report(cfg, read_state(args.state), now))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
