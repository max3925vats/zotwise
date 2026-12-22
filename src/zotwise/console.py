"""Terminal output for every command: live progress, a short summary, and a full log file per run.

Every command shows that it is working and what it is working on, prints little else by default, and keeps
everything in a log file. On a terminal: a progress bar for a step with a known count, a spinner with elapsed
time for one without, the active item below. Not on a terminal (piped, saved, scripts/auto_run.sh): no bar and
no spinner, plain lines only. Errors always print; INFO and WARNING log lines print only with --verbose and are
counted otherwise. Every run writes its full log to <data_dir>/logs/runs/<run id>.log, whatever the flag.
Third-party libraries' warnings (transformers' "Token indices sequence length", a Python `warnings.warn`) go to
the run log only, never to the terminal and never through the live line.

Library code reaches the run's console through `current()` and the helpers below, so a pass called with no
console (a test, a comparison render) logs as it always did.
"""

import contextvars
import functools
import logging
import re
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Sequence, TextIO, Tuple, TypeVar

from .output_flags import LastLine, split_flags

logger = logging.getLogger(__name__)
T = TypeVar("T")

RUNS_DIR = Path("logs") / "runs"
# Lines --quiet still prints: the start line of model work (run_lines.start_line) and the result line.
START = "Start: model "
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
# The run logs this process opened, so cli.main can end each with the exit code it returns: only main knows it,
# after every console has closed.
_opened_logs: List[Path] = []
_COLORS = {"ok": "32", "failed": "31", "error": "31", "warning": "33"}   # outcome only; meaning never by color
_TICK = 0.5          # seconds between redraws of the live line
_SPIN = "|/-\\"
# Terminal control sequences (colors, line clears): a file gets the text without them.
_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_current: contextvars.ContextVar[Optional["Console"]] = contextvars.ContextVar("console", default=None)
_verbose: contextvars.ContextVar[bool] = contextvars.ContextVar("verbose", default=False)
_quiet: contextvars.ContextVar[bool] = contextvars.ContextVar("quiet", default=False)


def take_flags(argv: List[str]) -> Optional[List[str]]:
    """--verbose and --quiet are accepted by every command: cli.main takes them off the arguments and remembers
    them. None when both are given (cli.main refuses the command)."""
    rest, verbose, quiet = split_flags(argv)
    if verbose and quiet:
        return None
    _verbose.set(verbose)
    _quiet.set(quiet)
    return rest


def is_verbose() -> bool:
    return _verbose.get()


def is_quiet() -> bool:
    return _quiet.get()


def verbose_now() -> bool:
    """--verbose for the run in progress: its console's setting (a test may give one), else the flag."""
    con = _current.get()
    return con.verbose if con is not None else _verbose.get()


def run_id_for(command: str) -> str:
    """A run id for a command with none of its own: the UTC stamp and the command, e.g. 20261022T213406Z-all."""
    # The stamp format of ingest.extract.utc_stamp, not imported: the ingest package imports this module.
    return f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{command}"


def _isatty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):   # a closed or wrapped stream is not a terminal
        return False


class _Live:
    """One live line: a bar (known total) or a spinner (none), with the active item and its elapsed time."""

    def __init__(self, console: "Console", label: str, total: Optional[int]) -> None:
        self.console, self.label, self.total = console, label, total
        self.done = 0
        self.item: Optional[str] = None
        self.started = self.item_started = time.monotonic()

    def advance(self, n: int = 1) -> None:
        self.done += n
        self.console.redraw()

    def active(self, item: Optional[str]) -> None:
        """The item being worked on now (for ingest: key, short title), timed from this call."""
        self.item, self.item_started = item, time.monotonic()
        self.console.redraw()

    def text(self, width: int) -> str:
        now = time.monotonic()
        if self.total is None:
            head = f"{_SPIN[int(now / _TICK) % len(_SPIN)]} {self.label} {int(now - self.started)}s"
        else:
            filled = int(20 * self.done / self.total) if self.total else 20
            head = f"{self.label} [{'#' * filled}{'.' * (20 - filled)}] {self.done}/{self.total}"
        if self.item:
            head += f"  {self.item} {int(now - self.item_started)}s"
        return head[:max(width - 1, 10)]


def plain(text: str) -> str:
    """`text` without terminal escape codes, and without any stray escape character."""
    return _ESCAPES.sub("", text).replace("\x1b", "")


class _PlainFormatter(logging.Formatter):
    """The run log's format, with escape codes removed: colors go only to a terminal."""

    def format(self, record: logging.LogRecord) -> str:
        return plain(super().format(record))


class _Null:
    """The live line when there is no console or no terminal: nothing is drawn."""

    def advance(self, n: int = 1) -> None:
        pass

    def active(self, item: Optional[str]) -> None:
        pass


_PACKAGE = str(Path(__file__).resolve().parent)


@functools.lru_cache(maxsize=512)
def _in_package(pathname: str) -> bool:
    try:
        return str(Path(pathname).resolve()).startswith(_PACKAGE)
    except (OSError, ValueError):
        return False


# Libraries whose lines are about malformed PDFs they read anyway (`incorrect startxref`, `wrong pointing object`,
# `Multiple definitions`, font notices): kept in the run's log at every level, never printed.
LOG_ONLY_LIBRARIES = ("pypdf", "fontTools")


def log_only(record: logging.LogRecord) -> bool:
    """A record from one of LOG_ONLY_LIBRARIES or a logger under it."""
    return any(record.name == n or record.name.startswith(n + ".") for n in LOG_ONLY_LIBRARIES)


def _ours(record: logging.LogRecord) -> bool:
    # Logged by zotwise code (some of it logs as "renderer"), or under a zotwise logger name.
    return record.name == "zotwise" or record.name.startswith("zotwise.") or _in_package(record.pathname)


class _Handler(logging.Handler):
    """Log lines on the terminal: errors always, INFO and WARNING only with --verbose (warnings counted).
    A library's lines below ERROR are the log's only: not ours to act on, so not printed or counted. The PDF
    readers' lines are the log's only at every level (LOG_ONLY_LIBRARIES)."""

    def __init__(self, console: "Console") -> None:
        super().__init__(logging.INFO)
        self.console = console
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if log_only(record) or (record.levelno < logging.ERROR and not _ours(record)):
            return
        if record.levelno < logging.ERROR and not self.console.verbose:
            if record.levelno == logging.WARNING:
                self.console.hidden_warnings += 1
            return
        mark = "error" if record.levelno >= logging.ERROR else "warning" if record.levelno == logging.WARNING else None
        self.console.write(self.format(record), self.console.err, mark)


class Console:
    """One run's output. `out` carries the command's own lines, `err` the log lines and errors."""

    def __init__(self, out: TextIO, err: TextIO, log_path: Optional[Path], verbose: bool,
                 live: Optional[bool] = None, quiet: bool = False) -> None:
        # Under --quiet cli.main hands every command a LastLine for stdout; the console prints to the stream
        # beneath it, and tells it when the result line is out.
        self.sink: Optional[LastLine] = out if isinstance(out, LastLine) else None
        out = self.sink.real if self.sink is not None else out
        self.out, self.err, self.log_path, self.verbose = out, err, log_path, verbose
        self.quiet = quiet or self.sink is not None
        self.last_line: Optional[str] = None
        self.result_done = False
        self.live = _isatty(out) if live is None else live
        self.hidden_warnings = 0
        self._lock = threading.RLock()
        self._bars: List[_Live] = []
        self._drawn = False
        self._stop = threading.Event()
        # The command's own lines go to the log file too, through a logger that never reaches the terminal.
        self.file_log = logging.getLogger("zotwise.run")
        self.file_log.propagate = False
        # Library loggers whose own terminal handlers were set aside for the run: (logger, handlers, propagate).
        self._adopted: List[Tuple[logging.Logger, List[logging.Handler], bool]] = []

    # Printing

    def paint(self, word: str, mark: Optional[str]) -> str:
        """`word` in its outcome color on a terminal; as is otherwise."""
        code = _COLORS.get(mark or "")
        return f"\x1b[{code}m{word}\x1b[0m" if code and self.live else word

    def write(self, text: str, stream: TextIO, mark: Optional[str] = None) -> None:
        # Colour follows the stream the line goes to: an error on stderr redirected to a file gets no escape
        # codes even while stdout is a terminal.
        colored = mark and (self.live if stream is self.out else _isatty(stream))
        with self._lock:
            self._clear()
            stream.write((self.paint(text, mark) if colored else text) + "\n")
            stream.flush()
            self._draw()

    def line(self, text: str) -> None:
        """A line printed by default, and kept in the log. Under --quiet only the start line of model work prints."""
        if not self.quiet:
            self.write(text, self.out)
        else:
            starts = [x for x in text.splitlines() if x.startswith(START)]
            for x in starts:
                self.write(x, self.out)
            last = [x for x in text.splitlines() if x.strip() and not x.startswith(START)]
            if last and not self.result_done:
                self.last_line = last[-1]
        self.file_log.info("%s", text)

    def result(self, text: str) -> None:
        """The run's one result line: what --quiet prints at the end; in the log otherwise (the summary above it
        already says the same)."""
        if self.quiet:
            self.write(text, self.out)
            self.last_line = None
            self.result_done = True
            if self.sink is not None:
                self.sink.shown_result()
        self.file_log.info("%s", text)

    def detail(self, text: str) -> None:
        """A line printed only with --verbose, always kept in the log."""
        if self.verbose:
            self.write(text, self.out)
        self.file_log.info("%s", text)

    def error(self, text: str) -> None:
        """Errors always print, on `err`: a caller that pipes stdout, or keeps only its last line, still sees them."""
        self.write(text, self.err, "error")
        self.file_log.error("%s", text)

    # Live line

    @contextmanager
    def progress(self, total: Optional[int], label: str) -> Iterator["_Live | _Null"]:
        """A bar for `total` items, or a spinner when None; drawn only on a terminal."""
        if not self.live:
            yield _Null()
            return
        bar = _Live(self, label, total)
        with self._lock:
            self._bars.append(bar)
            self._draw()
        try:
            yield bar
        finally:
            with self._lock:
                self._clear()
                self._bars.remove(bar)
                self._draw()

    def redraw(self) -> None:
        if self.live:
            with self._lock:
                self._clear()
                self._draw()

    def _clear(self) -> None:
        if self._drawn:
            self.out.write("\r\x1b[2K")
            self._drawn = False

    def _draw(self) -> None:
        if self.live and self._bars:
            self.out.write(self._bars[-1].text(shutil.get_terminal_size((100, 20)).columns))
            self.out.flush()
            self._drawn = True

    def _tick(self) -> None:
        while not self._stop.wait(_TICK):
            self.redraw()

    # Library loggers

    def adopt_library_loggers(self) -> None:
        """Route every library logger through the root, so the run's handlers decide where its lines go.

        transformers and huggingface_hub give their loggers a stream handler of their own and stop them
        propagating, which would print past the console and break the live line. Their stream handlers are
        set aside until the run ends. Called at the start of the run and again after a heavy import, since
        a library configures its logger when first imported.
        """
        adopted = {id(lg): streams for lg, streams, _ in self._adopted}
        for name, lg in list(logging.Logger.manager.loggerDict.items()):
            if not isinstance(lg, logging.Logger) or name == "zotwise" or name.startswith("zotwise."):
                continue
            streams: List[logging.Handler] = [h for h in lg.handlers if isinstance(h, logging.StreamHandler)
                                              and not isinstance(h, logging.FileHandler)]
            if not streams and (lg.propagate or id(lg) in adopted):
                continue
            for h in streams:
                lg.removeHandler(h)
            if id(lg) in adopted:
                # Adopted earlier in the run; a handler it gained since is set aside with the others.
                adopted[id(lg)].extend(streams)
            else:
                self._adopted.append((lg, streams, lg.propagate))
            lg.propagate = True

    def _restore_library_loggers(self) -> None:
        for lg, streams, propagate in reversed(self._adopted):
            for h in streams:
                lg.addHandler(h)
            lg.propagate = propagate
        self._adopted.clear()

    # The run

    @contextmanager
    def running(self) -> Iterator["Console"]:
        root = logging.getLogger()
        # A plain stream handler left by logging.basicConfig would print every INFO line; set aside for the run.
        plain = [h for h in root.handlers if type(h) is logging.StreamHandler]
        handlers: List[logging.Handler] = [_Handler(self)]
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path not in _opened_logs:
                _opened_logs.append(self.log_path)
            fh = logging.FileHandler(self.log_path, encoding="utf-8")
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(_PlainFormatter(_LOG_FORMAT))
            handlers.append(fh)
            self.file_log.addHandler(fh)
        level = root.level
        for sh in plain:
            root.removeHandler(sh)
        for h in handlers:
            root.addHandler(h)
        root.setLevel(logging.INFO)
        # Python warnings become log records (logger py.warnings), so they reach the log, not the terminal.
        logging.captureWarnings(True)
        self.adopt_library_loggers()
        token = _current.set(self)
        ticker = threading.Thread(target=self._tick, daemon=True) if self.live else None
        if ticker:
            ticker.start()
        try:
            yield self
        except Exception:
            logger.exception("run ended by an exception")
            raise
        except BaseException as exc:
            # A stop (Ctrl-C, or a signal turned into an exception by cli.main): the log's last line says so.
            signum = getattr(exc, "signum", None)
            if signum is not None or isinstance(exc, KeyboardInterrupt):
                how = "Ctrl-C" if signum is None else str(exc)
                detail = getattr(exc, "detail", "")
                self.file_log.error("interrupted (%s)%s", how, f"; {detail}" if detail else "")
            raise
        finally:
            self._stop.set()
            if ticker:
                ticker.join()
            _current.reset(token)
            self.finish()
            logging.captureWarnings(False)
            self._restore_library_loggers()
            for h in handlers:
                root.removeHandler(h)
                self.file_log.removeHandler(h)
                h.close()
            for sh in plain:
                root.addHandler(sh)
            root.setLevel(level)

    def finish(self) -> None:
        """The last line of every run: hidden warnings and where the log is. Under --quiet the run's last line
        instead, when it printed no result line."""
        if self.quiet:
            if self.last_line is not None:
                self.write(self.last_line, self.out)
                if self.sink is not None:
                    self.sink.shown_result()
            return
        hidden = (f"; {self.hidden_warnings} warning{'s' if self.hidden_warnings != 1 else ''} hidden, "
                  "--verbose shows them") if self.hidden_warnings else ""
        if self.log_path is not None:
            self.write(f"Log: {self.log_path}{hidden}", self.out)
        elif hidden:
            self.write(hidden.lstrip("; ").capitalize(), self.out)


@contextmanager
def run_console(data_dir: Optional[Path], run_id: str, out: Optional[TextIO] = None,
                err: Optional[TextIO] = None, verbose: Optional[bool] = None) -> Iterator[Console]:
    """The console for one run; with a data_dir, its full log goes to <data_dir>/logs/runs/<run_id>.log."""
    log_path = data_dir / RUNS_DIR / f"{run_id}.log" if data_dir is not None else None
    con = Console(out or sys.stdout, err or sys.stderr, log_path, is_verbose() if verbose is None else verbose,
                  quiet=is_quiet() if verbose is None else False)
    with con.running():
        yield con


def forget_run_logs() -> None:
    """At the start of a command: no run log is opened yet."""
    _opened_logs.clear()


def end_run_logs(code: int) -> None:
    """The last line of every run log this command opened: `exit: N`, so a command typed in a terminal, which
    leaves no job record, still says how it ended. Bare, with no time or logger, so it reads the same anywhere."""
    for path in _opened_logs:
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"exit: {code}\n")
        except OSError:   # a log that cannot be written to cannot be ended; the command's own code stands
            pass
    _opened_logs.clear()


def current() -> Optional[Console]:
    return _current.get()


def adopt_library_loggers() -> None:
    """After importing a library that sets up its own logger: route it through the run's handlers."""
    con = current()
    if con is not None:
        con.adopt_library_loggers()


def _to_console(out: Optional[TextIO], con: "Console") -> bool:
    """`out` is the run's own stream: none given, the console's, or the --quiet stand-in above it."""
    return out is None or out is con.out or (con.sink is not None and out is con.sink)


def say(text: str, out: Optional[TextIO] = None) -> None:
    """A command's own line: through the run's console (and so into its log) when it prints to the console's
    stream; straight to `out` otherwise (a test's buffer with no console, a read-only status command)."""
    con = current()
    if con is not None and _to_console(out, con):
        con.line(text)
    else:
        (out or sys.stdout).write(text + "\n")


def detail(text: str, out: Optional[TextIO] = None) -> None:
    """A line for the run's log, printed only with --verbose; dropped where there is no console, and so no log."""
    con = current()
    if con is not None and _to_console(out, con):
        con.detail(text)


def result(text: str, out: Optional[TextIO] = None) -> None:
    """The run's one result line (for --quiet); with no console, an ordinary line."""
    con = current()
    if con is not None and _to_console(out, con):
        con.result(text)
    elif is_quiet():
        # No console: under --quiet stdout keeps only its last line, which this is meant to be.
        (out or sys.stdout).write(text + "\n")


def step(text: str, log: logging.Logger = logger) -> None:
    """One line per step: printed by the run's console, or logged as INFO when there is none."""
    con = current()
    if con is not None:
        con.line(text)
    else:
        log.info("%s", text)


def item(text: str, out: Optional[TextIO] = None, problem: bool = False) -> None:
    """One item's line while a run works (a paper, a batch, a question). On a terminal the live line already
    shows the item, so an ok line goes to the log only (printed with --verbose); piped, there is no live line,
    so it prints. A problem (a failure, a refusal, a hold) always prints."""
    con = current()
    if con is not None and _to_console(out, con) and con.live and not problem:
        con.detail(text)
    else:
        say(text, out)


CUT = 5
MORE = "(--verbose lists them all)"


def cut(rows: Sequence[str], n: int = CUT, indent: str = "  ") -> List[str]:
    """`rows` in full with --verbose or when there are at most `n`; otherwise the first `n` and a count of
    the rest, so a long list never fills the terminal."""
    if verbose_now() or len(rows) <= n:
        return list(rows)
    return [*rows[:n], f"{indent}+{len(rows) - n} more {MORE}"]


def examples(keys: Sequence[str], n: int = CUT) -> str:
    """Up to `n` keys inline, then `+N more`: for one line naming many items."""
    if verbose_now() or len(keys) <= n:
        return ", ".join(keys)
    # No parentheses: the line often puts this inside its own.
    return ", ".join(keys[:n]) + f", +{len(keys) - n} more; --verbose lists them all"


def alert(text: str, out: Optional[TextIO] = None) -> None:
    """An error line: always printed, through the run's console when there is one. Printed on stderr, never
    stdout, so a caller that pipes stdout (or --quiet, which keeps only stdout's last line) still sees it; a
    stream of the caller's own (a buffer it collects) still gets it there."""
    con = current()
    if con is not None and _to_console(out, con):
        con.error(text)
    elif _is_stdout(out):
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
    else:
        (out or sys.stdout).write(text + "\n")


def _is_stdout(out: Optional[TextIO]) -> bool:
    """`out` is the process's stdout: none given, sys.stdout, or the --quiet stand-in (which would keep only its
    last line, so an error written to it could vanish)."""
    return out is None or out is sys.stdout or out is sys.__stdout__ or isinstance(out, LastLine)


@contextmanager
def progress(total: Optional[int], label: str) -> Iterator["_Live | _Null"]:
    """The run's bar or spinner, or nothing when there is no console."""
    con = current()
    if con is None:
        yield _Null()
        return
    with con.progress(total, label) as bar:
        yield bar


@contextmanager
def stage(label: str) -> Iterator[None]:
    """One step of a long command: a spinner with its elapsed time on a terminal, one plain line when piped
    (where no spinner shows that the command is still working); the run log gets the line either way."""
    item(f"{label} ...")
    with progress(None, label):
        yield


def tracked(items: Sequence[T], label: str, show: Optional[Callable[[T], str]] = None) -> Iterator[T]:
    """The items, with the run's bar advancing after each (and `show(item)` as the active item) on a terminal."""
    con = current()
    if con is None or not con.live:
        yield from items
        return
    with con.progress(len(items), label) as bar:
        for item in items:
            if show is not None:
                bar.active(show(item))
            yield item
            bar.advance()
