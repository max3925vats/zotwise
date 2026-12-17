"""`discovery backlog rank`: enrich what `match` did not reach and score every
backlog-only candidate with the current cold-start score, under the current model version and the weekly bar.

The scorer is prefilter's, restricted to the backlog-only candidates (`only`), so the bar and its centering
means are the weekly ones and the cuts that are on remove candidates as usual. A later model version (the library
changed) makes `rank` rescore them. Triage reads the scores of the one version the window was ranked under
(windows.ranked_version), so a cold refit leaves a window on its version and a re-rank moves it to the newest; a
member with no score under it waits for the next rank. A member an enriching rank tries and cannot score (nothing
to embed) is marked under the rank's version (windows.mark_unscored): triage then counts it as could not be scored,
never triages it and does not keep its window open for it. A rank under --no-enrich marks nothing: it fetched
nothing, so a member with no text there may only be waiting for enrichment. Rerunning scores nothing new.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Optional, Sequence

from ...config import Config
from ...net.http import JsonClient
from ...related.embeddings import EmbedderFactory
from ..prefilter import ScoreStats, score_candidates, summary_lines
from ..store import alert_backlog_only
from .windows import mark_unscored


@dataclass
class RankReport:
    stats: ScoreStats
    candidates: int = 0               # backlog-only candidates
    scored_now: int = 0
    title_only: int = 0               # of those scored under the current version
    above: Dict[str, str] = field(default_factory=dict)       # kind -> "n of m (share)"
    deciles: List[float] = field(default_factory=list)        # 10th, 20th, ... 90th percentile scores
    left: int = 0                     # scored under the current version, not in the library, not cut, not triaged
    unscored: int = 0                 # tried under the current version and could not be scored (no title to embed)
    enriched: bool = True             # False under --no-enrich: the unscored are not marked, only counted
    name: str = "backlog"             # the command, for the report's first line
    # The backfill's counts per month of publication: month -> (candidates, scored, above the bar).
    months: Dict[str, List[int]] = field(default_factory=dict)
    ids: List[int] = field(default_factory=list)              # the candidates counted: ours, outside the library
    scored_ids: List[int] = field(default_factory=list)       # scored under the current version, not cut
    above_ids: List[int] = field(default_factory=list)


def _decile_points(scores: List[float]) -> List[float]:
    if not scores:
        return []
    s = sorted(scores)
    return [s[min(len(s) - 1, int(round(q / 10 * (len(s) - 1))))] for q in range(1, 10)]


def rank(conn: sqlite3.Connection, cfg: Config, items: Sequence[Dict[str, Any]], client: Optional[JsonClient],
         now: datetime, factory: Optional[EmbedderFactory] = None, ours: Optional[AbstractSet[int]] = None,
         name: str = "backlog") -> RankReport:
    """Scores the backlog-only candidates (alert sightings; `ours` another set, the backfill's); `client` None
    skips enrichment (`--no-enrich`)."""
    ours = alert_backlog_only(conn) if ours is None else ours
    stats = score_candidates(cfg, conn, items, client, now, factory, only=set(ours))
    # Scoring has just set `in_library`: papers already in the library are left out of every count here, as the
    # backlog and backfill status lines leave them out.
    library = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")}
    ours = set(ours) - library
    report = RankReport(stats, candidates=len(ours), scored_now=stats.scored, name=name, ids=sorted(ours),
                        enriched=client is not None)
    if stats.bar is None:
        return report
    version = stats.bar.model_version
    rows = conn.execute("SELECT s.cand_id, s.score, s.above_bar, c.title_only FROM scores s "
                        "JOIN candidates c USING (cand_id) WHERE s.model_version = ?", (version,)).fetchall()
    mine = [r for r in rows if int(r["cand_id"]) in ours and int(r["cand_id"]) not in stats.excluded]
    report.title_only = sum(1 for r in mine if r["title_only"])
    report.scored_ids = [int(r["cand_id"]) for r in mine]
    report.above_ids = [int(r["cand_id"]) for r in mine if r["above_bar"]]
    # Ours, not cut, and still with no score under this version: tried and could not be scored.
    unscored = ours - set(stats.excluded) - {int(r["cand_id"]) for r in rows}
    # Only a rank that enriched first writes marks; under --no-enrich the member is counted as not scored and
    # marked by the next enriching rank. What makes a member unscorable is a missing title (an abstract alone is
    # not embedded, and enrichment fills abstracts, never a title).
    if client is not None:
        mark_unscored(conn, unscored, version, now)
        conn.commit()
    report.unscored = len(unscored)
    for kind, flag in (("title and abstract", 0), ("title only", 1)):
        group = [r for r in mine if int(r["title_only"] or 0) == flag]
        n = sum(1 for r in group if r["above_bar"])
        report.above[kind] = f"{n} of {len(group)}" + (f" ({n / len(group):.0%})" if group else "")
    report.deciles = _decile_points([float(r["score"]) for r in mine])
    triaged = {int(r[0]) for r in conn.execute("SELECT DISTINCT cand_id FROM triage")}
    report.left = sum(1 for r in mine if int(r["cand_id"]) not in triaged)
    return report


def rank_lines(report: RankReport) -> List[str]:
    lines = [f"{report.name} rank: {report.candidates} {report.name}-only candidates; scored now {report.scored_now}"]
    lines += [f"  {line}" for line in summary_lines(report.stats)]
    if report.stats.bar is not None:
        lines.append(f"Under model {report.stats.bar.model_version}: title only {report.title_only}; above the cold "
                     "bar: " + ", ".join(f"{k} {v}" for k, v in report.above.items()))
        if report.deciles:
            lines.append("Score deciles (10th to 90th): " + ", ".join(f"{x:.3f}" for x in report.deciles))
        if not report.unscored:
            unscored = ""
        elif report.enriched:
            unscored = f"; could not be scored {report.unscored} (no title to embed; never triaged)"
        else:
            unscored = f"; not scored {report.unscored} (no title to embed; the next rank with enrichment marks them)"
        lines.append(f"Left to triage: {report.left}{unscored}")
    for month, (n, scored, above) in sorted(report.months.items()):
        lines.append(f"  {month}: candidates {n}, scored {scored}, above the bar {above}")
    return lines


__all__ = ["RankReport", "rank", "rank_lines"]
