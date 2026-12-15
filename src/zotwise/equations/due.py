"""Which null equations are due.

The corpus is the newest JSON per item key (the loader the database build uses), never
corpus.sqlite. An equation is due when its JSON expression is null, its `evidence_location` names a PDF page,
the item has exactly one PDF in its Zotero storage folder, the store has no current answer for this
extraction, and it is not marked refused on the run's model. Equations of items named with `--keys` are never
held back as refused; with `--redo`, their stored answers other than `transcribed` are due again.
"""

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..config import Config
from ..eligibility import corpus_paths
from ..render.corpus import newest_per_key
from ..render.errors import RenderError
from ..render.labels import assign_labels
from ..render.md import text
from .store import TRANSCRIBED, Current, read_current, read_refused

# The one `evidence_location` page form of the paper-extract skill: "p. 147; PDF p. 2; 2.1. ...".
PDF_PAGE = re.compile(r"\bPDF p\.\s*(\d+)")


class DueError(Exception):
    """The corpus or the state database cannot be read, or a named item is not in the corpus."""


@dataclass(frozen=True)
class Equation:
    """One null equation of one extraction. `position` is 1-based, as in the corpus database."""

    item_key: str
    position: int
    label: str                       # the corpus display label: "Eq. 7", "Unnumbered eq. 2"
    numbered: bool
    extracted_at: str
    page: Optional[int]
    defines: str = ""
    symbols: Tuple[Tuple[str, str], ...] = ()

    @property
    def id(self) -> str:
        return f"{self.item_key}#{self.position}"


@dataclass(frozen=True)
class Due:
    eq: Equation
    pdf: Path

    @property
    def image(self) -> str:
        return page_image(self.eq.item_key, self.eq.page or 0)


@dataclass
class Plan:
    nulls: List[Equation] = field(default_factory=list)
    due: List[Due] = field(default_factory=list)
    no_page: List[Equation] = field(default_factory=list)
    no_pdf: List[Equation] = field(default_factory=list)
    stored: List[Equation] = field(default_factory=list)
    held: List[Due] = field(default_factory=list)       # due, but refused on the run's model before
    # Why every equation counts as having no PDF this run (the Zotero snapshot is missing); empty otherwise.
    no_snapshot: str = ""


def no_snapshot_line(p: Plan) -> List[str]:
    """The line saying why nothing has a PDF this run, when the Zotero snapshot is missing."""
    if not p.no_snapshot:
        return []
    return [f"No Zotero snapshot, so every equation counts as having no PDF until it is back ({p.no_snapshot})"]


def page_image(item_key: str, page: int) -> str:
    return f"{item_key}_p{page}.png"


def page_of(location: object) -> Optional[int]:
    m = PDF_PAGE.search(str(location or ""))
    return int(m.group(1)) if m and int(m.group(1)) >= 1 else None


def _symbols(eq: Dict) -> Tuple[Tuple[str, str], ...]:
    out = []
    for s in eq.get("symbols") or []:
        if isinstance(s, dict) and text(s.get("symbol")):
            out.append((text(s.get("symbol")) or "", text(s.get("meaning")) or ""))
    return tuple(out)


def record_nulls(key: str, record: Dict) -> List[Equation]:
    """The null equations of one record, in record order."""
    eqs = [e for e in record.get("key_equations") or [] if isinstance(e, dict)]
    if not eqs:
        return []
    source = record.get("source")
    extracted_at = str(source.get("extracted_at") or "") if isinstance(source, dict) else ""
    labels = assign_labels(eqs, key, warn=False)
    return [Equation(key, i, lab.display, not lab.display.startswith("Unnumbered"), extracted_at,
                     page_of(e.get("evidence_location")), text(e.get("defines")) or "", _symbols(e))
            for i, (e, lab) in enumerate(zip(eqs, labels), 1) if text(e.get("expression")) is None]


def corpus_records(cfg: Config, keys: Sequence[str] = ()) -> Dict[str, Dict]:
    """item key -> newest record, only `keys` when given. Raises DueError naming a key not in the corpus."""
    return _records(cfg, keys)[0]


def _records(cfg: Config, keys: Sequence[str] = ()) -> Tuple[Dict[str, Dict], str]:
    """(item key -> newest record, why there is no Zotero snapshot or "")."""
    # Only papers in the corpus: a held-out paper's current PDF is not the one its equations were read from.
    # Without a Zotero snapshot there is nothing to judge eligibility by: every newest JSON, as before, and the
    # caller counts each as having no PDF, since a held-out paper's PDF would otherwise be read.
    no_snapshot = ""
    try:
        paths = {p.stem: p for p in corpus_paths(cfg)}
    except RenderError as exc:
        no_snapshot = str(exc)
        paths = {p.stem: p for p in newest_per_key(cfg.out_dir)}
    missing = [k for k in keys if k not in paths]
    if missing:
        raise DueError(f"not in the corpus (no extraction JSON): {', '.join(missing)}")
    out = {}
    for key in (sorted(set(keys)) if keys else sorted(paths)):
        try:
            out[key] = json.loads(paths[key].read_bytes())
        except (OSError, ValueError) as exc:
            raise DueError(f"{paths[key].name} cannot be read as JSON: {exc}") from None
    return out, no_snapshot


def attachments(state_path: Path) -> Dict[str, str]:
    """item key -> its PDF's attachment key, from state.sqlite (read-only)."""
    if not state_path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
        try:
            return {k: a for k, a in conn.execute("SELECT item_key, attachment_key FROM items") if a}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise DueError(f"{state_path.name} cannot be read: {exc}") from None


def storage_dir(cfg: Config) -> Path:
    """Zotero's storage folder: <zotero_data_dir>/storage, ~/Zotero/storage when it is not configured."""
    return (cfg.zotero_data_dir or Path.home() / "Zotero") / "storage"


def pdf_for(storage: Path, attachment_key: Optional[str]) -> Optional[Path]:
    """The one PDF in the attachment's folder; None with none, several or an unreadable folder (counted as
    "no PDF")."""
    if not attachment_key:
        return None
    folder = storage / attachment_key
    try:
        pdfs = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"] if folder.is_dir() else []
    except OSError:
        # A folder that cannot be listed (permissions, a storage volume gone) is a paper without a PDF this run,
        # not a crash of the whole status or run.
        return None
    return pdfs[0] if len(pdfs) == 1 else None


def plan(cfg: Config, model: str, keys: Sequence[str] = (), redo: bool = False,
         current: Optional[Current] = None) -> Plan:
    """Every null equation sorted into due, held, stored, no page and no PDF, items in key order."""
    records, no_snapshot = _records(cfg, keys)
    current = current if current is not None else read_current(cfg.equations_path)
    marked = {(m.item_key, m.position, m.extracted_at) for m in read_refused(cfg.equations_path) if m.model == model}
    atts, storage = attachments(cfg.state_path), storage_dir(cfg)
    pdfs: Dict[str, Optional[Path]] = {}
    out = Plan(no_snapshot=no_snapshot)
    for key, record in records.items():
        for eq in record_nulls(key, record):
            out.nulls.append(eq)
            if eq.page is None:
                out.no_page.append(eq)
                continue
            # A stored answer is read before the PDF: it needs none, so it counts as stored even while the PDF
            # (or the snapshot that finds it) is missing.
            row = current.matching(key, eq.position, eq.extracted_at)
            if row is not None and not (redo and keys and row.status != TRANSCRIBED):
                out.stored.append(eq)
                continue
            if key not in pdfs:
                # No snapshot: no PDF for anyone this run; the equations come due again once it is back.
                pdfs[key] = None if no_snapshot else pdf_for(storage, atts.get(key))
            pdf = pdfs[key]
            if pdf is None:
                out.no_pdf.append(eq)
            elif not keys and (key, eq.position, eq.extracted_at) in marked:
                out.held.append(Due(eq, pdf))
            else:
                out.due.append(Due(eq, pdf))
    return out


def pages_of(due: Iterable[Due]) -> List[Tuple[str, int]]:
    """The distinct (item, page) pairs, in first-seen order."""
    seen: Dict[Tuple[str, int], None] = {}
    for d in due:
        seen.setdefault((d.eq.item_key, d.eq.page or 0), None)
    return list(seen)
