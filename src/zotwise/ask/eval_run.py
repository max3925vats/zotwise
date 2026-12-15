"""`zotwise ask eval`: ask ask-library the evaluation questions headless, on the subscription
only, and keep every answer with its stream.

The run takes the library lock for its whole length, so the corpus, notes and hubs are one build for every
question, and records that build. It never starts a session between Tuesday 18:00 and Wednesday 06:00 local
time (the weekly run's window, as for the other model runs). One session per question through the session pool;
a follow-up runs after its first question, resuming that session. A refusal, timeout or failure is the
question's outcome and the run goes on; a usage limit or a lost login ends it, the rest marked not run (a later
run with `--only` finishes them). Outputs go to `data/ask_eval/<name>/`; an existing name is refused.
"""

import logging
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, TextIO, Tuple

from .. import sessions, usage
from ..config import DEFAULT_CONSOLIDATE_MODEL, Config
from ..console import alert, item, progress, run_console, run_id_for, say, verbose_now
from ..console import result as result_out
from ..run_lines import result_line, start_line, usage_line
from ..experiment.plan import skill_hash
from ..ingest.extract import Extractor, run_claude, utc_iso
from ..lock import LIBRARY, LockHeld, held_by, lock_path, locks
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE
from .common import Refusal, connect_ro
from .eval_report import write_report
from .eval_session import (AUTH, MCP_FILE, NOT_RUN, OK, SKIPPED, USAGE_LIMIT, Answer, ask, build_command,
                           prepare_folder, shown)
from .eval_set import EvalSetError, Question, load_questions, parse_only, run_order, select
from .eval_store import QUESTIONS_COPY, RunFiles

logger = logging.getLogger(__name__)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
WINDOW = "the weekly run window (Tuesday 18:00 to Wednesday 06:00) is kept free"


@dataclass(frozen=True)
class Options:
    name: str
    questions_file: Optional[Path] = None
    skill_dir: Optional[Path] = None
    only: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    workers: Optional[int] = None
    five_hour_max: Optional[float] = None
    weekly_max: Optional[float] = None
    dry_run: bool = False


@dataclass(frozen=True)
class Plan:
    questions_file: Path
    skill_dir: Path
    model: str
    model_from: str
    effort: str
    effort_from: str
    questions: List[Question]
    added: List[int]


def in_weekly_window(now: datetime) -> bool:
    """18:00 Tuesday to 06:00 Wednesday, local time (scripts/auto_usage.py `ingest_window`)."""
    return (now.weekday() == 1 and now.hour >= 18) or (now.weekday() == 2 and now.hour < 6)


def run_dir(cfg: Config, name: str) -> Path:
    return cfg.data_dir / "ask_eval" / name


def plan(cfg: Config, opts: Options) -> Plan:
    """The run's settings, each from its option, else its config key, else its default.

    Raises:
        EvalSetError: A path is set nowhere, the questions file is bad, the skill folder lacks SKILL.md, or the
            name cannot be a folder name.
    """
    if not _NAME.match(opts.name):
        raise EvalSetError(f"--name {opts.name!r}: use letters, digits, dot, dash and underscore")
    qfile, skill = opts.questions_file or cfg.ask_eval_file, opts.skill_dir or cfg.ask_skill_dir
    if qfile is None or skill is None:
        raise EvalSetError("no questions file or skill folder: set ask_eval_file and ask_skill_dir in config.toml, "
                           "or pass --questions-file and --skill-dir")
    if not (skill / "SKILL.md").is_file():
        raise EvalSetError(f"{skill} has no SKILL.md")
    chosen, added = select(load_questions(qfile), parse_only(opts.only))
    model, model_from = ((opts.model, "--model") if opts.model else (cfg.ask_model, "ask_model") if cfg.ask_model
                         else (cfg.model, "model") if cfg.model else (DEFAULT_CONSOLIDATE_MODEL, "default"))
    effort, effort_from = ((opts.effort, "--effort") if opts.effort else (cfg.ask_effort, "ask_effort")
                           if cfg.ask_effort else (cfg.effort, "effort"))
    return Plan(qfile, skill, model, model_from, effort, effort_from, chosen, added)


def session_settings(cfg: Config, opts: Options) -> Tuple[sessions.Settings, str]:
    """The pool's settings and the line saying the workers and the usage caps in force, each with where
    it came from. The caps are always checked: `[usage.ask_eval]`, else `[usage]`, else built-in,
    the options winning; both at 100 turn the check off."""
    settings = sessions.settings_for(cfg, "ask_eval", opts.workers, opts.five_hour_max, opts.weekly_max)
    if settings.usage_check() is None:
        return settings, f"workers {settings.workers}, no usage check"
    rule = settings.thresholds or usage.Thresholds()
    return settings, (f"workers {settings.workers}, five-hour max {rule.five_hour_max:g}% "
                      f"({rule.five_hour_source}), weekly max {rule.weekly_max:g}% ({rule.weekly_source})")


def skill_commit(folder: Path) -> Optional[str]:
    """The skill folder's last commit, with `+changes` when it has uncommitted changes; None outside git."""
    try:
        head = subprocess.run(["git", "-C", str(folder), "log", "-1", "--format=%h", "--", "."],
                              capture_output=True, text=True, timeout=30)
        dirty = subprocess.run(["git", "-C", str(folder), "status", "--porcelain", "--", "."],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if head.returncode != 0 or not head.stdout.strip():
        return None
    return head.stdout.strip() + ("+changes" if dirty.stdout.strip() else "")


def corpus_build(cfg: Config) -> Dict[str, Optional[str]]:
    """The corpus database's build time and schema version.

    Raises:
        Refusal: When the database is missing (every tool would refuse) or has no meta table (a build that
            never finished, or an older layout).
    """
    conn = connect_ro(cfg.corpus_db_path)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('built_at', 'schema_version')"))
    except sqlite3.OperationalError as exc:
        raise Refusal(f"{cfg.corpus_db_path} cannot be read ({exc}): run `zotwise db build`") from None
    finally:
        conn.close()
    return {"built_at": meta.get("built_at"), "schema_version": meta.get("schema_version")}


def _first(q: Question, by_id: Dict[int, Question]) -> int:
    """The question a chain of follow-ups starts from: a follow-up of a follow-up still goes back to it."""
    while q.follows is not None:
        q = by_id[q.follows]
    return q.id


def _folder(base: Path, first: int) -> Path:
    """Every question of a chain runs in its first question's folder (a session is stored by folder, so each
    follow-up can resume the one before it there)."""
    return base / f"q{first}"


def temp_base(name: str) -> Path:
    """The run's session folders, in the system temp folder: outside the repo, so a session loads no CLAUDE.md
    from the repository, as the Claude app's sessions load none."""
    return Path(tempfile.mkdtemp(prefix=f"zotwise-ask-eval-{name}-"))


def dry_run(cfg: Config, opts: Options, p: Plan, out: TextIO, now: datetime) -> int:
    say(f"DRY RUN: ask eval {opts.name}; nothing started, no lock taken.", out)
    say(f"Questions {p.questions_file} ({len(p.questions)} to ask); skill {p.skill_dir} "
        f"({skill_hash(p.skill_dir)[:8]}, commit {skill_commit(p.skill_dir) or 'unknown'})", out)
    settings, where = session_settings(cfg, opts)
    sessions.configure(settings)
    say(start_line(p.model, p.effort), out)
    if verbose_now():
        # Where the model, effort and caps come from: a dry run's detail.
        say(f"Model from {p.model_from}, effort from {p.effort_from}; {where}", out)
    if p.added:
        say(f"Added for their follow-ups: {', '.join(map(str, p.added))}", out)
    if run_dir(cfg, opts.name).exists():
        say(f"{run_dir(cfg, opts.name)} exists: a real run under this name would be refused", out)
    holder = held_by(lock_path(cfg.data_dir, LIBRARY))
    say(f"Library lock: {'held by ' + holder if holder else 'free'}", out)
    if in_weekly_window(now):
        say(f"Now inside {WINDOW.split(' is ')[0]}: a real run would not start", out)
    firsts, after = run_order(p.questions)
    base = Path(tempfile.gettempdir()) / f"zotwise-ask-eval-{opts.name}-XXXX"
    say(f"Session folders under {base} (made at the start, deleted at the end); stream and answer of each "
        f"question to {run_dir(cfg, opts.name)}", out)
    # In run order: each follow-up after the question it follows, a follow-up of a follow-up included.
    later: List[Question] = []
    pending = [f for q in firsts for f in after.get(q.id, [])]
    while pending:
        f = pending.pop(0)
        later.append(f)
        pending.extend(after.get(f.id, []))
    say("Order: " + " ".join(f"Q{q.id}" for q in firsts)
        + ("; then " + ", ".join(f"Q{f.id} (resumes Q{f.follows})" for f in later)
           + ", each queued once its first question ends well" if later else ""), out)
    if not verbose_now():
        say("Commands: one `claude -p` per question in its own folder (--verbose prints each)", out)
        return 0
    def show_after(q: Question, folder: Path) -> None:
        for f in after.get(q.id, []):
            say(f"  then Q{f.id} (follows {q.id}), in {folder.name}/, only after Q{q.id} ends well:", out)
            say("  " + shlex.join(shown(build_command(f.question, p.model, p.effort, folder / MCP_FILE,
                                                      f"<session id of Q{q.id}>"))), out)
            show_after(f, folder)

    for q in firsts:
        folder = _folder(base, q.id)
        say(f"Q{q.id} ({q.type}) in {folder.name}/", out)
        say("  " + shlex.join(shown(build_command(q.question, p.model, p.effort, folder / MCP_FILE))), out)
        show_after(q, folder)
    return 0


def run_eval(cfg: Config, opts: Options, out: TextIO, extractor: Extractor = run_claude,
             now: Callable[[], datetime] = datetime.now, verbose: Optional[bool] = None) -> int:
    """`now` is local time (tests pass a clock). Subscription sessions only: a tool conversation of many rounds
    does not fit the Batch API."""
    try:
        p = plan(cfg, opts)
    except EvalSetError as exc:
        alert(str(exc), out)
        return 1
    if opts.dry_run:
        with run_console(cfg.data_dir, run_id_for("ask-eval-dry-run"), out, verbose=verbose):
            return dry_run(cfg, opts, p, out, now())
    target = run_dir(cfg, opts.name)
    if target.exists():
        alert(f"{target} exists: a run is never overwritten; choose another --name", out)
        return 1
    if in_weekly_window(now()):
        # The same stop as one met partway: the weekly window is a usage stop (3), not an error.
        alert(f"not started: {WINDOW}", out)
        return EXIT_LIMIT
    if extractor is run_claude and shutil.which("claude") is None:
        # Unreachable, as in every command that starts a session (2), not an error.
        alert("The `claude` command is not on PATH, nothing written: install Claude Code or fix PATH", out)
        return EXIT_UNREACHABLE
    with run_console(cfg.data_dir, run_id_for(f"ask-eval-{opts.name}"), out, verbose=verbose):
        try:
            with locks(cfg.data_dir, (LIBRARY,), f"ask eval {opts.name}", lambda m: say(m, out)):
                return _run(cfg, opts, p, target, out, extractor, now)
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK
        except Refusal as exc:
            alert(str(exc), out)
            return 1


def _run(cfg: Config, opts: Options, p: Plan, target: Path, out: TextIO, extractor: Extractor,
         now: Callable[[], datetime]) -> int:
    build = corpus_build(cfg)
    target.mkdir(parents=True)
    shutil.copyfile(p.questions_file, target / QUESTIONS_COPY)
    settings, sessions_line = session_settings(cfg, opts)
    files = RunFiles(target, {
        "name": opts.name, "route": "subscription", "questions_file": str(p.questions_file),
        "skill_dir": str(p.skill_dir), "skill_hash": skill_hash(p.skill_dir), "skill_commit": skill_commit(p.skill_dir),
        "model": p.model, "model_from": p.model_from, "effort": p.effort, "effort_from": p.effort_from,
        "corpus_built_at": build["built_at"], "corpus_schema_version": build["schema_version"],
        "only": opts.only, "added_for_follow_ups": p.added, "sessions": sessions_line, "started": utc_iso(),
        "ended": None})
    sessions.configure(settings)
    say(f"Ask eval {opts.name}: {len(p.questions)} questions, skill {files.meta['skill_hash'][:8]} "
        f"({files.meta['skill_commit'] or 'no commit'}), corpus built {build['built_at']}\n"
        + start_line(p.model, p.effort), out)
    check = settings.usage_check()

    def before_start() -> Optional[str]:
        if in_weekly_window(now()):
            return WINDOW
        return check() if check is not None else None

    firsts, after = run_order(p.questions)
    by_id = {q.id: q for q in p.questions}
    base = temp_base(opts.name)
    queue: List[Question] = list(firsts)
    sessions_of: Dict[int, str] = {}
    answers: Dict[int, Answer] = {}
    mcp_files: Dict[int, Path] = {}

    def start(q: Question) -> None:
        folder = _folder(base, _first(q, by_id))
        if q.follows is None:
            mcp_files[q.id] = prepare_folder(folder, p.skill_dir)
        bar.active(f"Q{q.id}")
        item(f"Q{q.id} started" + (f" (follows {q.follows}, resuming its session)" if q.follows else ""), out)

    def work(q: Question) -> Answer:
        first = _first(q, by_id)
        folder = _folder(base, first)
        mcp = mcp_files[first]
        return ask(q.id, q.question, folder, mcp, target / f"{q.id}.jsonl", p.model, p.effort, extractor,
                   resume=sessions_of.get(q.follows) if q.follows is not None else None)

    def skip(q: Question, why: str) -> None:
        answers[q.id] = Answer(q.id, SKIPPED, reason=why)
        for f in after.get(q.id, []):
            skip(f, f"follows {q.id}, which was skipped")

    def done(q: Question, a: Answer) -> Optional[sessions.Stop]:
        answers[q.id] = a
        files.answer(q.id, extractor_log=target / f"{q.id}.jsonl")
        bar.advance()
        item(f"Q{q.id}: {a.outcome}" + (f" ({a.reason})" if a.reason else "")
             + ("" if a.skill_used or a.outcome != OK else "; skill not used"), out,
             problem=a.outcome != OK or not a.skill_used)
        for f in after.get(q.id, []):
            if a.outcome == OK and a.session_id:
                sessions_of[q.id] = a.session_id
                queue.append(f)
            else:
                skip(f, f"follows {q.id}, which ended {a.outcome}")
        files.save(answers)
        if a.outcome in (USAGE_LIMIT, AUTH):
            return sessions.Stop(sessions.STOP_STARTING, a.limit_text or a.reason or a.outcome)
        return None

    try:
        with progress(len(p.questions), "questions") as bar:
            result = sessions.run_pool(queue, work, done, settings.workers, before_start, start)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    for q in p.questions:
        if q.id not in answers:
            answers[q.id] = Answer(q.id, NOT_RUN, reason=result.stopped or "the run stopped")
    files.meta["ended"] = utc_iso()
    files.meta["stopped"] = result.stopped
    files.save(answers)
    report = write_report(cfg, target)
    counts: Dict[str, int] = {}
    for a in answers.values():
        counts[a.outcome] = counts.get(a.outcome, 0) + 1
    say(f"Ask eval {opts.name}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        + (f"; stopped: {result.stopped}" if result.stopped else ""), out)
    say(f"Report: {report}", out)
    if (usage_now := usage_line(cfg.data_dir)) is not None:
        say(usage_now, out)
    result_out(result_line(", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
                       + (f"; stopped: {result.stopped}" if result.stopped else ""), cfg.data_dir), out)
    return _exit(result, answers)


def _exit(result: "sessions.PoolResult[Question]", answers: Dict[int, Answer]) -> int:
    """0 when the queue ran out; 2 for a lost login, 3 for a usage limit, a cap or the weekly window (the same
    numbers every command uses, so a script reading them waits out a usage stop and asks for a login), else 1."""
    if not result.stopped:
        return EXIT_OK
    if any(a.outcome == AUTH for a in answers.values()):
        return EXIT_UNREACHABLE
    if result.usage_stopped or any(a.outcome == USAGE_LIMIT for a in answers.values()):
        return EXIT_LIMIT
    return EXIT_STOP
