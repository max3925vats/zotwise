"""`discovery enrich --refresh titles`: a one-time local pass, no network.

Titles stored before the builders passed them through `records.title_text` can carry JATS, HTML or MathML. This
pass cleans every stored candidate's title in place and recomputes its `title_key`. Two candidates whose keys
now agree are reported, not merged: merging would move sightings, scores and verdicts, which is a decision of
its own. The vector cache is keyed by text, so only the changed titles are embedded again on the next run.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List

from .records import title_text
from .store import _surname, title_key

TITLES = "titles"


@dataclass
class TitleRefresh:
    checked: int = 0
    changed: int = 0
    collisions: Dict[str, List[int]] = field(default_factory=dict)    # title_key -> cand_ids sharing it


def refresh_titles(conn: sqlite3.Connection) -> TitleRefresh:
    """Cleans stored titles and recomputes their keys, in one transaction; reports key collisions."""
    stats = TitleRefresh()
    changed_keys = set()
    for row in conn.execute("SELECT cand_id, title, authors FROM candidates").fetchall():
        stats.checked += 1
        clean = title_text(row["title"])
        if clean is None or clean == row["title"]:
            continue
        key = title_key(clean, _surname(json.loads(row["authors"] or "[]")))
        conn.execute("UPDATE candidates SET title = ?, title_key = ? WHERE cand_id = ?", (clean, key, row["cand_id"]))
        stats.changed += 1
        if key is not None:
            changed_keys.add(key)
    conn.commit()
    for key in sorted(changed_keys):
        ids = [int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE title_key = ? ORDER BY cand_id",
                                               (key,))]
        if len(ids) > 1:
            stats.collisions[key] = ids
    return stats


def summary_lines(stats: TitleRefresh, verbose: bool) -> List[str]:
    lines = [f"discovery enrich --refresh titles: {stats.checked} stored titles, {stats.changed} cleaned; "
             f"{len(stats.collisions)} title keys now shared by more than one candidate (not merged)"]
    if stats.collisions and verbose:
        lines += [f"  {key}: candidates {', '.join(map(str, ids))}" for key, ids in stats.collisions.items()]
    elif stats.collisions:
        lines.append("  the shared keys and their candidates with --verbose")
    return lines


__all__ = ["TITLES", "TitleRefresh", "refresh_titles", "summary_lines"]
