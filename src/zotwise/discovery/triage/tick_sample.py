"""`triage-trial --sample NAME --from-ticks`: a trial sample drawn from the reading ticks, by stratum.

A stratum is one tick list, optionally only its read or only its unread papers. Each stratum stands for a
population: for a list that covers its whole verdict group (every paper triage called close was looked at), the
stratum's own size; for a list that is a random sample of a larger group, the group's size times the stratum's
share of the list. The score weights each drawn paper by its stratum's population over the number drawn, so the
sample's verdicts estimate shares over everything triage judged.

The designs are fixed here by sample name: the counts are the ones the ticked lists were made from, and a test
that compares arms must not move under them. Drawn once with a fixed seed, stored with each paper's stratum and
population, and ordered by a seeded shuffle; a sample already stored under the name is reused as it is.
"""

import random
import sqlite3
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from ..ticks import ensure_table

SEED = 20261212


@dataclass(frozen=True)
class Stratum:
    name: str
    tick_list: str
    read: Optional[bool]          # only read papers, only unread ones, or None for both
    draw: Optional[int]           # how many to draw; None takes them all
    group: Optional[int]          # the verdict group's size when the list is a sample of it; None: the list is whole


DESIGNS: Dict[str, Tuple[Stratum, ...]] = {
    "redesign-2026-12": (
        Stratum("close, read", "close-2026-12", True, 150, None),
        Stratum("close, not read", "close-2026-12", False, 150, None),
        Stratum("adjacent, read", "adjacent-sample-2026-12", True, None, 3463),
        Stratum("adjacent, not read", "adjacent-sample-2026-12", False, 89, 3463),
        Stratum("not", "not-sample-2026-12", None, 100, 7451),
    ),
}


class SampleError(Exception):
    """The sample cannot be drawn: no design by that name, or a tick list missing or too small."""


@dataclass(frozen=True)
class TickMember:
    cand_id: int
    stratum: str
    population: float
    read: bool
    position: int = 0


def _list(conn: sqlite3.Connection, name: str) -> Dict[int, bool]:
    return {int(r[0]): bool(r[1]) for r in conn.execute(
        "SELECT cand_id, read FROM reading_ticks WHERE list = ? ORDER BY cand_id", (name,))}


def draw(conn: sqlite3.Connection, design: Sequence[Stratum], seed: int = SEED) -> List[TickMember]:
    ensure_table(conn)
    rng = random.Random(seed)
    chosen: List[TickMember] = []
    taken: set = set()
    for s in design:
        ticks = _list(conn, s.tick_list)
        if not ticks:
            raise SampleError(f"tick list {s.tick_list!r} is not imported: run `zotwise discovery ticks import` first")
        pool = [c for c, r in ticks.items() if (s.read is None or r == s.read) and c not in taken]
        want = len(pool) if s.draw is None else s.draw
        if want > len(pool):
            raise SampleError(f"stratum {s.name!r}: {want} to draw but only {len(pool)} in {s.tick_list}")
        population = len(pool) if s.group is None else s.group * len(pool) / len(ticks)
        for c in rng.sample(pool, want):
            chosen.append(TickMember(c, s.name, population, ticks[c]))
            taken.add(c)
    rng.shuffle(chosen)
    return [TickMember(m.cand_id, m.stratum, m.population, m.read, i) for i, m in enumerate(chosen)]


def load(conn: sqlite3.Connection, name: str) -> List[TickMember]:
    """The stored sample, with each paper's current tick (from its stratum's list). Reads only: a store with no
    tick table raises sqlite3.OperationalError."""
    design = {s.name: s for s in DESIGNS.get(name, ())}
    rows = conn.execute("SELECT cand_id, stratum, population, position FROM trial_samples WHERE name = ? AND "
                        "stratum IS NOT NULL ORDER BY position", (name,)).fetchall()
    lists = {s.tick_list: _list(conn, s.tick_list) for s in design.values()}
    out = []
    for r in rows:
        s = design.get(r["stratum"])
        read = bool(lists.get(s.tick_list, {}).get(int(r["cand_id"]), False)) if s else False
        out.append(TickMember(int(r["cand_id"]), r["stratum"], float(r["population"]), read, int(r["position"])))
    return out


def ensure_tick_sample(conn: sqlite3.Connection, name: str, now: str) -> Tuple[List[TickMember], bool]:
    """(the sample, True when drawn now). Raises SampleError when there is no design or a list falls short."""
    ensure_table(conn)
    have = load(conn, name)
    if have:
        return have, False
    if name not in DESIGNS:
        raise SampleError(f"no tick design named {name!r}; known: {', '.join(sorted(DESIGNS))}")
    if conn.execute("SELECT 1 FROM trial_samples WHERE name = ? LIMIT 1", (name,)).fetchone():
        raise SampleError(f"sample {name!r} exists and was not drawn from ticks")
    members = draw(conn, DESIGNS[name])
    titles = {int(r[0]): int(r[1] or 0) for r in conn.execute(
        f"SELECT cand_id, title_only FROM candidates WHERE cand_id IN ({', '.join('?' * len(members))})",
        [m.cand_id for m in members])}
    conn.executemany("INSERT INTO trial_samples (name, cand_id, position, band, title_only, score, model_version, "
                     "created_at, stratum, population) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     [(name, m.cand_id, m.position, 0, titles.get(m.cand_id, 0), 0.0, "ticks", now, m.stratum,
                       m.population) for m in members])
    conn.commit()
    return members, True


def strata_lines(members: Sequence[TickMember]) -> List[str]:
    """One line per stratum: drawn, read among them, and the population it stands for."""
    order: Dict[str, List[TickMember]] = {}
    for m in members:
        order.setdefault(m.stratum, []).append(m)
    return [f"  {name}: {len(ms)} drawn, {sum(m.read for m in ms)} read, standing for {ms[0].population:.0f}"
            for name, ms in order.items()]


__all__ = ["DESIGNS", "SampleError", "Stratum", "TickMember", "draw", "ensure_tick_sample", "load", "strata_lines"]
