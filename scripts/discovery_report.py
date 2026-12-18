"""Readings and decisions for scripts/discovery_run.sh, so they are unit-tested in Python.

    uv run python scripts/discovery_report.py settings
    uv run python scripts/discovery_report.py plist --repo DIR --path DIRS [--nightly]
    uv run python scripts/discovery_report.py notify --since ISO --code N
    uv run python scripts/discovery_report.py feed-alert --since ISO

`settings` and `notify` print shell-readable `key=value` lines; `plist` prints the launchd plist. Nothing here
writes. The config is config.toml at the repo root, or the file AUTO_RUN_CONFIG names (the tests' temp one).
`notify` reads the candidates store read-only: the run of kind `run` started at or after `--since`, and the
counts the run recorded there (sunday.py). It gives the run's outcome in parts (feeds, triage, note) and names the
note the run itself recorded, or says "no note". A stop at a usage cap during triage is its own outcome,
`stopped`, not a failure. `feed-alert` names the feeds the newest run (real or collect-only) started since then
recorded as failing for the second run in a row, so the script notifies once for each such feed.
"""

import argparse
import json
import plistlib
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weekly_report  # noqa: E402  (a sibling script, not a package)

from zotwise.config import Config, ConfigError  # noqa: E402
from zotwise.discovery.collect import COLLECT, failing_line  # noqa: E402
from zotwise.discovery.outcome import run_outcome  # noqa: E402
from zotwise.discovery.store import open_store_readonly, store_path  # noqa: E402
from zotwise.launch_agents import STOP_GRACE_SECONDS  # noqa: E402

LABEL = "com.zotwise.discovery"
NIGHTLY_LABEL = "com.zotwise.collect"
# `zotwise discovery run` exit codes, as command.py and triage/run.py give them.
WHY_BY_CODE = {2: "claude is not logged in, Zotero did not answer, or the API key failed",
               3: "usage limit reached during triage",
               5: "the library or discovery lock was still held after waiting up to 2 hours per lock"}


def settings(cfg: Config) -> Dict[str, Any]:
    """The folders the script needs and the schedule `[discovery_run]` resolves to, with where it comes from."""
    run = cfg.discovery_run
    return {"data_dir": cfg.data_dir, "zotero_api": (cfg.zotero_api or weekly_report.ZOTERO_API).rstrip("/"),
            "weekday": run.weekday, "time": run.time, "source": run.source_words,
            "collect_nightly": "on" if cfg.discovery_collect_nightly else "off",
            "collect_time": cfg.discovery_collect_time}


def plist(cfg: Config, repo: Path, path: str) -> bytes:
    """The launchd agent: the day and time of `[discovery_run]` (local; launchd counts weekdays from Sunday = 0),
    the repo as working directory, PATH so `uv` and `claude` resolve, stdout and stderr to
    <data_dir>/logs/runs/discovery_launchd.log."""
    run = cfg.discovery_run
    log = str(cfg.data_dir / "logs" / "runs" / "discovery_launchd.log")
    return plistlib.dumps({
        "Label": LABEL,
        # --scheduled: only this start waits at a usage cap; the script typed by hand stops there.
        "ProgramArguments": ["/bin/bash", str(repo / "scripts" / "discovery_run.sh"), "--scheduled"],
        "WorkingDirectory": str(repo),
        "EnvironmentVariables": {"PATH": path},
        "StartCalendarInterval": {"Weekday": run.weekday_number, "Hour": run.hour, "Minute": run.minute},
        "StandardOutPath": log, "StandardErrorPath": log,
        "RunAtLoad": False,
        "ExitTimeOut": STOP_GRACE_SECONDS,
    })


def nightly_plist(cfg: Config, repo: Path, path: str) -> bytes:
    """The nightly collect-only agent: every day at discovery_collect_time (local), the script's --nightly mode,
    output to <data_dir>/logs/runs/collect_launchd.log (one line a night)."""
    hour, minute = (int(x) for x in cfg.discovery_collect_time.split(":"))
    log = str(cfg.data_dir / "logs" / "runs" / "collect_launchd.log")
    return plistlib.dumps({
        "Label": NIGHTLY_LABEL,
        "ProgramArguments": ["/bin/bash", str(repo / "scripts" / "discovery_run.sh"), "--nightly"],
        "WorkingDirectory": str(repo),
        "EnvironmentVariables": {"PATH": path},
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": log, "StandardErrorPath": log,
        "RunAtLoad": False,
        "ExitTimeOut": STOP_GRACE_SECONDS,
    })


def _when(value: str) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.astimezone()


def latest_run(data_dir: Path, since: str) -> Optional[Dict[str, Any]]:
    """The newest run of kind `run` started at or after `since`, with its counts; None when there is none."""
    conn = open_store_readonly(store_path(data_dir))
    if conn is None:
        return None
    start = _when(since)
    try:
        rows = conn.execute("SELECT run_id, start, outcome, counts FROM runs WHERE kind = 'run' "
                            "ORDER BY start DESC").fetchall()
    finally:
        conn.close()
    for r in rows:
        began = _when(r["start"] or "")
        if start is None or (began is not None and began >= start):
            return {"run_id": r["run_id"], "outcome": r["outcome"] or "", "counts": json.loads(r["counts"] or "{}")}
    return None


def feed_alert(data_dir: Path, since: str) -> str:
    """The feeds that failed two runs in a row, as the newest real or collect-only run started at or after `since`
    recorded them; empty when none did (or there is no such run)."""
    conn = open_store_readonly(store_path(data_dir))
    if conn is None:
        return ""
    start = _when(since)
    try:
        rows = conn.execute("SELECT kind, start, counts FROM runs WHERE kind IN ('run', 'dry_run') "
                            "ORDER BY start DESC").fetchall()
    finally:
        conn.close()
    for r in rows:
        began = _when(r["start"] or "")
        if start is not None and (began is None or began < start):
            break
        counts = json.loads(r["counts"] or "{}")
        if r["kind"] == "dry_run" and not counts.get(COLLECT):
            continue        # a true dry run asks nothing and counts nothing
        return "; ".join(failing_line(e) for e in counts.get("failing_twice") or [])
    return ""


def _counts(counts: Dict[str, Any]) -> str:
    """The note's own counts, keyed by its sections: read (paper-triage 0.3.0's one positive verdict), preprint,
    scholar_alert (only when the note has that section), could_not_triage; and the papers added to the library."""
    note = counts.get("note") or {}
    moved = (counts.get("past_notes") or {}).get("moved", 0)
    alerts = f", Scholar Alerts {note['scholar_alert']}" if "scholar_alert" in note else ""
    return (f"read {note.get('read', 0)}, preprints {note.get('preprint', 0)}{alerts}, could not triage "
            f"{note.get('could_not_triage', 0)}, added to library {moved}")


def _parts(run: Dict[str, Any]) -> str:
    """The run's outcome in parts (feeds, triage, note), the note named by the run's own record, then the note's
    counts when there is one: the `runs` row's outcome alone only speaks for the feeds."""
    counts = run.get("counts") or {}
    # The report is made after the run's process has ended: a triage with no record of its own stopped.
    text = run_outcome(run.get("outcome") or "", counts, live=False)["text"]
    return f"{text}: {_counts(counts)}" if counts.get("note") else text


# `zotwise discovery run`'s exit code at a usage cap or limit during triage: by hand the expected stop, not a failure.
USAGE_STOP = 3
# Its exit code for a held lock. With a triage stop recorded, it is the scheduled run that waited for the 5-hour
# window and then could not take its locks back: triage so far is stored, and the run waits to be finished.
LOCK_STOP = 5
# What finishes a run stopped before its note: the fetched papers are already stored.
FINISH_LATER = "run `zotwise discovery triage` later, then `zotwise discovery note`"


def notification(run: Optional[Dict[str, Any]], code: int) -> Dict[str, str]:
    """The notification line and the outcome: ok, stopped (at a usage cap or limit during triage, the expected stop
    of a run started by hand, or locks not taken back after the usage wait) or failed. A run that still wrote a note says both."""
    counts = (run or {}).get("counts") or {}
    if run is not None and code == 0 and counts.get("note"):
        # A triage skipped at a usage cap is no failure; the triage part says it was skipped and why.
        return {"outcome": "ok", "notification": f"Scheduled discovery: {_parts(run)}"}
    if run is None and code == 0:
        # The process ended cleanly but left no `runs` row since the start: not a failure the exit code shows, so
        # it is reported as what it is rather than as "failed ... exited 0".
        return {"outcome": "no_run_row",
                "notification": "Scheduled discovery: no run row found for this run; see its run log"}
    stopped = (counts.get("triage") or {}).get("stopped")
    outcome = (run or {}).get("outcome") or ""
    if code == USAGE_STOP and not outcome.startswith("failed"):
        # The feeds did their part and triage stopped on usage: the run waits to be finished, nothing broke.
        text = f"Scheduled discovery stopped at a usage cap: {stopped or WHY_BY_CODE[USAGE_STOP]}"
        if run is not None:
            text += f" ({_parts(run)})"
        if not counts.get("note"):
            text += f"; {FINISH_LATER}"
        return {"outcome": "stopped", "notification": text}
    if code == LOCK_STOP and stopped and not outcome.startswith("failed"):
        text = f"Scheduled discovery stopped: {stopped}"
        if run is not None:
            text += f" ({_parts(run)})"
        if not counts.get("note"):
            text += f"; {FINISH_LATER}"
        return {"outcome": "stopped", "notification": text}
    reasons: List[str] = []
    if stopped:
        reasons.append(f"triage stopped: {stopped}")
    if outcome.startswith("failed"):
        reasons.append(f"feeds {outcome}")
    if not reasons:
        reasons.append(WHY_BY_CODE.get(code, f"zotwise discovery run exited {code}; see its run log"))
    text = f"Scheduled discovery failed: {'; '.join(reasons)}"
    if run is not None:
        text += f" ({_parts(run)})"
    return {"outcome": "failed", "notification": text}


def _print(pairs: Dict[str, Any]) -> None:
    for key, value in pairs.items():
        sys.stdout.write(f"{key}={str(value).replace(chr(10), ' ')}\n")


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="discovery_report.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("settings")
    p = sub.add_parser("plist")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--path", required=True, help="PATH for the agent")
    p.add_argument("--nightly", action="store_true", help="the nightly collect-only agent")
    n = sub.add_parser("notify")
    n.add_argument("--since", required=True, help="the script's start, ISO")
    n.add_argument("--code", type=int, required=True, help="zotwise discovery run's exit code")
    f = sub.add_parser("feed-alert")
    f.add_argument("--since", required=True, help="the script's start, ISO")
    args = parser.parse_args(argv)
    try:
        cfg = weekly_report.config()
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    if args.cmd == "settings":
        _print(settings(cfg))
    elif args.cmd == "plist":
        make = nightly_plist if args.nightly else plist
        sys.stdout.write(make(cfg, args.repo, args.path).decode("utf-8"))
    elif args.cmd == "feed-alert":
        _print({"alert": feed_alert(cfg.data_dir, args.since)})
    else:
        _print(notification(latest_run(cfg.data_dir, args.since), args.code))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
