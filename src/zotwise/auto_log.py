"""Whose lines are whose in auto_run.log, which two runs can write at once.

scripts/auto_run.sh and scripts/auto_backlog.sh share the log. While a weekly run is in progress its steps run
through the first, and a backlog, backfill or trial-arm triage may still finish its batch and then give way
through the second. So the backlog script puts its process id on each of its lines, `<date> <time> [pid 4242]
<text>`, and a reader takes the lines of one run at a time: what a backlog run writes never ends or hides another
run's wait. Lines with no id are auto_run.sh's own (or a backlog run's from before it wrote one), one run after
another.

Nothing here writes, locks or reaches the network.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from .lock import writer_alive

__all__ = ["Block", "GIVING_WAY", "blocks", "is_hold", "untagged"]

START = " start: "
_TAGGED = re.compile(r"^(\S+ \S+) \[pid (\d+)\] (.*)$")
# The backlog script's one line while it gives way to a weekly run; its next line, whatever it is, ends that.
_HOLD = re.compile(r"^\S+ \S+ hold \(pid \d+\): (.*)$")
# How such a run reads on every screen.
GIVING_WAY = "waiting for the weekly run"


def _split(line: str) -> Tuple[Optional[int], str]:
    """The process id a line carries (None without one) and the line without it."""
    match = _TAGGED.match(line)
    return (int(match.group(2)), f"{match.group(1)} {match.group(3)}") if match else (None, line)


def is_hold(line: str) -> bool:
    """A line (its process id taken off) that says a backlog run gives way to a weekly run."""
    return _HOLD.match(line) is not None


@dataclass
class Block:
    """One run's lines, process ids taken off. `pid` None: a run whose lines carry none."""

    pid: Optional[int]
    lines: List[str] = field(default_factory=list)

    @property
    def started(self) -> bool:
        """The block has its start line; one without began before the part of the log that was read."""
        return bool(self.lines) and START in self.lines[0]

    @property
    def live(self) -> bool:
        """The process its lines name still lives (never for a block that names none)."""
        if self.pid is None:
            return False
        try:
            written: Optional[float] = datetime.strptime(self.lines[-1][:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            written = None
        return writer_alive(self.pid, written)

    @property
    def hold(self) -> Optional[str]:
        """What a live run giving way to a weekly run says about it, else None."""
        match = _HOLD.match(self.lines[-1])
        return match.group(1) if match is not None and self.live else None


def blocks(lines: Sequence[str]) -> List[Block]:
    """Every run in the lines, in the order they started."""
    out: List[Block] = []
    current: Dict[Optional[int], Block] = {}
    for raw in lines:
        pid, line = _split(raw)
        if pid not in current or START in line:
            current[pid] = Block(pid)
            out.append(current[pid])
        current[pid].lines.append(line)
    return out


def untagged(lines: Sequence[str]) -> List[str]:
    """The lines that carry no process id."""
    return [line for line in lines if _split(line)[0] is None]
