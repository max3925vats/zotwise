"""What the data folder's logs hold, by kind, and which of them are session transcripts that can be slimmed.

Transcripts: one per extracted paper under logs/<skill version>/, the equations, summaries, triage and consolidate
sessions under logs/<kind>/, and the experiments' sessions (every *.log under experiments/). The rest is counted
and never slimmed: the ask eval's transcripts (its checks read what each tool returned), the ask server's log,
the run logs, run_log.jsonl, auto_run.log and the other logs.
"""

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from .slim import Slimmed, measure

# A version folder of extraction transcripts, e.g. logs/0.6.1.
VERSION_DIR = re.compile(r"^\d+\.\d+\.\d+$")
SESSION_KINDS = ("equations", "summaries", "triage", "consolidate")
# A transcript written to this recently may belong to a session still running.
RECENT_SECONDS = 3600


@dataclass(frozen=True)
class Kind:
    """One kind of log: a label, the files it is made of, and whether they are transcripts to slim."""

    label: str
    files: Tuple[Path, ...]
    transcripts: bool


@dataclass(frozen=True)
class Tally:
    """A kind's size; for transcripts, also how many still hold tool output and what slimming would leave."""

    kind: Kind
    size: int
    unslimmed: int = 0
    after: Optional[int] = None         # the size once slimmed; None for kinds never slimmed

    @property
    def saved(self) -> int:
        return self.size - self.after if self.after is not None else 0


def _files(folder: Path, pattern: str = "*") -> Tuple[Path, ...]:
    """Every file under `folder` matching `pattern`, any depth; a file removed meanwhile is skipped."""
    if not folder.is_dir():
        return ()
    found: List[Path] = []
    for here, _, names in os.walk(folder):
        found.extend(Path(here) / n for n in names if Path(n).match(pattern) and not n.startswith("."))
    return tuple(sorted(found))


def kinds(data_dir: Path) -> List[Kind]:
    """Every kind of log under `data_dir`, transcripts first."""
    logs = data_dir / "logs"
    versions = sorted((p for p in logs.iterdir() if p.is_dir() and VERSION_DIR.match(p.name)),
                      key=lambda p: tuple(int(x) for x in p.name.split("."))) if logs.is_dir() else []
    out = [Kind(f"extraction {v.name}", _files(v, "*.log"), True) for v in versions]
    out += [Kind(name, _files(logs / name, "*.log"), True) for name in SESSION_KINDS]
    out.append(Kind("experiments", _files(data_dir / "experiments", "*.log"), True))
    named = {v.name for v in versions} | set(SESSION_KINDS) | {"ask", "runs"}
    out += [Kind("ask eval", _files(data_dir / "ask_eval"), False), Kind("ask server", _files(logs / "ask"), False),
            Kind("runs", _files(logs / "runs"), False)]
    out += [Kind(name, (data_dir / name,) if (data_dir / name).is_file() else (), False)
            for name in ("run_log.jsonl", "auto_run.log")]
    other = [p for p in _files(logs) if p.relative_to(logs).parts[0] not in named]
    other += [p for p in (data_dir / "weekly_run.log",) if p.is_file()]
    out.append(Kind("other logs", tuple(sorted(other)), False))
    return out


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0        # removed since the listing


def _measure(path: Path) -> Optional[Slimmed]:
    try:
        return measure(path)
    except OSError:
        return None


def tally(kind: Kind) -> Tally:
    """The kind's size and, for transcripts, what slimming would leave (every transcript read, nothing written)."""
    if not kind.transcripts:
        return Tally(kind, sum(_size(p) for p in kind.files))
    size = after = unslimmed = 0
    for path in kind.files:
        got = _measure(path)
        if got is None:
            continue
        size, after = size + got.before, after + got.after
        unslimmed += got.saved > 0
    return Tally(kind, size, unslimmed, after)


def transcripts(data_dir: Path) -> Iterator[Tuple[str, Path]]:
    """(kind label, path) of every transcript slimming may touch."""
    for kind in kinds(data_dir):
        if kind.transcripts:
            yield from ((kind.label, p) for p in kind.files)


def any_unslimmed(data_dir: Path) -> bool:
    """Whether any transcript still holds tool output; stops at the first that does."""
    for _, path in transcripts(data_dir):
        got = _measure(path)
        if got is not None and got.saved > 0:
            return True
    return False


def total_size(data_dir: Path) -> int:
    """Every log's size on disk, without reading any."""
    return sum(_size(p) for k in kinds(data_dir) for p in k.files)


def recent(path: Path, now: Optional[float] = None, window: float = RECENT_SECONDS) -> bool:
    """Written to within `window` seconds: its session may still be running."""
    try:
        return (now if now is not None else time.time()) - path.stat().st_mtime < window
    except OSError:
        return True         # gone or unreadable: leave it alone


def size_text(n: int) -> str:
    """Bytes as KB, MB or GB with one decimal (1 KB is 1,024 bytes)."""
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= scale:
            return f"{n / scale:.1f} {unit}"
    return f"{n} B"


def weekly_line(data_dir: Path) -> str:
    """The weekly note's line: the logs' total size, and whether any transcript still holds tool output."""
    line = f"Logs hold {size_text(total_size(data_dir))}; "
    if any_unslimmed(data_dir):
        return line + "some transcripts are not slimmed (`uv run zotwise logs slim --apply`)."
    return line + "every transcript is slimmed."
