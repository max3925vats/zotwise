"""--verbose and --quiet, taken off the arguments of every command before its own parser sees them.

Both are accepted anywhere on the line, in either spelling, and inside a bundle of short flags (`-nq` is `-n -q`).
Together they contradict each other, so the command is refused before anything runs.
"""

import io
import re
import sys
from typing import List, Optional, TextIO, Tuple

VERBOSE_FLAGS = ("--verbose", "-v")
QUIET_FLAGS = ("--quiet", "-q")
BOTH = "--quiet and --verbose cannot be used together"
# A bundle of short flags: two or more of the letters that take no value (-n, -h, -q, -v). A letter that takes a
# value ends a bundle, so `-cDevelopment` or `-Nquick` is a letter with its value, never cut.
_BUNDLE = re.compile(r"^-[nhqv]{2,}$")

__all__ = ["BOTH", "LastLine", "QUIET_FLAGS", "VERBOSE_FLAGS", "refuse_both", "split_flags"]


def split_flags(argv: List[str]) -> Tuple[List[str], bool, bool]:
    """(the arguments without -v/-q in any spelling, verbose, quiet). `--` ends the scan: what follows is passed on
    untouched, as for any option."""
    out: List[str] = []
    verbose = quiet = False
    for i, a in enumerate(argv):
        if a == "--":
            out += argv[i:]
            break
        if a in VERBOSE_FLAGS:
            verbose = True
        elif a in QUIET_FLAGS:
            quiet = True
        elif _BUNDLE.match(a) and ("q" in a[1:] or "v" in a[1:]):
            verbose = verbose or "v" in a[1:]
            quiet = quiet or "q" in a[1:]
            rest = a[1:].replace("q", "").replace("v", "")
            if rest:
                out.append("-" + rest)
        else:
            out.append(a)
    return out, verbose, quiet


class LastLine(io.TextIOBase):
    """stdout under --quiet: what a command writes straight to it (a status listing, a report) is kept, and only
    its last line is printed when the command ends, unless the run's console already printed its result line.
    `real` is the stream underneath, where a run's console draws its live line and prints the lines --quiet
    keeps."""

    def __init__(self, real: TextIO) -> None:
        super().__init__()
        self.real = real
        self.kept: List[str] = []
        self.result_shown = False
        self.after_result = 0        # how much was written before the result line

    def write(self, text: str) -> int:      # type: ignore[override]
        self.kept.append(text)
        return len(text)

    def isatty(self) -> bool:
        try:
            return bool(self.real.isatty())
        except (AttributeError, ValueError):
            return False

    def shown_result(self) -> None:
        """A run's console printed its result line: only what is written after it can still stand for it."""
        self.result_shown = True
        self.after_result = len(self.kept)

    def last(self) -> Optional[str]:
        lines = [x for x in "".join(self.kept[self.after_result:]).splitlines() if x.strip()]
        return lines[-1] if lines else None

    def finish(self) -> None:
        """The command's one line: its last, when no result line was printed after it."""
        line = self.last()
        if line is not None:
            self.real.write(line + "\n")
            self.real.flush()


def refuse_both() -> int:
    sys.stderr.write(BOTH + "\n")
    return 2
