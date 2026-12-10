"""`zotwise check calibrate [--sample N]`: score everything, apply no threshold.

Read only and safe beside other zotwise work: `corpus.sqlite` and `state.sqlite` are opened with `mode=ro`
URIs (a write raises), no lock is taken, nothing is requested from any service, PDFs are read from Zotero
storage read-only, and the only files written are `data/checks/calibration.md` and `calibration.tsv`.

Sets: real quotes on their own pages; the same quotes on the same page numbers of the rank-1 related paper and
of a random paper; 500 real quotes with one digit changed or one decimal point moved, on their own pages;
titles on their own PDF, a related and a random paper's; the known-bad cases; and per-page stats with the quote
scores on those pages, for the unreadable rule.
"""

import hashlib
import json
import logging
import random
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..render.zotero_meta import load_snapshot
from .attachments import MIN_TITLE_WORDS, doi_on_pages, first_pages_text, title_words
from .match import found_in, number_set, numbers, title_score
from . import pool
from .pages import PdfText, PdfUnavailable, item_text, pdf_bytes, pdf_path, read_text
from .quotes import COLUMNS, cited_pages, score_quote

logger = logging.getLogger(__name__)

SEED = 20261127
ALTERED = 500
QUOTE_SETS = ("quote_own", "quote_related", "quote_random", "quote_altered")
TITLE_SETS = ("title_own", "title_related", "title_random", "title_known_bad")
WRONG_QUOTES = ("quote_related", "quote_random")
# The known-bad cases are reported on their own, not counted as wrong pairs: the old shared-PDF pair may be two
# records of one paper, whose titles both belong on the file.
WRONG_TITLES = ("title_related", "title_random")


def open_ro(path: Path) -> sqlite3.Connection:
    """A read-only connection: any write through it raises sqlite3.OperationalError.

    Raises:
        FileNotFoundError: No database at path (mode=ro never creates one).
    """
    if not path.exists():
        raise FileNotFoundError(f"{path} not found")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


@dataclass(frozen=True)
class Case:
    """One scored case, one TSV row."""

    set: str
    item_key: str
    field: str            # results, title, page
    where: str            # the row position, or the page number
    score: Optional[float]
    numbers_ok: Optional[bool]
    page_length: Optional[int] = None
    page_bad_share: Optional[float] = None
    text: str = ""        # the quote or title, for the report's nearest-below lists
    location: str = ""
    owner: str = ""       # the paper whose PDF it was scored on
    title_words: Optional[int] = None     # title rows: words of the normalised title
    doi_found: Optional[bool] = None      # title rows: the item's DOI on pages 1 and 2 of that PDF
    span: str = ""                        # the aligned span on that PDF
    quote_numbers: Tuple[str, ...] = ()   # quote rows: the numbers of the normalised quote
    missing_numbers: Tuple[str, ...] = ()  # quote rows: those not in the span
    # (length, bad share) of every page the check would judge unreadable or not: the cited pages of a quote,
    # pages 1 and 2 of a title. Empty on hand-built cases, which fall back to page_length and page_bad_share.
    page_stats: Tuple[Tuple[int, float], ...] = ()
    # Quote rows: the (score, numbers ok) the quote would have without the column reading and without
    # the quote's symbol reading. None when the best score did not come from that reading, so leaving it out
    # changes nothing.
    without_columns: Optional[Tuple[Optional[float], Optional[bool]]] = None
    without_symbols: Optional[Tuple[Optional[float], Optional[bool]]] = None

    def unreadable(self, min_chars: int, max_bad_share: float) -> bool:
        """Every judged page under the cut-offs, as the checks decide."""
        stats = self.page_stats or (((self.page_length, self.page_bad_share or 0.0),)
                                    if self.page_length is not None else ())
        return bool(stats) and all(n < min_chars or share > max_bad_share for n, share in stats)

    @property
    def title_too_short(self) -> bool:
        """What the gate calls `title_too_short`: a short title and no DOI to decide it."""
        return (self.field == "title" and self.title_words is not None and self.title_words < MIN_TITLE_WORDS
                and not self.doi_found)


@dataclass
class Calibration:
    seed: int
    papers: int = 0
    cases: List[Case] = field(default_factory=list)
    titles: Dict[str, str] = field(default_factory=dict)   # item key -> Zotero title, for the report
    skipped: List[str] = field(default_factory=list)      # lines: a known-bad file gone, a PDF not readable


class PdfCache:
    """Each PDF read once per run; a failure is remembered as None and listed once."""

    def __init__(self, snapshot: Dict[str, Dict[str, Any]], skipped: List[str]):
        self.snapshot, self.skipped = snapshot, skipped
        self.cache: Dict[str, Optional[PdfText]] = {}
        # PDFs read ahead by the process pool; each is still taken (and a failure listed) at first use,
        # so the cases and the skipped lines come out in the same order as one process reading them.
        self.read: Dict[str, Tuple[str, Any]] = {}

    def get(self, key: str) -> Optional[PdfText]:
        if key not in self.cache and key in self.read:
            status, value = self.read.pop(key)
            self.cache[key] = value if status == pool.OK else None
            if status != pool.OK:
                self.skipped.append(f"{key}: {value}")
        if key not in self.cache:
            item = self.snapshot.get(key)
            try:
                self.cache[key] = item_text(item) if item is not None else None
                if item is None:
                    self.skipped.append(f"{key}: not in the Zotero snapshot")
            except PdfUnavailable as exc:
                self.cache[key] = None
                self.skipped.append(f"{key}: {exc}")
        return self.cache[key]


def alter(quote: str, rng: random.Random) -> Optional[str]:
    """The quote with one digit changed or one decimal point moved; None when it has no digit."""
    digits = [m.start() for m in re.finditer(r"\d", quote)]
    if not digits:
        return None
    decimals = list(re.finditer(r"(\d+)\.(\d+)", quote))
    if decimals and rng.random() < 0.5:
        m = rng.choice(decimals)
        whole, frac = m.group(1), m.group(2)
        if len(whole) > 1:          # one place left: 41.5 -> 4.15
            moved = f"{whole[:-1]}.{whole[-1]}{frac}"
        elif len(frac) > 1:         # one place right: 0.85 -> 08.5
            moved = f"{whole}{frac[0]}.{frac[1:]}"
        else:                       # 4.5 -> 45: the point dropped is a move to the end
            moved = f"{whole}{frac}"
        return quote[:m.start()] + moved + quote[m.end():]
    at = rng.choice(digits)
    new = rng.choice([d for d in "0123456789" if d != quote[at]])
    return quote[:at] + new + quote[at + 1:]


def _quotes(corpus: sqlite3.Connection, keys: Sequence[str]) -> List[sqlite3.Row]:
    wanted = set(keys)
    return [r for r in corpus.execute("SELECT item_key, position, evidence_location, evidence_quote FROM results "
                                      "WHERE evidence_quote IS NOT NULL AND evidence_quote != '' "
                                      "ORDER BY item_key, position") if r["item_key"] in wanted]


def _neighbours(corpus: sqlite3.Connection) -> Dict[str, str]:
    return {r["item_key"]: r["neighbour_key"] for r in corpus.execute(
        "SELECT item_key, neighbour_key FROM related WHERE rank = 1")}


def _in_zotero(state: sqlite3.Connection) -> set:
    # Columns present before and after state version 2, so either database reads.
    return {r["item_key"] for r in state.execute("SELECT item_key FROM items WHERE in_zotero = 1")}


def _score_on(set_name: str, row: sqlite3.Row, quote: str, pdf: Optional[PdfText], owner: str) -> Optional[Case]:
    if pdf is None:
        return None
    qs = score_quote(quote, row["evidence_location"], pdf)
    if qs.status != "scored":
        return None
    no_cols = score_quote(quote, row["evidence_location"], pdf, columns=False) if qs.reading == COLUMNS else None
    no_syms = score_quote(quote, row["evidence_location"], pdf, symbols=False) if qs.symbols else None
    cited = [p for n in cited_pages(row["evidence_location"]) if (p := pdf.page(n)) is not None]
    page = cited[0] if cited else None
    needed = tuple(numbers(quote))
    have = number_set(qs.span)
    # Missing in the as-written reading, unless the joined reading finds them all (match.found_in).
    missing = () if found_in(quote, have) else tuple(n for n in needed if n not in have)
    return Case(set_name, row["item_key"], "results", str(row["position"]), qs.score, qs.numbers_ok,
                page.length if page else None, page.bad_share if page else None, quote,
                f"{row['evidence_location']} (on {owner})", owner, span=qs.span, quote_numbers=needed,
                missing_numbers=missing,
                page_stats=tuple((p.length, p.bad_share) for p in cited),
                without_columns=(no_cols.score, no_cols.numbers_ok) if no_cols else None,
                without_symbols=(no_syms.score, no_syms.numbers_ok) if no_syms else None)


def _title_case(set_name: str, key: str, item: Dict[str, Any], pdf: Optional[PdfText], owner: str) -> Optional[Case]:
    title = item.get("title") or ""
    if pdf is None or not title:
        return None
    first = [p for n in (1, 2) if (p := pdf.page(n)) is not None]
    text = first_pages_text(pdf)
    m = title_score(title, text)
    return Case(set_name, key, "title", owner, m.score, None,
                sum(p.length for p in first), max((p.bad_share for p in first), default=0.0), title,
                owner=owner, title_words=title_words(title), doi_found=doi_on_pages(item.get("doi"), text),
                span=m.span, page_stats=tuple((p.length, p.bad_share) for p in first))


def read_item(item: Dict[str, Any]) -> Tuple[str, Any]:
    """One PDF's text, in a worker: (OK, PdfText) or (NOT_CHECKED, why), as PdfCache would list it."""
    try:
        return pool.OK, item_text(item)
    except PdfUnavailable as exc:
        return pool.NOT_CHECKED, str(exc)


def run_calibration(data_dir: Path, sample: Optional[int] = None, seed: int = SEED, workers: int = 1,
                    known_bad: Sequence[str] = ()) -> Calibration:
    """Score every set. `sample` limits the papers (seeded); None takes every corpus paper. `workers` > 1 reads the
    PDFs on that many processes first; the scoring and its order are the same.

    Raises:
        FileNotFoundError: corpus.sqlite or state.sqlite missing.
        RenderError: The Zotero snapshot missing or unreadable.
    """
    rng = random.Random(seed)
    out = Calibration(seed=seed)
    snapshot = load_snapshot(data_dir / "zotero" / "inventory.json")
    corpus, state = open_ro(data_dir / "corpus.sqlite"), open_ro(data_dir / "state.sqlite")
    try:
        in_zotero = _in_zotero(state)
        keys = [r["item_key"] for r in corpus.execute("SELECT item_key FROM papers ORDER BY item_key")
                if r["item_key"] in in_zotero and r["item_key"] in snapshot]
        if sample is not None and sample < len(keys):
            keys = sorted(rng.sample(keys, sample))
        out.papers = len(keys)
        neighbours = _neighbours(corpus)
        quotes = _quotes(corpus, keys)
    finally:
        corpus.close()
        state.close()
    pdfs = PdfCache(snapshot, out.skipped)
    others = {k: rng.choice([x for x in keys if x != k]) if len(keys) > 1 else None for k in keys}
    if workers > 1:
        wanted = [k for k in dict.fromkeys([*keys, *neighbours.values(), *others.values()]) if k in snapshot]
        pool.ordered([(snapshot[k],) for k in wanted], read_item, workers,
                     lambda i, r: pdfs.read.__setitem__(wanted[i], r))
    for row in quotes:
        key, quote = row["item_key"], row["evidence_quote"]
        for name, owner in (("quote_own", key), ("quote_related", neighbours.get(key)), ("quote_random", others[key])):
            if owner is not None and (case := _score_on(name, row, quote, pdfs.get(owner), owner)) is not None:
                out.cases.append(case)
    with_numbers = [r for r in quotes if numbers(r["evidence_quote"])]
    for row in rng.sample(with_numbers, min(ALTERED, len(with_numbers))):
        changed = alter(row["evidence_quote"], rng)
        if changed is not None and (case := _score_on("quote_altered", row, changed, pdfs.get(row["item_key"]),
                                                     row["item_key"])) is not None:
            out.cases.append(case)
    out.titles = {k: snapshot[k].get("title") or "" for k in keys}
    for key in keys:
        for name, owner in (("title_own", key), ("title_related", neighbours.get(key)), ("title_random", others[key])):
            if owner is not None and (case := _title_case(name, key, snapshot[key], pdfs.get(owner), owner)) is not None:
                out.cases.append(case)
    _known_bad(out, data_dir, snapshot, known_bad)
    return out


def _old_file(key: str, state: sqlite3.Connection, item: Optional[Dict[str, Any]],
              storage: Optional[Path]) -> Optional[Path]:
    """The file a known-bad key was extracted from, if Zotero storage still has it: the current PDF or a PDF in
    the attachment folder state last recorded, whose hash is the extraction's `sha256_zotero`."""
    row = state.execute("SELECT sha256_zotero FROM extractions WHERE item_key = ? AND outcome IN "
                        "('ok', 'model_mismatch') ORDER BY id DESC LIMIT 1", (key,)).fetchone()
    if row is None or not row["sha256_zotero"]:
        return None
    candidates: List[Path] = []
    current = pdf_path(item) if item is not None else None
    if current:
        candidates.append(Path(current))
    att = state.execute("SELECT attachment_key FROM items WHERE item_key = ?", (key,)).fetchone()
    if storage is not None and att is not None and att["attachment_key"]:
        candidates += sorted((storage / att["attachment_key"]).glob("*.pdf"))
    for path in candidates:
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256_zotero"]:
                return path
        except OSError:
            continue
    return None


def _known_bad(out: Calibration, data_dir: Path, snapshot: Dict[str, Dict[str, Any]],
               known_bad: Sequence[str]) -> None:
    """Each known-bad key's title on the file it was extracted from; skipped with a line when that file is gone."""
    storage = _storage(data_dir)
    state = open_ro(data_dir / "state.sqlite")
    try:
        found = {key: _old_file(key, state, snapshot.get(key), storage) for key in known_bad}
    finally:
        state.close()
    for key, path in found.items():
        item = snapshot.get(key) or {}
        try:
            pdf = read_text(pdf_bytes(str(path))) if path is not None else None
        except PdfUnavailable as exc:
            out.skipped.append(f"known-bad {key}: {exc}; skipped")
            continue
        if pdf is None:
            out.skipped.append(f"known-bad {key}: the file it was extracted from is gone from storage; skipped")
            continue
        case = _title_case("title_known_bad", key, item, pdf, path.parent.name if path else key)
        if case is not None:
            out.cases.append(case)


def _storage(data_dir: Path) -> Optional[Path]:
    """Zotero storage, from the snapshot's own record of the data folder."""
    try:
        raw = json.loads((data_dir / "zotero" / "inventory.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    folder = raw.get("zotero_data_dir") if isinstance(raw, dict) else None
    return Path(folder) / "storage" if isinstance(folder, str) else None


def page_cases(cal: Calibration) -> List[Case]:
    """Own-page quote cases carry their page's stats: the unreadable rule's evidence."""
    return [c for c in cal.cases if c.set == "quote_own"]


__all__ = ["ALTERED", "Calibration", "Case", "QUOTE_SETS", "SEED", "TITLE_SETS",
           "WRONG_QUOTES", "WRONG_TITLES", "alter", "open_ro", "page_cases", "run_calibration"]
