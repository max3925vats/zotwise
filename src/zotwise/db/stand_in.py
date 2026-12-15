"""Stand-in records, from the corpus database, for corpus JSONs that cannot be read.

A file that breaks has not left the corpus: the database build carries its rows over from the previous database,
and the index and the hubs keep its concepts from those same rows. Otherwise a concept only that paper carried
would leave the index and its hub would be deleted, or parked when edited, until the file is fixed.
"""

import logging
import sqlite3
from pathlib import Path
from typing import Any, Collection, Dict, List

from ..render.concepts import BUCKETS
from ..render.errors import RenderError
from ..render.fields import has_used_as
from .schema import SCHEMA_VERSION

logger = logging.getLogger(__name__)


def stand_in_records(db: Path, keys: Collection[str]) -> Dict[str, Dict[str, Any]]:
    """Item key -> a record holding only what the index and a hub row read (concepts, the bib fields, study
    type, core finding, skill version), rebuilt from the database's rows. A key the database lacks gets none,
    as does every key when the database is missing, unreadable or at another schema."""
    if not keys or not db.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        logger.warning("corpus database unreadable, unreadable records keep no concepts: %s", exc)
        return {}
    marks = ", ".join("?" * len(keys))
    wanted = list(keys)
    try:
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if version is None or version[0] != SCHEMA_VERSION:
            return {}
        papers = conn.execute(
            "SELECT item_key, skill_version, title, year, venue, doi, item_type, study_type, study_type_secondary,"
            f" core_finding FROM papers WHERE item_key IN ({marks})", wanted).fetchall()
        concepts = conn.execute(f"SELECT item_key, category, name, used_as FROM paper_concepts "
                                f"WHERE item_key IN ({marks}) ORDER BY rowid", wanted).fetchall()
    except sqlite3.Error as exc:
        logger.warning("corpus database unreadable, unreadable records keep no concepts: %s", exc)
        return {}
    finally:
        conn.close()
    out: Dict[str, Dict[str, Any]] = {}
    for key, version_, title, year, venue, doi, item_type, study, study2, finding in papers:
        out[key] = {"source": {"item_key": key, "skill_version": version_},
                    "bib": {"title": title, "year": year, "venue": venue, "doi": doi, "item_type": item_type},
                    "study_type": study, "study_type_secondary": study2, "core_finding": finding,
                    "concepts": {b: [] for b in BUCKETS}}
    for key, bucket, name, used_as in concepts:
        record = out.get(key)
        if record is None or bucket not in record["concepts"]:
            continue
        items: List[Any] = record["concepts"][bucket]
        # The item shape of the record's own skill version: objects with used_as from that version on.
        items.append({"name": name, "used_as": used_as} if _has_used_as(record) else name)
    return out


def _has_used_as(record: Dict[str, Any]) -> bool:
    try:
        return has_used_as(record)
    except RenderError:     # a version that does not parse: plain names, as before 0.6.0
        return False


__all__ = ["stand_in_records"]
