"""Where control keeps its jobs and its action log, and how a job's state is read back.

A long job is a detached process group led by a small wrapper (`control/wrapper.py`) that writes the command's
exit code to `<job id>.exit` when it ends. Its record, `<data_dir>/control/jobs/<job id>.json`, never changes after
the start; the state is computed on reading: running while the recorded pid lives with the start time recorded for
it (so a reused pid is never taken for the job), finished once the exit file exists or the process is gone.
"""

import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .results import job_result

__all__ = ["JOB_ID", "KEEP_DAYS", "Job", "actions_log", "append_action", "exit_path", "job_dir", "job_log_path",
           "list_jobs", "load_job", "process_start", "prune_actions", "save_job", "stop_path"]

JOB_ID = re.compile(r"^[0-9]{8}T[0-9]{4}Z-[a-z0-9_.]{1,64}(-[0-9]{1,3})?$")
KEEP_DAYS = 90


def job_dir(data_dir: Path) -> Path:
    return data_dir / "control" / "jobs"


def log_dir(data_dir: Path) -> Path:
    return data_dir / "logs" / "control"


def job_log_path(data_dir: Path, job_id: str) -> Path:
    return log_dir(data_dir) / f"{job_id}.log"


def exit_path(data_dir: Path, job_id: str) -> Path:
    return job_dir(data_dir) / f"{job_id}.exit"


def stop_path(data_dir: Path, job_id: str) -> Path:
    """Written by a stop before it signals, for a wrapper that has not started its command yet."""
    return exit_path(data_dir, job_id).with_suffix(".stop")


def actions_log(data_dir: Path) -> Path:
    return log_dir(data_dir) / "actions.jsonl"


def process_start(pid: int) -> Optional[str]:
    """The process's start time as `ps` prints it, or None when there is no such process. Compared with the
    recorded one, it tells the job's process from a later one that reused its pid."""
    try:
        done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
                              check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = " ".join(done.stdout.split())
    return text or None


class Job:
    """One job record with its computed state."""

    def __init__(self, data_dir: Path, record: Dict[str, Any]) -> None:
        self.data_dir = data_dir
        self.record = record
        self.id: str = record["id"]

    @property
    def exit_code(self) -> Optional[int]:
        try:
            return int(exit_path(self.data_dir, self.id).read_text().strip())
        except (OSError, ValueError):
            return None

    @property
    def ended(self) -> Optional[str]:
        try:
            stamp = exit_path(self.data_dir, self.id).stat().st_mtime
        except OSError:
            return None
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")

    @property
    def running(self) -> bool:
        if exit_path(self.data_dir, self.id).exists():
            return False
        pid, started = self.record.get("pid"), self.record.get("process_start")
        return isinstance(pid, int) and started is not None and process_start(pid) == started

    @property
    def state(self) -> str:
        if self.running:
            return "running"
        return "finished" if self.exit_code is not None else "ended"

    def describe(self) -> Dict[str, Any]:
        keep = ("id", "action", "params", "argv", "caller", "pid", "pgid", "started", "allow_batch", "log")
        state, code = self.state, self.exit_code
        result, why = job_result(state == "running", code)
        return {**{k: self.record.get(k) for k in keep}, "state": state, "exit_code": code,
                "ended": self.ended, "result": result, "result_why": why}


def save_job(data_dir: Path, record: Dict[str, Any]) -> None:
    folder = job_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{record['id']}.json.tmp"
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    os.replace(tmp, folder / f"{record['id']}.json")


def load_job(data_dir: Path, job_id: str) -> Optional[Job]:
    """The job, or None for an id that is malformed or not a control job's."""
    if not JOB_ID.match(job_id):
        return None
    try:
        record = json.loads((job_dir(data_dir) / f"{job_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return Job(data_dir, record) if isinstance(record, dict) and record.get("id") == job_id else None


def list_jobs(data_dir: Path, limit: int = 20) -> List[Job]:
    """The newest jobs first (job ids start with their UTC time, so they sort by it)."""
    folder = job_dir(data_dir)
    if not folder.is_dir():
        return []
    ids = sorted((p.stem for p in folder.glob("*.json") if JOB_ID.match(p.stem)), reverse=True)
    jobs = (load_job(data_dir, i) for i in ids[:max(limit, 0)])
    return [j for j in jobs if j is not None]


def append_action(data_dir: Path, entry: Dict[str, Any]) -> None:
    """One line of the action log; a log that cannot be written never stops the action."""
    path = actions_log(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def prune_actions(data_dir: Path, now: datetime) -> None:
    """Drop action log lines older than KEEP_DAYS. Lines that do not parse are kept, not lost."""
    path = actions_log(data_dir)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    cutoff = now - timedelta(days=KEEP_DAYS)
    kept = [line for line in lines if not _older(line, cutoff)]
    if len(kept) == len(lines):
        return
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")
    os.replace(tmp, path)


def _older(line: str, cutoff: datetime) -> bool:
    try:
        when = datetime.fromisoformat(json.loads(line)["time"])
    except (ValueError, KeyError, TypeError):
        return False
    return when < cutoff
