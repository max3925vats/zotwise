"""The benchmark's spend: one hard cap per run, one target across runs.

The cap is the only stop: a run keeps within `api_usd_cap_per_run`, or `--usd-total` when lower, as every API run
does, and a question starts only when what is spent so far plus a per-question ceiling fits under it. The target
($30 across every benchmark run) stops nothing: the ledger `spend.jsonl` (one line per run) is read at the
start, the run says where it stands against the target at the start and the end, and says once when a run takes
the total past it.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from ...config import Config
from .common import home

TARGET_USD = 30.0
# What one question may spend before it starts: the main attempt of the costliest planned question, with room.
QUESTION_CEILING_USD = 3.0
LEDGER_FILE = "spend.jsonl"


def ledger_path(cfg: Config) -> Path:
    return home(cfg) / LEDGER_FILE


def read_ledger(path: Path) -> List[Dict[str, Any]]:
    """The ledger's lines; a line that does not parse is skipped (a run killed mid-write)."""
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def ledger_total(path: Path) -> float:
    return sum(float(r.get("usd") or 0) for r in read_ledger(path))


def append_ledger(path: Path, name: str, usd: float, calls: int, started: str, ended: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"name": name, "usd": round(usd, 6), "calls": calls, "started": started,
                             "ended": ended}) + "\n")


def target_line(total: float) -> str:
    left = TARGET_USD - total
    return (f"Benchmark spend so far ${total:.2f} of the ${TARGET_USD:.0f} target"
            + (f", ${left:.2f} left" if left >= 0 else f", ${-left:.2f} over (a target, not a stop)"))


@dataclass
class Spend:
    """One run's spend against its cap, and the target line said once when the ledger total passes it."""

    cap: float
    before: float                 # the ledger total when the run started
    spent: float = 0.0
    said_over: bool = False

    def fits_question(self) -> bool:
        return self.spent + QUESTION_CEILING_USD <= self.cap

    def left(self) -> float:
        return max(0.0, self.cap - self.spent)

    def add(self, usd: float) -> Optional[str]:
        """Adds an attempt's cost; the one line to say when this takes the ledger total past the target."""
        was = self.before + self.spent
        self.spent += usd
        now = self.before + self.spent
        if not self.said_over and was <= TARGET_USD < now:
            self.said_over = True
            return f"The benchmark total is now ${now:.2f}, past the ${TARGET_USD:.0f} target; the run goes on."
        return None


def run_cap(cfg: Config, usd_total: Optional[float]) -> float:
    return cfg.api_usd_cap_per_run if usd_total is None else min(usd_total, cfg.api_usd_cap_per_run)
