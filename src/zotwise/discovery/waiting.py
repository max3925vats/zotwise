"""Saved from discovery, waiting for a PDF: for the Tuesday weekly note.

Discovery positives that were shown in a Sunday note and whose Zotero item has no PDF attachment (ingest's
`no_pdf`), with title, DOI link and days since the item was added. Reads the candidates store read-only and the
inventory the weekly run's ingest just wrote; an empty list leaves the heading out of the note.
"""

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..ingest.queue import file_pdfs
from .labels import POS, _day
from .store import _surname, normalize_doi, open_store_readonly, store_path, title_key


def _item_for(row: Any, by_doi: Dict[str, Dict[str, Any]], by_key: Dict[str, Dict[str, Any]]) -> Optional[Dict]:
    if row["doi"] and row["doi"] in by_doi:
        return by_doi[row["doi"]]
    key = row["title_key"] or title_key(row["title"], _surname(json.loads(row["authors"] or "[]")))
    return by_key.get(key) if key else None


def waiting_for_pdf(data_dir: Path, items: List[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    """[{title, doi, days}], longest waiting first; empty without a store."""
    conn = open_store_readonly(store_path(data_dir))
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT DISTINCT c.cand_id, c.doi, c.title, c.authors, c.title_key FROM labels l "
                            "JOIN candidates c USING (cand_id) JOIN shown s USING (cand_id) "
                            "WHERE l.label = ?", (POS,)).fetchall()
    except sqlite3.OperationalError:     # a store from before the shown columns: nothing to list
        rows = []
    finally:
        conn.close()
    by_doi = {d: i for i in items if (d := normalize_doi(i.get("doi")))}
    by_key = {k: i for i in items if (k := title_key(i.get("title"), (i.get("first_author") or {}).get("last")))}
    out = []
    for row in rows:
        item = _item_for(row, by_doi, by_key)
        if item is None or file_pdfs(item):
            continue
        added = _day(item.get("date_added"))
        out.append({"title": " ".join((item.get("title") or row["title"] or "").split()),
                    "doi": row["doi"] or normalize_doi(item.get("doi")),
                    "days": (today - added).days if added else None})
    return sorted(out, key=lambda w: (-(w["days"] or 0), w["title"]))


def waiting_lines(waiting: List[Dict[str, Any]]) -> List[str]:
    lines = []
    for w in waiting:
        link = f" [doi.org/{w['doi']}](https://doi.org/{w['doi']})" if w["doi"] else ""
        days = "waiting since an unknown day" if w["days"] is None else \
            f"waiting {w['days']} day{'s' if w['days'] != 1 else ''}"
        lines.append(f"- **{w['title']}**{link}, {days}")
    return lines
