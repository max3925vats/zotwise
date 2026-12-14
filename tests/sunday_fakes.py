"""Fakes for the Sunday run's tests (labels, note, past notes): a candidates store under tmp_path with candidates,
sightings, scores and triage rows written directly, and inventory items. No network, no model."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from zotwise.config import Config
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.triage.store import ensure_tables

NOW = datetime(2026, 11, 22, 6, 0, tzinfo=timezone.utc)
VERSION = "cold-2026-11-22-0123abcd"
HIC = "Hydrophobic interaction chromatography"


def config(tmp: Path) -> Config:
    cfg = Config(vault_root=tmp / "vault", data_dir=tmp / "data")
    cfg.vault_root.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def store(cfg: Config):
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    return conn


def add(conn, title: str, doi: Optional[str] = None, feeds: Sequence[str] = ("journal",), score: float = 0.9,
        verdict: Optional[str] = "read", reason: str = "Matches the HIC hub", hubs: Sequence[str] = (HIC,),
        preprint: bool = False, authors: Sequence[str] = ("Lee", "Kim"), venue: Optional[str] = "J Chromatogr A",
        year: Optional[int] = 2026, abstract: Optional[str] = "An abstract.", run_id: str = "run1") -> int:
    """One candidate, seen by `feeds`, scored, and triaged with `verdict` (None: no triage row)."""
    cand = Candidate(title=title, doi=doi, venue=venue, year=year, abstract=abstract,
                     abstract_source="crossref" if abstract else None, is_preprint=preprint,
                     authors=tuple({"family": a, "given": "A"} for a in authors))
    cid = 0
    for feed in feeds:
        cid = upsert(conn, cand, feed, "d", run_id, NOW)
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?,?,?,?,?,?)", (cid, VERSION, "{}", score, 1, NOW.isoformat()))
    if verdict is not None:
        conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, hubs, model, mode, batch_id, time, "
                     "run_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (cid, "h1", verdict, reason, json.dumps(list(hubs)), "m", "subscription", "b", NOW.isoformat(),
                      run_id))
    conn.commit()
    return cid


def give_up(conn, cid: int, reason: str = "refused by every model") -> None:
    conn.execute("INSERT INTO triage_failures (cand_id, prompt_hash, fails, reason, time) VALUES (?,?,?,?,?)",
                 (cid, "h1", 2, reason, NOW.isoformat()))
    conn.commit()


def show(conn, cid: int, days_ago: int, section: str = "read", doi: Optional[str] = None,
         note_file: Optional[str] = None) -> None:
    day = (NOW - timedelta(days=days_ago)).date().isoformat()
    conn.execute("INSERT INTO shown (cand_id, note_date, section, doi, note_file) VALUES (?,?,?,?,?)",
                 (cid, day, section, doi, note_file))
    conn.commit()


def item(title: str, doi: Optional[str] = None, surname: str = "Lee", added_days_ago: int = 1,
         pdf: bool = True) -> Dict[str, Any]:
    added = (NOW - timedelta(days=added_days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = f"K{int(hashlib.sha256(title.encode('utf-8')).hexdigest(), 16) % 10**7:07d}"
    atts = [{"attachment_key": f"A{key[1:]}", "is_pdf": True, "link_mode": "imported_file", "path": "/x.pdf",
             "sha256": hashlib.sha256(key.encode("utf-8")).hexdigest()}] if pdf else []
    return {"item_key": key, "title": title, "doi": doi, "first_author": {"last": surname}, "collections": [],
            "date_added": added, "date_modified": added, "attachments": atts}


def labels(conn) -> Dict[int, tuple]:
    return {int(r[0]): (r[1], r[2], r[3]) for r in conn.execute("SELECT cand_id, label, weight, source FROM labels")}
