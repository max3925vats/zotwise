"""The consolidate session's inputs, built by code into the run's folder.

vocabulary.tsv, dossier.md, decisions.yaml, rejected.yaml, review.tsv and parts.tsv (the parts the session
writes its proposals in, skill 0.2.0), from concepts.yaml and
concepts_review.tsv as the last render left them, the corpus JSONs, the Zotero snapshot and the merges
files. Reads only; writes only into the folder it is given.
"""

import json
import logging
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..config import Config
from ..render.concepts import ConceptIndex, normalize
from ..eligibility import corpus_paths
from ..ingest import state as st
from ..render.errors import RenderError
from ..render.hubs import collect_rows
from ..render.passes import INDEX_NAME, REVIEW_NAME, _load_yaml, load_notenames
from ..render.zotero_meta import load_snapshot, paper_view
from .store import names_in, read_entries, rejected_path

logger = logging.getLogger(__name__)

VOCABULARY, DOSSIER, DECISIONS, REJECTED, REVIEW, PARTS = (
    "vocabulary.tsv", "dossier.md", "decisions.yaml", "rejected.yaml", "review.tsv", "parts.tsv")
INPUT_FILES = (VOCABULARY, DOSSIER, DECISIONS, REJECTED, REVIEW, PARTS)
VOCABULARY_HEADER = "canonical\taliases\tkinds\tpapers\tnew"
PARTS_HEADER = "part\tfile\tsource\tfirst_line\tlast_line"
# Part sizes: at most 100 review pairs or 1,000 vocabulary lines per part (about 10 parts at 8,211 entries).
REVIEW_PER_PART = 100
VOCABULARY_PER_PART = 1000


class InputError(Exception):
    """The inputs cannot be built: no render yet, or an index older than the JSONs."""


@dataclass(frozen=True)
class InputSize:
    name: str
    lines: int
    chars: int

    @property
    def tokens(self) -> int:
        """Approximate: about four characters per token for English text and names."""
        return round(self.chars / 4)


def _cell(text: Any) -> str:
    """One TSV cell: tabs and line breaks would break the row."""
    return " ".join(str(text).split())


def label(surnames: Sequence[str], year: Any) -> str:
    """`Surname et al. Year`; one author is `Surname Year`, two are `A and B Year`."""
    when = year if year is not None else "n.d."
    if not surnames:
        return f"Anonymous {when}"
    if len(surnames) == 1:
        return f"{surnames[0]} {when}"
    if len(surnames) == 2:
        return f"{surnames[0]} and {surnames[1]} {when}"
    return f"{surnames[0]} et al. {when}"


def _records(paths: Sequence[Path]) -> Dict[Path, Dict[str, Any]]:
    """Each corpus JSON, read once.

    Raises:
        InputError: A JSON moved away or no longer parsing since the corpus was listed (a run in another window,
            a hand edit): the inputs would leave its paper out without saying so.
    """
    out: Dict[Path, Dict[str, Any]] = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
        except FileNotFoundError:
            raise InputError(f"{path.name} is gone since the corpus was read: run again") from None
        except ValueError as exc:
            raise InputError(f"{path.name} does not parse ({exc}): run `zotwise all`, which names it") from None
        out[path] = record if isinstance(record, dict) else {}
    return out


def _labels(records: Dict[Path, Dict[str, Any]], snapshot: Dict[str, Any]) -> Dict[str, tuple]:
    """Item key -> (label, title). Two papers with one label get their item key added, so evidence
    labels stay unambiguous."""
    found: Dict[str, tuple] = {}
    for path, record in records.items():
        view = paper_view(path.stem, record, snapshot)
        found[path.stem] = (label(view.surnames, view.bib.get("year")), view.bib.get("title") or "")
    counts: Dict[str, int] = {}
    for name, _ in found.values():
        counts[name] = counts.get(name, 0) + 1
    return {k: ((f"{n} [{k}]" if counts[n] > 1 else n), t) for k, (n, t) in found.items()}


def collected_at(state_path: Path) -> Dict[str, Tuple[str, datetime]]:
    """Item key -> (the record stamp, the start of the run that wrote it) for each paper's newest kept JSON, from
    the state database; empty when there is none. A Batch API reply is stamped when its request was built and
    written by a later run, possibly after a consolidate run in between."""
    conn = st.open_readonly(state_path)
    if conn is None:
        return {}
    try:
        rows = st.latest_extractions(conn)
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    out: Dict[str, Tuple[str, datetime]] = {}
    for key, row in rows.items():
        try:
            ran = datetime.strptime(str(row["run_id"] or "")[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if row["extracted_at"]:
            out[key] = (str(row["extracted_at"]), ran)
    return out


def _appeared(path: Path, record: Dict[str, Any], collected: Optional[Tuple[str, datetime]] = None) -> datetime:
    """When the paper's newest JSON entered the vocabulary: the record's own extraction stamp, so a JSON copied back
    from a backup keeps its old time and does not open the weekly consolidate gate; the file time only for a record
    without one. The one exception is a Batch API reply collected by a later run: the state database recorded this
    same stamp under a run that started after it, because the request was built (and stamped) by an earlier run.
    Its concepts arrived when that later run wrote the file, which may be after a consolidate run that started in
    between, so the later of the collecting run's start and the file's write time counts. A JSON written by the run
    that stamped it (every session, and a reply its own run collected) keeps its stamp, whatever its file time."""
    source = record.get("source")
    stamp = source.get("extracted_at") if isinstance(source, dict) else None
    if isinstance(stamp, str):
        try:
            at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
            if collected is not None and collected[0] == stamp and collected[1] > at:
                try:
                    written = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                except OSError:
                    written = collected[1]
                return max(at, collected[1], written)
            return at
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


def new_entries(entries: Sequence[Dict[str, Any]], rows: Dict[str, List[Any]], written: Dict[str, datetime],
                decided: Set[str], since: Optional[datetime]) -> Set[str]:
    """Canonical names flagged `new`: no decision mentions any of the entry's names, and its first paper
    arrived after the last consolidate run (every undecided entry before the first run)."""
    flagged = set()
    for e in entries:
        names = {normalize(n) for n in [e["canonical"], *(e.get("aliases") or [])]}
        if names & decided:
            continue
        papers = [r.stem for r in rows.get(e["canonical"], [])]
        first = min((written[p] for p in papers if p in written), default=None)
        if since is None or (first is not None and first > since):
            flagged.add(e["canonical"])
    return flagged


def _vocabulary(entries: Sequence[Dict[str, Any]], new: Set[str]) -> str:
    lines = [VOCABULARY_HEADER]
    for e in entries:
        lines.append("\t".join([_cell(e["canonical"]), _cell("; ".join(e.get("aliases") or [])),
                                _cell(", ".join(e.get("kinds") or [])), str(e.get("papers") or 0),
                                "new" if e["canonical"] in new else ""]))
    return "\n".join(lines) + "\n"


def _dossier(entries: Sequence[Dict[str, Any]], rows: Dict[str, List[Any]], labels: Dict[str, tuple]) -> str:
    out = ["# Dossier", "", "One section per concept: its names, then each paper carrying it as "
           "label | title | tagged as | used as.", ""]
    for e in entries:
        out.append(f"## {e['canonical']}")
        out.append("Names: " + "; ".join([e["canonical"], *(e.get("aliases") or [])]))
        for r in sorted(rows.get(e["canonical"], []), key=lambda r: labels[r.stem][0]):
            name, title = labels[r.stem]
            out.append(f"- {name} | {_cell(title)} | {', '.join(r.buckets)} | {_cell('; '.join(r.used_as))}")
        out.append("")
    return "\n".join(out)


def part_file(number: int) -> str:
    return f"part-{number:02d}.yaml"


def _spans(first: int, last: int, size: int) -> List[Tuple[int, int]]:
    """(first, last) line numbers, inclusive, covering first..last in runs of at most `size`."""
    return [(a, min(a + size - 1, last)) for a in range(first, last + 1, size)]


def parts_table(review_lines: int, vocabulary_lines: int) -> str:
    """parts.tsv: review pairs first, then the vocabulary. Line numbers are the source file's own, 1-based,
    so the header line (line 1 of both files) is never in a part. Line counts include that header."""
    spans = [("review", a, b) for a, b in _spans(2, review_lines, REVIEW_PER_PART)]
    spans += [("vocabulary", a, b) for a, b in _spans(2, vocabulary_lines, VOCABULARY_PER_PART)]
    rows = [PARTS_HEADER] + [f"{n}\t{part_file(n)}\t{src}\t{a}\t{b}" for n, (src, a, b) in enumerate(spans, 1)]
    return "\n".join(rows) + "\n"


def read_parts_table(path: Path) -> List[str]:
    """The part file names parts.tsv lists, in order; empty when the file is missing or holds no parts."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [line.split("\t")[1] for line in lines[1:] if line.count("\t") >= 1]


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def build_inputs(cfg: Config, folder: Path, since: Optional[datetime]) -> List[InputSize]:
    """Write the six inputs into `folder`; returns their sizes, in INPUT_FILES order.

    Raises:
        InputError: No concepts.yaml yet, or JSONs the index does not cover (run `zotwise all` first).
    """
    index_path = cfg.index_dir / INDEX_NAME
    if not index_path.exists():
        raise InputError(f"{index_path} missing: run `zotwise all` first")
    entries = _load_yaml(index_path) or []
    try:
        snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
        # The papers in the corpus only: pass A gives held-out papers no index entries.
        paths = corpus_paths(cfg, snapshot)
        index = ConceptIndex(entries, cfg.layout)
        rows = collect_rows(paths, index, load_notenames(cfg.index_dir), snapshot)
    except RenderError as exc:
        raise InputError(f"{exc}; run `zotwise all` first") from None
    decided = {normalize(n) for e in read_entries(cfg.merges_path) for n in names_in(e)}
    records = _records(paths)
    collected = collected_at(cfg.state_path)
    written = {p.stem: _appeared(p, r, collected.get(p.stem)) for p, r in records.items()}
    folder.mkdir(parents=True, exist_ok=True)
    (folder / VOCABULARY).write_text(_vocabulary(entries, new_entries(entries, rows, written, decided, since)),
                                     encoding="utf-8")
    (folder / DOSSIER).write_text(_dossier(entries, rows, _labels(records, snapshot)), encoding="utf-8")
    for source, name in ((cfg.merges_path, DECISIONS), (rejected_path(cfg), REJECTED)):
        if source.exists():
            shutil.copyfile(source, folder / name)
        else:
            (folder / name).write_text("[]\n", encoding="utf-8")
    review = cfg.index_dir / REVIEW_NAME
    if review.exists():
        shutil.copyfile(review, folder / REVIEW)
    else:
        (folder / REVIEW).write_text("", encoding="utf-8")
    (folder / PARTS).write_text(parts_table(_line_count(folder / REVIEW), _line_count(folder / VOCABULARY)),
                                encoding="utf-8")
    return sizes(folder)


def sizes(folder: Path) -> List[InputSize]:
    out = []
    for name in INPUT_FILES:
        text = (folder / name).read_text(encoding="utf-8")
        out.append(InputSize(name, len(text.splitlines()), len(text)))
    return out
