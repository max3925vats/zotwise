"""The trial's named sample: 200 candidates above the bar, stratified by score in ten
bands of 20, title-only candidates in each band in their share of that band, drawn with a fixed seed and stored
by name so every configuration reads the same papers. The stored order is a seeded shuffle, so `--limit N` takes
the first N across all bands. A sample already stored under the name is reused as it is.
"""

import random
import sqlite3
from dataclasses import dataclass
from typing import AbstractSet, List, Sequence, Tuple

SEED = 20261122
SAMPLE_SIZE = 200
BANDS = 10
PER_BAND = SAMPLE_SIZE // BANDS


@dataclass(frozen=True)
class Member:
    cand_id: int
    band: int
    title_only: bool
    score: float
    position: int = 0


def _bands(pop: Sequence[Tuple[int, float, bool]]) -> List[List[Tuple[int, float, bool]]]:
    """Equal-count score bands, lowest first."""
    ordered = sorted(pop, key=lambda p: (p[1], p[0]))
    n = len(ordered)
    return [ordered[i * n // BANDS:(i + 1) * n // BANDS] for i in range(BANDS)]


def draw(pop: Sequence[Tuple[int, float, bool]], seed: int = SEED) -> List[Member]:
    """`pop`: (cand_id, score, title_only) of every candidate above the bar."""
    rng = random.Random(seed)
    chosen: List[Member] = []
    for b, band in enumerate(_bands(pop), 1):
        if not band:
            continue
        to = [p for p in band if p[2]]
        ta = [p for p in band if not p[2]]
        want = min(PER_BAND, len(band))
        n_to = min(len(to), round(want * len(to) / len(band)))
        n_ta = min(len(ta), want - n_to)
        n_to = min(len(to), want - n_ta)     # top up from title only when too few have an abstract
        for p in rng.sample(to, n_to) + rng.sample(ta, n_ta):
            chosen.append(Member(p[0], b, p[2], p[1]))
    rng.shuffle(chosen)
    return [Member(m.cand_id, m.band, m.title_only, m.score, i) for i, m in enumerate(chosen)]


def population(conn: sqlite3.Connection, version: str, skip: AbstractSet[int]) -> List[Tuple[int, float, bool]]:
    rows = conn.execute("SELECT s.cand_id, s.score, c.title_only FROM scores s JOIN candidates c USING (cand_id) "
                        "WHERE s.model_version = ? AND s.above_bar = 1 AND c.in_library = 0 ORDER BY s.cand_id",
                        (version,)).fetchall()
    return [(int(r[0]), float(r[1]), bool(r[2])) for r in rows if int(r[0]) not in skip]


def load(conn: sqlite3.Connection, name: str) -> List[Member]:
    rows = conn.execute("SELECT * FROM trial_samples WHERE name = ? ORDER BY position", (name,)).fetchall()
    return [Member(int(r["cand_id"]), int(r["band"]), bool(r["title_only"]), float(r["score"]), int(r["position"]))
            for r in rows]


def ensure_sample(conn: sqlite3.Connection, name: str, version: str, skip: AbstractSet[int],
                  now: str) -> Tuple[List[Member], bool]:
    """(the sample, True when drawn now). An existing sample is reused unchanged."""
    have = load(conn, name)
    if have:
        return have, False
    members = draw(population(conn, version, skip))
    conn.executemany("INSERT INTO trial_samples (name, cand_id, position, band, title_only, score, model_version, "
                     "created_at) VALUES (?,?,?,?,?,?,?,?)",
                     [(name, m.cand_id, m.position, m.band, int(m.title_only), m.score, version, now) for m in members])
    conn.commit()
    return members, True
