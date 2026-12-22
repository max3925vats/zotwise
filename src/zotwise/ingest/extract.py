"""Extracting one paper: copy, repair, one confined session, classification, then the move into out/.

Zotero storage is only ever read: the PDF is copied to <session temp>/<run id>/<key>.pdf (session_tmp),
and any MIME repair happens on that copy. The one call that starts a model session is
`run_claude`; tests pass a fake in its place, so no test ever runs `claude`.

The session runs in the temp folder and writes its JSON there. The runner
moves the JSON into out/<version>/ only after classifying it, and checks that the protected paths
(`protected.py`, out/ among them) are unchanged across the session: a write there is detected, the
paper fails and the run stops.
"""

import hashlib
import json
import logging
import os
import signal
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from pypdf import PdfReader

from .. import sessions
from ..config import DEFAULT_EFFORT
from ..logs.slim import slim_after_session
from ..preflight import PreflightError, read_bytes
from ..render.errors import RenderError
from ..render.passes import check_record
from .own_writes import sha256_of
from .protected import CHANGED, Watch, data_paths, shown, wrote
from .input_items import IngestInput, finish, prepare, schema_for
from .input_modes import MIXED, PDF, coverage_gap, pages_read
from .pages_read import gap_reason
from .queue import Candidate, json_state, read_record
from .skill import SKILL_DIR, build_command, install_skill
from .tools import EXTRACT_TOOLS, transcript_warning, wrote_outside
from .transcript import AUTH_FAILED, TIMEOUT_EVENT, is_fallback_line, read_transcript, replied_failed, setup_warning
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)

OK, FAILED, MODEL_MISMATCH, USAGE_LIMIT = "ok", "failed", "model_mismatch", "usage_limit"
# Anthropic's safety check stopped the session. Not a failure: it is about one paper, not the pipeline.
REFUSED = "refused"
# A PDF missing or unreadable at copy time skips the paper for this run, uncounted.
SKIPPED = "skipped"
# The attachment gate held the paper before its session (the PDF is not the paper).
# Not a failure; no session is spent and no extraction row is written.
WRONG_PDF = "wrong_pdf"
# `claude` is not logged in. Not a failure; the run stops with exit 2.
AUTH = AUTH_FAILED

# (argv, working directory, transcript path) -> exit code. The transcript gets stdout and stderr.
Extractor = Callable[[List[str], Path, Path], int]
# (item key, the file the skill would read) -> (outcome, title score), or None when not
# checked. Only `title_not_found` holds the paper.
Gate = Callable[[str, Path], Optional[Tuple[str, Optional[float]]]]
GATE_HOLDS = "title_not_found"


# No automatic switch to another model after a refusal: another model runs only when zotwise starts one.
# Claude Code documents this environment variable as turning off its automatic model switch when a safety classifier
# flags a request; `--fallback-model` is separate (overload, not refusals). The stream is watched too, so a switch that
# happens all the same stops the session.
NO_REFUSAL_FALLBACK = {"CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1"}
# The stop rule (the driver's and the experiments'): this many consecutive failures stop a run. Here, not in
# the driver, so experiments read it without importing the whole ingest.
STOP_AFTER_FAILURES = 3
STOP_GRACE = sessions.STOP_GRACE     # seconds a stopped session gets to exit after SIGTERM before it is killed


def run_claude(argv: List[str], cwd: Path, log_path: Path) -> int:
    """Start one headless session. A fresh process per paper, never --continue or --resume,
    so no paper sees another's context (the lab runner's rule).

    The stream is copied to the transcript line by line as it arrives. At the first `model_refusal_fallback`
    event the session is stopped: what the fallback model would write is never used. The event
    stays in the transcript, so classification reads the session as refused. Every session type (ingest,
    experiment, consolidate, summaries, equations, triage) starts through here.

    The session runs in a process group of its own and is registered as live, so a Ctrl-C or a stop of
    the whole run reaches every process it started. It gets `session_timeout_minutes` (sessions.current()); then the
    group gets SIGTERM, SIGKILL after STOP_GRACE, the transcript is kept and ends with a TIMEOUT_EVENT line, and the
    item fails with `timed out after N minutes`."""
    env = {**os.environ, **NO_REFUSAL_FALLBACK}
    minutes = sessions.current().timeout_minutes
    if sessions.stopping():
        # The run is stopping: a worker that reaches this after the stop starts no session.
        log_path.write_text("zotwise: the run was stopping; no session started\n", encoding="utf-8")
        return STOPPED_EXIT
    timed_out = threading.Event()
    with log_path.open("wb") as fh:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                start_new_session=True)
        sessions.register(proc)
        stoppers: List[threading.Timer] = []

        def time_out() -> None:
            timed_out.set()
            stoppers.append(sessions.stop_group(proc, STOP_GRACE))

        clock = threading.Timer(minutes * 60, time_out) if minutes and minutes > 0 else None
        if clock is not None:
            clock.daemon = True
            clock.start()
        try:
            code = _copy_stream(proc, fh)
            if timed_out.is_set():
                fh.write((json.dumps({"type": TIMEOUT_EVENT, "minutes": _minutes(minutes)}) + "\n").encode())
                return TIMEOUT_EXIT
            return code
        finally:
            for t in [clock, *stoppers]:
                if t is not None:
                    t.cancel()
            # Ctrl-C or a signal while the session runs: it never outlives the runner, nor does anything it started.
            if proc.poll() is None:
                sessions.signal_group(proc, signal.SIGKILL)
                proc.wait()
            sessions.unregister(proc)


TIMEOUT_EXIT = 124        # the exit code a timed-out session reports (as timeout(1) does)
STOPPED_EXIT = 125        # no session started: the run was stopping


def _minutes(minutes: float) -> Any:
    return int(minutes) if float(minutes).is_integer() else minutes


def _copy_stream(proc: "subprocess.Popen[bytes]", fh: Any) -> int:
    assert proc.stdout is not None
    timer: Optional[threading.Timer] = None
    try:
        for line in proc.stdout:
            fh.write(line)
            if timer is None and is_fallback_line(line):
                fh.flush()
                # A session that ignores SIGTERM is killed; reading on keeps the pipe drained until it exits.
                timer = sessions.stop_group(proc, STOP_GRACE)
        return proc.wait()
    finally:
        if timer is not None:
            timer.cancel()


def utc_stamp(now: Optional[datetime] = None) -> str:
    """Compact UTC timestamp for file names and run ids: 20261013T091500Z."""
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def set_aside(path: Path, folder: str, suffix: str, version_dir: Optional[Path] = None) -> Path:
    """Move a JSON to <version dir>/<folder>/<key>.<suffix>.json. Never overwrites, never deletes.
    `version_dir` defaults to the JSON's own folder; a JSON still in the temp folder names it."""
    dest_dir = (version_dir or path.parent) / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{path.stem}.{suffix}.json"
    n = 1
    while dest.exists():
        n += 1
        dest = dest_dir / f"{path.stem}.{suffix}-{n}.json"
    path.rename(dest)
    return dest


@dataclass
class Outcome:
    """One paper's result, for state, the run log and the report."""

    item_key: str
    outcome: str
    reason: Optional[str] = None
    served: List[str] = field(default_factory=list)
    sha256_zotero: Optional[str] = None
    sha256_read: Optional[str] = None
    repaired: bool = False
    pages: Optional[int] = None             # passed as pages=<N>; None when the file could not be counted
    extracted_at: Optional[str] = None
    json_path: Optional[str] = None
    exit_code: Optional[int] = None
    limit_text: Optional[str] = None
    setup_warning: Optional[str] = None     # the user's own Claude Code setup showed up
    tool_warning: Optional[str] = None      # a tool outside the session's list was offered or used
    seconds: float = 0.0
    protected_changed: List[str] = field(default_factory=list)   # protected paths changed during the session
    # The result event's tokens, turns and cost (transcript.USAGE_FIELDS), None where it reports none.
    usage: Dict[str, Any] = field(default_factory=dict)
    # The attachment gate's outcome and title score, None when it did not run.
    gate: Optional[str] = None
    gate_score: Optional[float] = None
    # Input modes: the Markdown copy's hash and line count, and the PDF pages a
    # `mixed` session read. None and empty in the `pdf` mode.
    md_sha256: Optional[str] = None
    md_lines: Optional[int] = None
    pdf_pages_read: List[int] = field(default_factory=list)


@dataclass(frozen=True)
class Context:
    run_id: str
    data_dir: Path
    version: str
    model: str
    extractor: Extractor = run_claude
    effort: str = DEFAULT_EFFORT            # passed as --effort
    # Where the session's skill is copied from (an experiment's --skill-dir; the pinned copy otherwise).
    skill_dir: Optional[Path] = None
    # An experiment keeps its JSON and transcript under its own folder. None is ingest's places:
    # out/<version>/<key>.json and logs/<version>/<key>.log; the session folder is <session temp>/<run id>/.
    places: Optional[Callable[[str], Tuple[Path, Path]]] = None     # item key -> (final JSON, transcript)
    tmp_root: Optional[Path] = None
    # With several sessions at once each paper gets <run id>/<key>/, as a paper's folder is deleted
    # when it ends. False keeps one <run id>/ folder.
    item_tmp: bool = False
    # The paths a session may not change; None is data/'s part of the list (the vault folders
    # come from config, which the driver and experiments pass in).
    protected: Optional[Tuple[Path, ...]] = None
    # The attachment gate, run on the repaired temp copy before the session. None (as in
    # experiments, and while the title threshold is unset) runs no gate.
    gate: Optional[Gate] = None
    # Input modes: `pdf` (ingest), `md` or `mixed`; the docling Markdown per item key
    # for the other two; the skill's own frontmatter name, which the session loads and invokes it by.
    input_mode: str = PDF
    md_paths: Optional[Mapping[str, str]] = None
    skill_name: str = "paper-extract"
    # Set by ingest when `extract_input` is not `pdf`, None in
    # experiments and in the default path. It turns on input_items' fallback to `pdf`, the `mixed` excerpt and
    # the record's `source.input`.
    ingest: Optional[IngestInput] = None
    # keep_full_transcripts from config; True (no slimming) unless the run passes config's value.
    keep_full_transcripts: bool = True

    def paths(self, key: str) -> Tuple[Path, Path, Path]:
        """(temp folder, final JSON, transcript) for one paper."""
        tmp = (self.tmp_root or session_tmp(self.data_dir)) / self.run_id
        if self.item_tmp:
            tmp = tmp / key
        if self.places is not None:
            return (tmp, *self.places(key))
        return tmp, self.data_dir / "out" / self.version / f"{key}.json", \
            self.data_dir / "logs" / self.version / f"{key}.log"


def _prepare(c: Candidate, tmp: Path, out: Outcome) -> Optional[Path]:
    """Copy and, if MIME-wrapped, repair in temp. Returns the file the skill reads, or None when the
    paper does not run: skipped when the Zotero file cannot be copied, failed when the repair fails."""
    pdf = tmp / f"{c.item_key}.pdf"
    try:
        if not c.pdf_path:
            raise FileNotFoundError("no PDF path")
        shutil.copyfile(c.pdf_path, pdf)
    except OSError as exc:
        # An input problem, not the paper's fault: no failure is counted.
        out.outcome, out.reason = SKIPPED, f"PDF missing or unreadable at copy: {type(exc).__name__}: {exc}"
        return None
    out.sha256_zotero = sha256_file(pdf)
    data = pdf.read_bytes()
    try:
        repaired = read_bytes(data)
    except PreflightError as exc:
        out.outcome, out.reason = FAILED, f"preflight: {exc}"
        return None
    if repaired is not data:
        pdf.write_bytes(repaired)
        out.repaired = True
    out.sha256_read = sha256_file(pdf)
    out.pages = count_pages(pdf, c.item_key)
    return pdf


def count_pages(pdf: Path, key: str) -> Optional[int]:
    """Page count of the file the skill will read, or None. Never a guess: when the
    library cannot count it, `pages` is left out of the invocation and the skill counts as it reads."""
    try:
        n = len(PdfReader(pdf).pages)
    # A parser on arbitrary bytes can raise almost anything; any failure here only means "not counted".
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s: page count failed, pages left out: %s: %s", key, type(exc).__name__, exc)
        return None
    return n if n > 0 else None


def _keep_previous_log(log: Path) -> None:
    # A retry or rerun writes the same <key>.log; the earlier transcript is kept beside it.
    if log.exists():
        log.rename(log.with_name(f"{log.stem}.{utc_stamp()}.log"))


def classify(key: str, model: str, json_path: Path, log_text: str, out: Outcome, mode: str = PDF,
             attached: int = 0, schema: Optional[str] = None) -> None:
    """The session's outcome, from the transcript, the exit code and the JSON in the temp folder. Moves
    nothing; `settle` does that once the outcome is known. `mode` is the input mode; `attached` the
    page count of ingest's `mixed` excerpt (0 when the session has the whole PDF); `schema` the
    `source.schema_version` `finish` will write, so the schema check reads the same version."""
    if out.exit_code == STOPPED_EXIT:
        # No session ran: the run was stopping when this worker reached it. Nothing about the paper, so uncounted.
        out.outcome, out.reason = SKIPPED, "the run was stopping; no session started"
        return
    t = read_transcript(log_text)
    if mode == MIXED:
        out.pdf_pages_read = pages_read(t, key, attached or out.pages)
    out.served = t.served
    out.usage = t.usage
    out.setup_warning = setup_warning(t)
    out.tool_warning = transcript_warning(t, EXTRACT_TOOLS)
    exists, parses = json_state(json_path)
    claimed = None
    if parses:
        source = (read_record(json_path) or {}).get("source")
        claimed = source.get("item_key") if isinstance(source, dict) else None
    if t.refusal is not None:
        # Refused whatever the skill replied or wrote; a JSON left behind goes to _invalid/.
        out.outcome, out.reason = REFUSED, t.refusal
        return
    failed_reply = replied_failed(t)
    clean = t.clean(out.exit_code)
    if t.auth is not None and not clean:
        # About the login, not the paper. It stays queued; a partial JSON is set aside.
        out.outcome, out.reason, out.limit_text = AUTH, "not logged in", t.auth
        return
    if parses and claimed == key and failed_reply is None and clean:
        schema_error = _schema_error(key, json_path, schema)
        if schema_error is not None:
            # A JSON the renderer would refuse is failed, not kept: kept, it would fail every render after it.
            out.outcome, out.reason = FAILED, f"schema check: {schema_error}"
            return
        # The JSON must carry exactly the hash it was given. A wrong one would make
        # the paper read as changed on every run and queue it again forever; failing it lets the hold stop it.
        if out.sha256_read is not None and _claimed_hash(json_path) != out.sha256_read:
            out.outcome, out.reason = FAILED, "pdf_sha256 is not the hash given"
            return
        # The session's Read calls must cover every page of its PDF; in the Markdown input modes, every line of
        # the Markdown instead.
        gap = coverage_gap(t, key, mode, out.pages, out.md_lines)
        if gap is None and attached:
            # Ingest's `mixed` session must also read every page of its excerpt.
            gap = gap_reason(t, f"{key}.pdf", attached)
        if gap is not None:
            out.outcome, out.reason = FAILED, gap
            return
        # Lab check_model: anything but the pinned model alone, including no model reported.
        out.outcome = OK if t.served == [model] else MODEL_MISMATCH
        if out.outcome == MODEL_MISMATCH:
            out.reason = f"asked for {model}, served by {', '.join(t.served) or 'nothing reported'}"
        return
    out.outcome = FAILED
    if failed_reply is not None:
        out.reason = failed_reply
    elif t.limit and not (parses and clean):
        # A usage limit stops the run but is not a failure: the paper stays queued. A partial JSON is set aside.
        out.outcome, out.reason, out.limit_text = USAGE_LIMIT, "usage or rate limit", t.limit
    elif not clean:
        # A JSON from a session that ended in an error is failed.
        out.reason = t.ending(out.exit_code)
    elif not exists:
        out.reason = f"no JSON written (exit {out.exit_code})"
    elif not parses:
        out.reason = "invalid JSON"
    else:
        out.reason = f"item key mismatch: source.item_key {claimed!r}"


def _claimed_hash(json_path: Path) -> Optional[str]:
    source = (read_record(json_path) or {}).get("source")
    sha = source.get("pdf_sha256") if isinstance(source, dict) else None
    return sha if isinstance(sha, str) else None


def _schema_error(key: str, json_path: Path, schema: Optional[str] = None) -> Optional[str]:
    """Pass B's own field checks (render.passes.check_record), not a copy; None when they pass. `schema`, when
    given, is checked as the record's `source.schema_version`, which `finish` writes only after classification."""
    record = read_record(json_path) or {}
    source = record.get("source")
    if schema is not None and isinstance(source, dict):
        record = {**record, "source": {**source, "schema_version": schema}}
    try:
        check_record(record, key)
    except RenderError as exc:
        return str(exc)
    return None


def settle(out: Outcome, tmp_json: Path, final: Path) -> None:
    """Move the session's JSON: into out/<version>/ when it is kept (ok, model mismatch), else to
    _invalid/ so the no-valid-JSON rule never blocks the retry. Never overwrites."""
    if not tmp_json.exists():
        return
    if out.outcome in (OK, MODEL_MISMATCH):
        if final.exists():
            out.outcome, out.reason = FAILED, f"{final.name} appeared in out/ during the session"
        else:
            final.parent.mkdir(parents=True, exist_ok=True)
            # The bytes the run puts in out/, hashed before they land, are what excuses the change.
            wrote(final, sha256_of(tmp_json))
            os.rename(tmp_json, final)
            out.json_path = str(final)
            return
    moved = set_aside(tmp_json, "_invalid", utc_stamp(), final.parent)
    if out.outcome not in (USAGE_LIMIT, AUTH):
        out.reason = f"{out.reason}; JSON moved to {moved.parent.name}/{moved.name}"


@dataclass
class Pending:
    """What `complete` needs once a session is classified: the temp folder, the JSON in it, where it goes, whether it
    is moved at all (False for a paper that never ran), and when the paper started."""

    tmp: Path
    tmp_json: Path
    final: Path
    started: float
    settle: bool = False


def extract_one(c: Candidate, ctx: Context) -> Outcome:
    """Run one paper end to end. The temp folder is deleted on every outcome, a signal included."""
    out, pending = extract_session(c, ctx)
    return complete(out, pending)


def extract_session(c: Candidate, ctx: Context) -> Tuple[Outcome, Pending]:
    """Everything up to the move into out/: copy, gate, session, classification. A worker thread runs this when
    several sessions run at once; the parent then calls `complete`, so only it writes out/."""
    out = Outcome(item_key=c.item_key, outcome=FAILED)
    tmp, final, log = ctx.paths(c.item_key)
    watched = ctx.protected if ctx.protected is not None else data_paths(ctx.data_dir)
    tmp_json = tmp / f"{c.item_key}.json"
    pending = Pending(tmp, tmp_json, final, time.monotonic())
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        if final.exists():
            # Eligibility moved invalid JSONs and rerun moved the old one; anything left is never overwritten. That
            # says nothing about the paper, so it is skipped (uncounted toward a hold), not failed.
            out.outcome, out.reason = SKIPPED, f"{final} already exists"
            return out, pending
        pdf = _prepare(c, tmp, out)
        if pdf is None:
            return out, pending
        if ctx.gate is not None and (result := ctx.gate(c.item_key, pdf)) is not None:
            out.gate, out.gate_score = result
            if out.gate == GATE_HOLDS:
                out.outcome, out.reason = WRONG_PDF, f"attachment gate: title score {out.gate_score} on PDF pp. 1-2"
                return out, pending
        given = prepare(c.item_key, pdf, tmp, ctx, out)
        if given is None:
            return out, pending
        item = given.ctx        # the item's own mode and skill (ingest may fall back to `pdf`)
        install_skill(tmp, item.skill_dir or SKILL_DIR, item.skill_name)
        log.parent.mkdir(parents=True, exist_ok=True)
        _keep_previous_log(log)
        out.extracted_at = utc_iso()
        argv = build_command(given.path, tmp_json, ctx.model, out.sha256_read or "", out.extracted_at, c.item_key,
                             tmp, ctx.effort, out.pages, item.skill_name, given.extra)
        watch = Watch.start(watched, ctx.data_dir)
        out.exit_code = ctx.extractor(argv, tmp, log)
        verdict = watch.finish()
        out.protected_changed = verdict.changed
        if verdict.warning:
            logger.warning("%s: %s", c.item_key, verdict.warning)
        log_text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        classify(c.item_key, ctx.model, tmp_json, log_text, out, item.input_mode, len(given.attached),
                 schema_for(given))
        outside = wrote_outside(log, tmp)
        if outside is not None:
            out.outcome, out.reason = FAILED, outside
        if out.protected_changed:
            out.outcome, out.reason = FAILED, f"{CHANGED}: {shown(out.protected_changed)}"
        if ctx.ingest is not None and out.outcome in (OK, MODEL_MISMATCH):
            finish(tmp_json, log, given)
        # Classified and finished: nothing in this run reads the transcript again.
        slim_after_session(log, ctx.keep_full_transcripts)
        pending.settle = True
        return out, pending
    except OSError as exc:
        out.outcome, out.reason = FAILED, f"{type(exc).__name__}: {exc}"
        return out, pending
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def complete(out: Outcome, pending: Pending) -> Outcome:
    """Move the session's JSON (settle) and delete the temp folder on every outcome, a signal included."""
    try:
        if pending.settle:
            settle(out, pending.tmp_json, pending.final)
    except OSError as exc:
        out.outcome, out.reason = FAILED, f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(pending.tmp, ignore_errors=True)
        out.seconds = round(time.monotonic() - pending.started, 1)
    return out
