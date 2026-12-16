"""Corpus eligibility: which extracted papers the corpus and every reader of it include.

One rule for every reader that enumerates library papers (the corpus build, pass A's hub rows and concept
index, related works, summaries inputs, the checks): an extracted item is out of the corpus when
- it is gone from Zotero (absent from the snapshot: merged away, deleted or in the trash);
- it has no current PDF (no file attachment whose file exists);
- its current PDF is not the one its newest JSON was read from: the hash of the bytes a session would read now
  (`sha256_read`) differs from the `sha256_read` state recorded at its extraction, or, for a JSON with no state
  row (or a row with no hash), from the JSON's own `source.pdf_sha256` (state is what the runner
  measured; the JSON's field is only what the session wrote).
An item with no recorded hash at all (an extraction older than the state database) cannot be compared and stays
in. Its note still renders, with the warning line for its case.
"""

import logging
import sqlite3
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple


logger = logging.getLogger(__name__)


# The ingest package's __init__ imports its driver, which imports this module: the three helpers from
# ingest/queue.py are bound on first use instead of at import.
def file_pdfs(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    from .ingest.queue import file_pdfs as f
    return f(item)


def read_hash(att: Dict[str, Any]) -> Optional[str]:
    from .ingest.queue import read_hash as f
    return f(att)


def read_record(path: Path) -> Optional[Dict[str, Any]]:
    from .ingest.queue import read_record as f
    return f(path)

GONE, NO_PDF, PDF_CHANGED = "gone", "no_pdf", "pdf_changed"
WHY = {GONE: "gone from Zotero", NO_PDF: "no current PDF", PDF_CHANGED: "PDF changed since extraction"}


@dataclass(frozen=True)
class Extracted:
    """What state recorded at an item's newest kept extraction, for JSONs without their own hash."""

    sha256_read: Optional[str]
    sha256_zotero: Optional[str]


def latest_from_state(state_path: Path) -> Dict[str, Extracted]:
    """Item key -> its newest kept extraction's hashes, read-only; empty when there is no state database. A
    model-mismatch row whose JSON a rerun moved to _invalid/ (the previous JSON restored) is not the JSON in
    out/, so its hashes would describe the wrong file: it is skipped."""
    if not state_path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute("""SELECT item_key, sha256_read, sha256_zotero FROM extractions
                               WHERE id IN (SELECT MAX(id) FROM extractions WHERE outcome IN ('ok', 'model_mismatch')
                                            AND COALESCE(json_path, '') NOT LIKE '%/_invalid/%'
                                            GROUP BY item_key)""").fetchall()
    except sqlite3.Error as exc:
        logger.warning("state database unreadable for eligibility, JSON hashes alone used: %s", exc)
        rows = []
    finally:
        conn.close()
    return {r[0]: Extracted(r[1], r[2]) for r in rows}


def json_hash(record: Mapping[str, Any], extracted: Optional[Extracted]) -> Optional[str]:
    """The hash of the PDF the newest JSON was read from: state's `sha256_read` first, the JSON's field only
    when state recorded none."""
    if extracted is not None and extracted.sha256_read:
        return extracted.sha256_read
    source = record.get("source")
    sha = source.get("pdf_sha256") if isinstance(source, dict) else None
    return sha if isinstance(sha, str) and sha else None


def why_out(item: Optional[Mapping[str, Any]], record: Mapping[str, Any],
            extracted: Optional[Extracted]) -> Optional[str]:
    """GONE, NO_PDF or PDF_CHANGED for an item held out, None for one in the corpus."""
    if item is None:
        return GONE
    pdfs = [a for a in file_pdfs(dict(item)) if a.get("exists")]
    if not pdfs:
        return NO_PDF
    read_from = json_hash(record, extracted)
    if read_from is None:
        return None          # nothing to compare against: kept, as before this rule
    for att in pdfs:
        now = read_hash(att)
        if now is not None and now == read_from:
            return None
        # An inventory from before sha256_read gives a wrapped file no read hash: its Zotero file hash is compared
        # with the one state recorded at extraction instead.
        if now is None and extracted is not None and att.get("sha256") == extracted.sha256_zotero:
            return None
    return PDF_CHANGED


def classify(snapshot: Mapping[str, Mapping[str, Any]], records: Mapping[str, Mapping[str, Any]],
             latest: Mapping[str, Extracted]) -> Dict[str, str]:
    """Item key -> why it is out, for every extracted item held out of the corpus."""
    out = {}
    for key, record in records.items():
        why = why_out(snapshot.get(key), record, latest.get(key))
        if why is not None:
            out[key] = why
    return out


@dataclass
class Library:
    """The extracted library as the checks see it."""

    snapshot: Dict[str, Dict[str, Any]]
    records: Dict[str, Dict[str, Any]]
    latest: Dict[str, Extracted]
    why_out: Dict[str, str] = field(default_factory=dict)

    @cached_property
    def eligible(self) -> Set[str]:
        return set(self.records) - set(self.why_out)

    @cached_property
    def read_hash(self) -> Dict[str, Optional[str]]:
        """The current read hash of each item's single file PDF, None when unknown."""
        out: Dict[str, Optional[str]] = {}
        for key, item in self.snapshot.items():
            pdfs = [a for a in file_pdfs(item) if a.get("exists")]
            out[key] = read_hash(pdfs[0]) if len(pdfs) == 1 else None
        return out

    def json_hash(self, key: str) -> Optional[str]:
        return json_hash(self.records[key], self.latest.get(key))

    def extracted_at(self, key: str) -> Optional[str]:
        source = self.records.get(key, {}).get("source")
        value = source.get("extracted_at") if isinstance(source, dict) else None
        return value if isinstance(value, str) else None

    def cite(self, key: str) -> str:
        """"Surname Year" from Zotero, the JSON's bib when Zotero has none."""
        item = self.snapshot.get(key) or {}
        first = item.get("first_author") or {}
        bib = self.records.get(key, {}).get("bib") or {}
        authors = bib.get("authors") if isinstance(bib, dict) else None
        surname = first.get("last") or (str(authors[0]).split()[-1] if authors else "Unknown")
        return f"{surname} {item.get('year') or bib.get('year') or 'n.d.'}"

    def duplicates(self) -> Dict[str, List[str]]:
        from .checks.duplicates import duplicates
        return duplicates(self.records, set(self.snapshot))


def load_library(cfg: Any) -> Library:
    """Snapshot, newest JSON per key, state's extraction hashes, and who is out.

    Raises:
        RenderError: The Zotero snapshot is missing or unreadable.
    """
    from .render.corpus import newest_per_key
    from .render.zotero_meta import load_snapshot
    snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
    records = {p.stem: r for p in newest_per_key(cfg.out_dir) if (r := read_record(p)) is not None}
    latest = latest_from_state(cfg.state_path)
    return Library(snapshot, records, latest, classify(snapshot, records, latest))


def split(paths: Iterable[Path], snapshot: Mapping[str, Mapping[str, Any]],
          state_path: Path) -> Tuple[List[Path], Dict[str, str]]:
    """(the corpus JSON paths in the corpus, item key -> why for those held out). Every reader that enumerates
    library papers takes the first; pass B renders both, the held-out ones with their warning line. A JSON that
    does not parse stays in the first list, so its reader reports it, unless its paper is gone from Zotero: that is
    held out like any gone paper, whatever its JSON says, so nothing of it is carried."""
    latest = latest_from_state(state_path)
    kept: List[Path] = []
    held: Dict[str, str] = {}
    for path in paths:
        record = read_record(path)
        if record is None:
            why = GONE if snapshot.get(path.stem) is None else None
        else:
            why = why_out(snapshot.get(path.stem), record, latest.get(path.stem))
        if why is None:
            kept.append(path)
        else:
            held[path.stem] = why
    return kept, held


def corpus_paths(cfg: Any, snapshot: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[Path]:
    """The newest JSON per key of the items in the corpus, for readers outside the render.

    Raises:
        RenderError: No snapshot given and the Zotero snapshot is missing or unreadable.
    """
    from .render.corpus import newest_per_key
    if snapshot is None:
        from .render.zotero_meta import load_snapshot
        snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
    return split(newest_per_key(cfg.out_dir), snapshot, cfg.state_path)[0]
