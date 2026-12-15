"""The one-time re-check of matched key citations against the matching rules of RULE_VERSION 3.

Matches made before RULE_VERSION 3 are checked once against the two rules that changed: the surname
(leading tokens joined only across particles) and the record type (no preprint, no update notice).
The surname is checked against the stored Crossref family name; the type is not stored for those
matches, so Crossref is asked again by the matched DOI. A match that now fails becomes unmatched,
keeping the Crossref record it had matched in its cr_ columns. Every row checked is stamped with the
current rule version, so this happens once. It is the only re-query of matched strings.
"""

import logging
import sqlite3
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Union

from .client import CROSSREF_API, Blocked, JsonClient, NetworkError
from .match import RULE_VERSION, record_type_ok, string_surname_ok, work_from_message

logger = logging.getLogger(__name__)
STOP_AFTER_FAILURES = 3


@dataclass
class RecheckStats:
    due: int = 0
    checked: int = 0
    failed: int = 0
    demoted: List[Dict[str, Any]] = field(default_factory=list)   # string, reason and the record it had matched
    stopped: Optional[str] = None


def due(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM strings WHERE status = 'matched' AND COALESCE(rule_version, 1) < ? "
                             "ORDER BY reference_string", (RULE_VERSION,)))


def _demote(conn: sqlite3.Connection, row: Union[sqlite3.Row, Mapping[str, Any]], reason: str, now: datetime, stats: RecheckStats) -> None:
    conn.execute("UPDATE strings SET status = 'unmatched', doi = NULL, reason = ?, rule_version = ?, queried_at = ? "
                 "WHERE ref_hash = ?", (reason, RULE_VERSION, now.isoformat(), row["ref_hash"]))
    stats.demoted.append({"reference_string": row["reference_string"], "reason": reason, "cr_doi": row["cr_doi"],
                          "cr_family": row["cr_family"], "cr_year": row["cr_year"], "cr_title": row["cr_title"],
                          "cr_type": row["cr_type"]})
    logger.info("refs-recheck demoted (%s): %s", reason, row["reference_string"][:120])


def recheck_matches(client: JsonClient, conn: sqlite3.Connection, now: datetime,
                    limit: Optional[int] = None) -> RecheckStats:
    rows = due(conn)
    stats = RecheckStats(due=len(rows))
    consecutive = 0
    for row in rows[:limit] if limit else rows:
        if not string_surname_ok(row["reference_string"], row["cr_family"]):
            _demote(conn, row, "surname", now, stats)
        elif not row["doi"]:
            # Nothing to look up: an empty DOI would fetch Crossref's works list page and "confirm" the row
            # from whatever record that returns. It stays as it was, unconfirmed.
            logger.warning("refs-recheck skipped a matched string with no DOI: %s", row["reference_string"][:120])
            continue
        else:
            try:
                body = client.get(f"{CROSSREF_API}/works/{urllib.parse.quote(row['doi'], safe='')}", {})
            except Blocked as exc:
                stats.failed += 1
                stats.stopped = str(exc)
                break
            except NetworkError as exc:
                stats.failed += 1
                logger.warning("refs-recheck failed, match kept for the next run: %s", exc)
                consecutive += exc.outage
                if consecutive >= STOP_AFTER_FAILURES:
                    stats.stopped = f"Crossref unreachable after {consecutive} failed requests: {exc}"
                    break
                continue
            consecutive = 0
            if body is None or not body.get("message"):
                # The matched DOI is gone from Crossref: its type cannot be confirmed, and a missing link
                # costs less than a wrong one.
                _demote(conn, row, "recheck_not_in_crossref", now, stats)
            else:
                work = work_from_message(body["message"])
                if record_type_ok(work):
                    conn.execute("UPDATE strings SET rule_version = ?, cr_type = ?, cr_update = ? WHERE ref_hash = ?",
                                 (RULE_VERSION, work.kind, int(work.update_to), row["ref_hash"]))
                else:
                    conn.execute("UPDATE strings SET cr_type = ?, cr_update = ? WHERE ref_hash = ?",
                                 (work.kind, int(work.update_to), row["ref_hash"]))
                    _demote(conn, {**dict(row), "cr_type": work.kind}, "record_type", now, stats)
        stats.checked += 1
        conn.commit()
    return stats
