"""`zotwise mcp --control`: the control tool server a chat uses, apart from the ask server.

A chat may look (status, the actions, jobs and their logs, holds, the latest notes, doctor) and dry-run; it never
starts or stops a run. So there is no start or stop tool at all, every tool is marked read-only, and `dry_run`
goes through the same start check as the app with caller "chat" and no Batch API, which refuses any action that
is not read-only and names where to start it instead.

stdout belongs to the MCP protocol, so nothing here prints.
"""

from typing import Any, Callable, Dict, List

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from ..config import Config
from . import jobs as jobs_mod
from . import status as status_mod
from .actions import actions as all_actions
from .actions import groups

__all__ = ["INSTRUCTIONS", "NAME", "build_control_server"]

NAME = "zotwise-control"
INSTRUCTIONS = (
    "Tools to see the state of the user's zotwise (the research library pipeline) and to dry-run its actions. "
    "status() is one snapshot: locks, running jobs, the last weekly and discovery runs, usage, papers waiting and on "
    "hold, concepts, discovery, schedules and the latest notes. actions() lists what a chat may dry-run, with "
    "each one's help and parameters; dry_run(action, params) runs one of them to its end and returns its output; "
    "it changes nothing the library or the runs depend on and records no job; a dry run that does work keeps its "
    "own run log in data/logs/runs/, and read-only commands keep none. A chat only "
    "looks and dry-runs: real runs, and anything that writes, costs money or starts model work, are started by "
    "the user from the zotwise app or a terminal. When the user asks for one, say which action and parameters "
    "to start there. holds() says why papers are held and which action clears each; report() returns the last "
    "weekly or discovery run's own note (or why there is none); doctor() checks the install. Before explaining a number from status(), read its entry in "
    "the snapshot's describe block, and never state a cause no field states: for example, do not say a fallback "
    "model was used unless a field says so. A usage window with pct null means no reading for that window's "
    "current period (it reset since the reading, or the reading is stale or missing), not 0 percent; give the "
    "usage log's age (usage.from_log.age_hours: when the log was last written) whenever you state a usage number.")
_READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def _call(fn: Callable[[], Any], tool: str) -> Any:
    """Any fault reaches the chat as one line naming it, never a bare "Error executing tool"."""
    try:
        return fn()
    except ToolError:
        raise
    except Exception as exc:   # every fault, named, so a failed call is never silent
        raise ToolError(f"{tool} failed: {type(exc).__name__}: {' '.join(str(exc).split())}. This is a fault in "
                        "the control server, not in the request; tell the user.") from None


def _doctor() -> Dict[str, Any]:
    from ..doctor.command import as_json, run_checks
    from ..doctor.checks import Probes
    return as_json(run_checks(False, Probes()))


def _report(cfg: Config, kind: str) -> Dict[str, Any]:
    if kind not in ("weekly", "discovery"):
        raise ToolError("report kind is weekly or discovery")
    notes = status_mod.notes(cfg)
    key = "weekly" if kind == "weekly" else "sunday"
    path = notes[key]
    if path is None:
        return {"schema": 1, "kind": kind, "path": None, "text": None, "why": notes.get(f"{key}_state")}
    from pathlib import Path
    return {"schema": 1, "kind": kind, "path": path, "text": Path(path).read_text(encoding="utf-8", errors="replace")}


def build_control_server(cfg: Config) -> MCPServer:
    server = MCPServer(NAME, instructions=INSTRUCTIONS)

    @server.tool(annotations=_READ)
    def status() -> Dict[str, Any]:
        """One snapshot of zotwise's state; each section is {"ok": true, "value": ...} or {"ok": false, "error"}."""
        return _call(lambda: status_mod.snapshot(cfg), "status")

    @server.tool(annotations=_READ)
    def actions() -> Dict[str, Any]:
        """The actions a chat may dry-run, by group, each with its help and parameters."""
        def listed() -> Dict[str, Any]:
            chat = [a.describe() for a in all_actions() if a.chat]
            return {"schema": 1, "groups": [g.__dict__ for g in groups()], "actions": chat}
        return _call(listed, "actions")

    @server.tool(annotations=_READ)
    def jobs(limit: int = 20) -> Dict[str, Any]:
        """Every control job, newest first, with its state and exit code: those started from the app or a terminal
        with `control start`, running or ended."""
        return _call(lambda: {"schema": 1, "jobs": jobs_mod.jobs(cfg, max(1, min(limit, 200)))}, "jobs")

    @server.tool(annotations=_READ)
    def job_log(job_id: str, lines: int = 50) -> Dict[str, Any]:
        """The last lines of one control job's log."""
        def read() -> Dict[str, Any]:
            text = jobs_mod.job_log(cfg, job_id, max(1, min(lines, 2000)))
            if text is None:
                raise ToolError(f"no control job {job_id!r}; jobs() lists them")
            got: List[str] = text.splitlines()
            return {"schema": 1, "job": job_id, "lines": got}
        return _call(read, "job_log")

    @server.tool(annotations=_READ)
    def holds() -> Dict[str, Any]:
        """Every hold and refusal, with its reason and the action that clears it."""
        return _call(lambda: {"schema": 1, **status_mod.holds(cfg)}, "holds")

    @server.tool(annotations=_READ)
    def report(kind: str) -> Dict[str, Any]:
        """The latest weekly ("weekly") or discovery run ("discovery") note, its path and text."""
        return _call(lambda: _report(cfg, kind), "report")

    @server.tool(annotations=_READ)
    def doctor() -> Dict[str, Any]:
        """Is this install ready: one result per check (ok, warn, fail or skipped) and the summary."""
        return _call(_doctor, "doctor")

    @server.tool(annotations=_READ)
    def dry_run(action: str, params: Dict[str, Any] | None = None) -> Dict[str, Any]:
        """Run one action a chat may run (actions() lists them: read-only actions and dry runs) and return its
        outcome and output, a long one too (it runs to its end and records no job). It changes no store, note or
        setting and writes no job record or action log line; a dry run that does work keeps only its own run log
        under data/logs/runs/, and a read-only command keeps none. Any other action is refused, naming where the
        user starts it."""
        return _call(lambda: jobs_mod.start(cfg, action, params or {}, "chat", allow_batch=False,
                                            record=False).as_dict(), "dry_run")

    return server
