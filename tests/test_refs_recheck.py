"""The one-time re-check of matched key citations: what it asks Crossref, and what it leaves alone."""

import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List

from zotwise.refs.cache import CROSSREF_SCHEMA
from zotwise.refs.recheck import recheck_matches

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


class _Client:
    def __init__(self) -> None:
        self.urls: List[str] = []

    def get(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.urls.append(url)
        return {"message": {"DOI": "10.1/x", "type": "journal-article", "title": ["T"]}}


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(CROSSREF_SCHEMA)
    return conn


def test_a_matched_row_without_a_doi_is_not_asked_about_and_stays_unconfirmed():
    conn = _conn()
    conn.execute("INSERT INTO strings (ref_hash, reference_string, status, doi, cr_family, rule_version) "
                 "VALUES ('h', 'Smith J. 2001. A paper.', 'matched', NULL, 'Smith', 2)")
    client = _Client()
    stats = recheck_matches(client, conn, NOW)   # type: ignore[arg-type]
    assert client.urls == []          # an empty DOI would ask Crossref for its works list page
    row = conn.execute("SELECT status, rule_version FROM strings").fetchone()
    assert (row["status"], row["rule_version"]) == ("matched", 2)
    assert stats.checked == 0 and stats.demoted == []
