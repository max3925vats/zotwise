"""`triage-trial --sample NAME --score-ticks`: each arm's verdicts on a sample drawn from ticks, scored against the
ticks; reads the store only.

Arm A is the 0.2.1 baseline (the newest verdicts of skill 0.2.1 from `triage`, fixed at that version whatever
the pinned skill is now): close counts as read, adjacent and not as not. Every arm run
with `--variant` is scored as it stands. A paper weighs its stratum's population over the number drawn from it,
so the shares estimate what the arm would do over everything triage judged:

- kept: of the papers he would read, the weighted share the arm calls read;
- noise: of the papers the arm calls read, the weighted share he did not tick;
- shown per 1,000: the weighted share the arm calls read, per 1,000 papers triaged.

An arm passes when kept is at least 0.90 and noise at most 1/3. A paper an arm could not triage, or has not judged
yet, counts as not read and is listed.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .tick_sample import TickMember

KEPT_MIN = 0.90
NOISE_MAX = 1 / 3
BASELINE_SKILL = "0.2.1"      # arm A's skill: a fixed baseline, not whatever triage runs today
READ = {"close": True, "adjacent": False, "not": False, "read": True}


@dataclass
class ArmScore:
    name: str
    calls: Dict[int, Optional[bool]]          # cand_id -> called read; None could not triage
    judged: int = 0
    kept: float = 0.0
    noise: float = 0.0
    shown: float = 0.0
    strata: Dict[str, Tuple[int, int]] = field(default_factory=dict)   # stratum -> (called read, drawn)
    failed: List[int] = field(default_factory=list)                    # judged, but could not triage

    @property
    def missing(self) -> int:
        return len(self.failed)

    @property
    def passes(self) -> bool:
        return self.kept >= KEPT_MIN and self.noise <= NOISE_MAX


def arm_a(conn: sqlite3.Connection, ids: Sequence[int]) -> Dict[int, Optional[bool]]:
    """The 0.2.1 baseline: the newest 0.2.1 verdict per paper."""
    got: Dict[int, Tuple[str, str]] = {}
    for cid, verdict, time in conn.execute("SELECT cand_id, verdict, time FROM triage WHERE skill_version = ?",
                                           (BASELINE_SKILL,)):
        if int(cid) in ids and (int(cid) not in got or str(time) > got[int(cid)][1]):
            got[int(cid)] = (verdict, str(time))
    return {c: READ.get(v) for c, (v, _) in got.items()}


def arms_tried(conn: sqlite3.Connection, sample: str) -> Dict[str, Dict[int, Optional[bool]]]:
    """Each arm run on the sample, named by arm, skill version and configuration."""
    out: Dict[str, Dict[int, Optional[bool]]] = {}
    for variant, skill, model, effort, cid, verdict in conn.execute(
            "SELECT variant, skill_version, model, effort, cand_id, verdict FROM trial_verdicts WHERE sample = ? "
            "AND variant != '' ORDER BY variant, skill_version, model, effort", (sample,)):
        name = f"{variant} ({skill}, {model}:{effort})"
        out.setdefault(name, {})[int(cid)] = None if verdict is None else READ.get(verdict)
    return out


def score(name: str, calls: Dict[int, Optional[bool]], members: Sequence[TickMember]) -> ArmScore:
    drawn: Dict[str, int] = {}
    for m in members:
        drawn[m.stratum] = drawn.get(m.stratum, 0) + 1
    s = ArmScore(name, {m.cand_id: calls.get(m.cand_id) for m in members},
                 sum(1 for m in members if m.cand_id in calls),
                 failed=sorted(m.cand_id for m in members if m.cand_id in calls and calls[m.cand_id] is None))
    total = read_w = kept_w = shown_w = noise_w = 0.0
    for m in members:
        w = m.population / drawn[m.stratum]
        called = bool(calls.get(m.cand_id))
        total += w
        read_w += w * m.read
        kept_w += w * (m.read and called)
        shown_w += w * called
        noise_w += w * (called and not m.read)
        hit, n = s.strata.get(m.stratum, (0, 0))
        s.strata[m.stratum] = (hit + called, n + 1)
    s.kept = kept_w / read_w if read_w else 0.0
    s.noise = noise_w / shown_w if shown_w else 0.0
    s.shown = 1000 * shown_w / total if total else 0.0
    return s


def scores(conn: sqlite3.Connection, sample: str, members: Sequence[TickMember]) -> List[ArmScore]:
    ids = {m.cand_id for m in members}
    out = [score(f"A ({BASELINE_SKILL} baseline)", arm_a(conn, list(ids)), members)]
    out += [score(name, calls, members) for name, calls in arms_tried(conn, sample).items()]
    return out


def _miss(s: ArmScore) -> str:
    parts = []
    if s.kept < KEPT_MIN:
        parts.append(f"kept {s.kept:.3f} is {KEPT_MIN - s.kept:.3f} short of {KEPT_MIN:.2f}")
    if s.noise > NOISE_MAX:
        parts.append(f"noise {s.noise:.3f} is {s.noise - NOISE_MAX:.3f} over {NOISE_MAX:.3f}")
    return "; ".join(parts)


def table(arms: Sequence[ArmScore], n: int) -> List[str]:
    rows = ["| Arm | Kept | Noise | Shown per 1,000 | Judged | Could not triage | Pass |",
            "|---|---|---|---|---|---|---|"]
    rows += [f"| {s.name} | {s.kept:.3f} | {s.noise:.3f} | {s.shown:.0f} | {s.judged} of {n} | {s.missing} | "
             f"{'yes' if s.passes else 'no'} |" for s in arms]
    return rows


def report(sample: str, members: Sequence[TickMember], arms: Sequence[ArmScore], today: date) -> str:
    strata: Dict[str, Tuple[int, int, float]] = {}
    for m in members:
        n, r, _ = strata.get(m.stratum, (0, 0, m.population))
        strata[m.stratum] = (n + 1, r + m.read, m.population)
    lines = [f"# Triage redesign test: {sample}", "", f"Scored {today.isoformat()} from the store, against the "
             f"reading ticks. {len(members)} papers in the sample.", "",
             f"Pass: kept at least {KEPT_MIN:.2f} and noise at most 1/3. Kept: of the papers he would read, the "
             "weighted share the arm calls read. Noise: of the papers the arm calls read, the weighted share he did "
             "not tick. Each paper weighs its stratum's population over the number drawn.", "",
             "## Arms", "", *table(arms, len(members)), ""]
    passing = [s.name for s in arms if s.passes]
    if len(passing) > 1:
        lines += [f"Passing, side by side above: {', '.join(passing)}. The pick is his.", ""]
    elif passing:
        lines += [f"Passing: {passing[0]}.", ""]
    else:
        lines += ["No arm passes.", ""]
    misses = [f"- {s.name}: {_miss(s)}" for s in arms if not s.passes]
    if misses:
        lines += ["Bars missed:", "", *misses, ""]
    names = list(strata)
    lines += ["## Per stratum (unweighted: called read / drawn)", "",
              "| Arm | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    lines += [f"| {s.name} | " + " | ".join(f"{s.strata.get(k, (0, 0))[0]} / {s.strata.get(k, (0, 0))[1]}"
                                             for k in names) + " |" for s in arms]
    lines += ["", "## The sample", "", "| Stratum | Drawn | Read | Stands for |", "|---|---|---|---|"]
    lines += [f"| {k} | {n} | {r} | {p:.0f} |" for k, (n, r, p) in strata.items()]
    listed = [f"- {s.name}: {', '.join(f'c{c}' for c in s.failed)}" for s in arms if s.failed]
    if listed:
        lines += ["", "## Could not triage", "", *listed]
    return "\n".join(lines) + "\n"


def write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


__all__ = ["ArmScore", "KEPT_MIN", "NOISE_MAX", "arm_a", "arms_tried", "report", "score", "scores", "table",
           "write_report"]
