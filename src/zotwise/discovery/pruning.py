"""Feed pruning by marginal yield, and `discovery feeds`.

Only weekly notes count: `shown` rows of the sections read (close and adjacent before paper-triage 0.3.0),
preprint and scholar_alert, with sightings from runs of kind `run` (backlog and backfill notes come from a different feed mix). Units are each feed, and each
source within a feed: journal by ISSN, topic by topic ID, author by followed author, europepmc by query name,
preprint by server (the sighting detail), scholar_alert by the alert's query or author (`alert_messages`),
keyword by query name; citation and s2_similar are units as whole feeds only (their detail is a seed DOI).

For a unit, n is its shown items and k its shown positives (`zotero_save`) that no other unit found (for a feed,
no other feed). With a Beta(1, 1) prior the posterior probability that the marginal yield is above 1 percent is
the Beta(1 + k, 1 + n - k) tail above 0.01, which equals P(Binomial(n + 1, 0.01) <= k), a finite sum, so no
statistics library is needed. A unit is proposed for dropping when n >= 200 and that probability is below 0.05.
Nothing is dropped here: the lists are edited by hand after a yes. Reads only.
"""

import math
import sqlite3
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

WEEKLY_SECTIONS = ("read", "close", "adjacent", "preprint", "scholar_alert")
MIN_SHOWN = 200
YIELD = 0.01
ALPHA = 0.05
FEED = "feed"     # the unit kind of a whole feed; a source unit's kind is its feed's name
FEED_ONLY = ("citation", "s2_similar")    # sighting detail is a seed DOI, not a source to drop

Unit = Tuple[str, str]   # (kind, name): ("feed", "journal") or ("journal", "0021-9673")


def tail_above(k: int, n: int, p: float = YIELD) -> float:
    """P(yield > p) under Beta(1 + k, 1 + n - k): P(Binomial(n + 1, p) <= k)."""
    m = n + 1
    # Each term in log space: math.comb overflows a float once n reaches a few thousand.
    log_p, log_q = math.log(p), math.log1p(-p)
    total = sum(math.exp(math.lgamma(m + 1) - math.lgamma(i + 1) - math.lgamma(m - i + 1) + i * log_p
                         + (m - i) * log_q) for i in range(min(k, m) + 1))
    return float(min(1.0, total))


@dataclass(frozen=True)
class UnitYield:
    unit: Unit
    shown: int
    positives: int
    marginal: int

    @property
    def probability(self) -> float:
        return tail_above(self.marginal, self.shown)

    @property
    def proposed(self) -> bool:
        return self.shown >= MIN_SHOWN and self.probability < ALPHA

    def label(self) -> str:
        kind, name = self.unit
        return f"feed {name}" if kind == FEED else f"{kind} {name}"


def _shown(conn: sqlite3.Connection) -> Set[int]:
    marks = ", ".join("?" * len(WEEKLY_SECTIONS))
    return {int(r[0]) for r in conn.execute(f"SELECT DISTINCT cand_id FROM shown WHERE section IN ({marks})",
                                            WEEKLY_SECTIONS)}


def _positives(conn: sqlite3.Connection) -> Set[int]:
    return {int(r[0]) for r in conn.execute("SELECT cand_id FROM labels WHERE label = 'pos' AND source = 'zotero_save'")}


def _alert_queries(conn: sqlite3.Connection) -> Dict[str, str]:
    try:
        return {str(r[0]): str(r[1] or "unknown alert") for r in
                conn.execute("SELECT msg_uid, alert_query FROM alert_messages")}
    except sqlite3.OperationalError:
        return {}


def units_by_candidate(conn: sqlite3.Connection, shown: Set[int]) -> Dict[int, Set[Unit]]:
    """Shown candidate -> every unit (feed and source) that sighted it in a run of kind `run`."""
    queries = _alert_queries(conn)
    out: Dict[int, Set[Unit]] = {c: set() for c in shown}
    rows = conn.execute("SELECT g.cand_id, g.feed, g.detail FROM sightings g JOIN runs r ON r.run_id = g.run_id "
                        "WHERE r.kind = 'run'").fetchall()
    for cand_id, feed, detail in rows:
        cid = int(cand_id)
        if cid not in out:
            continue
        source = queries.get(str(detail), "unknown alert") if feed == "scholar_alert" else str(detail)
        out[cid].add((FEED, str(feed)))
        # A sighting with no detail (a topic-feed work none of whose topics was in its batch) has no source to
        # drop; it counts for its feed only.
        if feed not in FEED_ONLY and detail:
            out[cid].add((str(feed), source))
    return out


def yields(conn: sqlite3.Connection) -> List[UnitYield]:
    """Every unit with at least one shown item: proposals first, then by shown items, most first."""
    shown = _shown(conn)
    positives = _positives(conn) & shown
    by_cand = units_by_candidate(conn, shown)
    counts: Dict[Unit, List[int]] = {}
    for cid, units in by_cand.items():
        feeds = {u for u in units if u[0] == FEED}
        sources = units - feeds
        for unit in units:
            c = counts.setdefault(unit, [0, 0, 0])
            c[0] += 1
            if cid in positives:
                c[1] += 1
                peers = feeds if unit[0] == FEED else sources
                c[2] += int(peers == {unit})
    got = [UnitYield(u, *c) for u, c in counts.items()]
    return sorted(got, key=lambda y: (not y.proposed, y.unit[0] != FEED, -y.shown, y.unit))


def proposal_count(conn: Optional[sqlite3.Connection]) -> int:
    if conn is None:
        return 0
    try:
        return sum(1 for y in yields(conn) if y.proposed)
    except sqlite3.OperationalError:
        return 0


def report_lines(conn: Optional[sqlite3.Connection]) -> List[str]:
    """`discovery feeds`: proposals, then every unit with n, positives, marginal positives and P."""
    if conn is None:
        return ["No store yet"]
    got = yields(conn)
    proposed = [y for y in got if y.proposed]
    lines = [f"Pruning proposals (shown {MIN_SHOWN} or more, P(marginal yield above 1 percent) below {ALPHA}): "
             f"{len(proposed)}"]
    lines += [f"  drop {y.label()}: shown {y.shown}, marginal positives {y.marginal}, P {y.probability:.3f}"
              for y in proposed]
    lines.append("Nothing is dropped here: the lists are edited by hand after your yes.")
    lines.append(f"{'unit':<40} {'shown':>6} {'pos':>5} {'marginal':>9} {'P':>7}")
    lines += [f"{y.label():<40} {y.shown:>6} {y.positives:>5} {y.marginal:>9} {y.probability:>7.3f}" for y in got]
    if not got:
        lines.append("No weekly note has shown anything yet")
    return lines
