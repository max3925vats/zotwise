"""Concept index: normalization, pass A build, pass B lookup."""

import logging
import re
import unicodedata
from pathlib import PurePosixPath
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .errors import RenderError
from .md import esc
from .paths import DEFAULT_LAYOUT, VaultLayout

logger = logging.getLogger(__name__)

BUCKETS: Tuple[str, ...] = ("methods", "materials", "targets", "topics")
# Hyphen, non-breaking hyphen, figure dash, en dash, minus sign. Em dash excluded:
# it separates clauses rather than joining compound words.
_HYPHENS = re.compile("[-‐‑‒–−]")
_POSSESSIVE = re.compile(r"['’]s\b")


def normalize(raw: str) -> str:
    """Concept name normalization: NFKC, casefold, hyphen to space, strip possessives and edge punctuation."""
    text = unicodedata.normalize("NFKC", raw).casefold()
    text = _POSSESSIVE.sub("", text)
    text = _HYPHENS.sub(" ", text)
    text = " ".join(text.split())
    return text.strip(" .,;:!?\"'()[]{}‘’“”")


def slugify(canonical: str) -> str:
    """Casefold, non-alphanumerics to single hyphens, trim."""
    chars = [c if c.isalnum() else "-" for c in canonical.casefold()]
    return re.sub("-+", "-", "".join(chars)).strip("-")


# Characters Obsidian or the filesystem refuse in a filename.
UNSAFE_CHARS = set('\\/:*?"<>|#^[]')


def hub_stem(canonical: str, slug: Optional[str] = None) -> str:
    """Hub file stem: the canonical name, or the slug when the name is not filename-safe.

    Pass B (link target) and pass C (file name) both call this, so they agree from
    concepts.yaml alone without reading each other's output.
    """
    if canonical.startswith(".") or any(c in UNSAFE_CHARS for c in canonical):
        return slug or slugify(canonical)
    return canonical


def singular_key(norm: str, known: "set[str]") -> str:
    """Strip a trailing s only when the singular already exists (never blind)."""
    if norm.endswith("s") and norm[:-1] in known:
        return norm[:-1]
    return norm


def concept_name(item: Any) -> str:
    """The string pass A canonicalizes: a pre-0.6.0 item itself, a 0.6.0 item's `name`."""
    if isinstance(item, dict):
        return str(item.get("name") or "")
    return item if isinstance(item, str) else str(item)


def concept_used_as(item: Any) -> Optional[str]:
    """A 0.6.0 item's `used_as`; None for a pre-0.6.0 string item."""
    if isinstance(item, dict):
        value = item.get("used_as")
        return value if isinstance(value, str) and value.strip() else None
    return None


@dataclass
class ConceptEntry:
    """One concepts.yaml row, accumulated during pass A."""

    key: str
    canonical: str
    raws: List[str] = field(default_factory=list)
    kinds: List[str] = field(default_factory=list)
    stems: List[str] = field(default_factory=list)


def _occurrences(records: List[Tuple[str, dict]]) -> List[Tuple[str, str, str, str]]:
    out: List[Tuple[str, str, str, str]] = []  # (stem, bucket, raw, norm)
    for stem, record in records:
        concepts = record.get("concepts") or {}
        for bucket in BUCKETS:
            for item in concepts.get(bucket) or []:
                raw = concept_name(item)
                norm = normalize(raw)
                if norm:
                    out.append((stem, bucket, raw, norm))
    return out


def record_occurrences(key: str, record: dict) -> List[Tuple[str, str, str, str]]:
    """One record's concept occurrences, read exactly as pass A reads them; raises on a wrong-shaped field."""
    return _occurrences([(key, record)])


def build_entries(records: List[Tuple[str, dict]]) -> Dict[str, ConceptEntry]:
    """Pass A grouping. `records` must already be in paper order: Zotero date_added, then item key.

    The canonical is the raw spelling used by the most papers; a tie goes first to a
    singular spelling, then to the spelling first used in paper order (earliest-added paper).
    """
    occurrences = _occurrences(records)
    # Singular check runs against the full set so the result is order-independent.
    known = {occ[3] for occ in occurrences}
    entries: Dict[str, ConceptEntry] = {}
    raw_papers: Dict[str, Dict[str, List[str]]] = {}   # entry key -> raw -> papers, first use first
    for stem, bucket, raw, norm in occurrences:
        key = singular_key(norm, known)
        entry = entries.get(key)
        if entry is None:
            entry = entries[key] = ConceptEntry(key=key, canonical=raw)
            raw_papers[key] = {}
        papers = raw_papers[key].setdefault(raw, [])
        if stem not in papers:
            papers.append(stem)
        if raw not in entry.raws:
            entry.raws.append(raw)
        if bucket not in entry.kinds:
            entry.kinds.append(bucket)
        if stem not in entry.stems:
            entry.stems.append(stem)
    for key, entry in entries.items():
        entry.kinds.sort(key=BUCKETS.index)
        # A raw is singular when it normalizes to the entry key itself, i.e. the trailing-s
        # rule did not map it there. raws is in first-use order, so index() breaks a
        # remaining tie by earliest paper.
        counts = raw_papers[key]
        entry.canonical = min(entry.raws, key=lambda r: (
            -len(counts[r]), normalize(r) != key, entry.raws.index(r)))
    return entries


class ConceptIndex:
    """Read-only lookup built from concepts.yaml (pass B)."""

    def __init__(self, rows: List[dict], layout: VaultLayout = DEFAULT_LAYOUT) -> None:
        # The configured hub folders every concept link points into.
        self.layout = layout
        self._papers: Dict[str, Any] = {}
        self._lookup: Dict[str, str] = {}
        self._slugs: Dict[str, str] = {}
        self._keys: Dict[str, str] = {}
        for row in rows:
            self._slugs[row["canonical"]] = row.get("slug") or slugify(row["canonical"])
            self._papers[row["canonical"]] = row.get("papers")
            names = [row["canonical"], *(row.get("aliases") or [])]
            # Pass A's entry key: the trailing-s rule only maps onto a singular this entry itself
            # carries, so the row's own spellings are enough to recompute it.
            self._keys[row["canonical"]] = singular_key(normalize(row["canonical"]),
                                                        {normalize(n) for n in names})
            for name in names:
                norm = normalize(name)
                existing = self._lookup.get(norm)
                if existing is not None and existing != row["canonical"]:
                    raise RenderError(
                        f"concepts.yaml: {name!r} maps to both {existing!r} and {row['canonical']!r}"
                    )
                self._lookup[norm] = row["canonical"]

    def resolve(self, raw: str) -> Optional[str]:
        """Return the canonical name, or None on an index miss."""
        norm = normalize(raw)
        if norm in self._lookup:
            return self._lookup[norm]
        if norm.endswith("s") and norm[:-1] in self._lookup:
            return self._lookup[norm[:-1]]
        return None

    def concept_key(self, canonical: str) -> str:
        """Hub identity: the entry's normalized form, stable across canonical spelling changes."""
        return self._keys.get(canonical) or normalize(canonical)

    def hub_stem(self, canonical: str) -> str:
        """File stem of the hub for a canonical name; an index miss uses its own slug."""
        return hub_stem(canonical, self._slugs.get(canonical))

    def hub_folder(self, canonical: str) -> PurePosixPath:
        """The sparse folder below the threshold, else the hub folder. An index miss has no
        paper count and stays in the hub folder."""
        papers = self._papers.get(canonical)
        if isinstance(papers, int) and not isinstance(papers, bool) and papers < self.layout.sparse_below:
            return self.layout.sparse_dir
        return self.layout.hub_dir

    def hub_path(self, canonical: str) -> PurePosixPath:
        """The one path function: the hub's vault-relative path, used by pass B links (through
        `hub_folder`, which it is built on), pass C and the corpus database's hub_path."""
        return self.hub_folder(canonical) / f"{self.hub_stem(canonical)}.md"


def concept_link(index: ConceptIndex, canonical: str, raw: str) -> str:
    """Path link to the hub, alias always present so the path never displays.

    Built unescaped: wikilink construction is exempt from escaping.
    """
    return f"[[{index.hub_folder(canonical)}/{index.hub_stem(canonical)}|{raw}]]"


def _resolved(index: ConceptIndex, raw: str, citekey: str) -> str:
    canonical = index.resolve(raw)
    if canonical is None:
        canonical = normalize(raw)
        logger.warning("index-miss %s: %r rendered against %r", citekey, raw, canonical)
    return canonical


def render_concepts(record: dict, index: ConceptIndex, citekey: str, used_as: bool = False) -> List[str]:
    """The Concepts lines, deduped after canonicalization, first bucket wins.

    Pre-0.6.0: one `**Bucket:** a, b` line per bucket. With `used_as` (skill 0.6.0):
    the bucket label alone, then one `- link: used_as` line per concept. Each 0.6.0 bucket
    is its own paragraph, since a label line right after a list item would continue that item.
    """
    concepts = record.get("concepts") or {}
    seen: set = set()
    lines: List[str] = []
    for bucket in BUCKETS:
        items: List[str] = []
        for item in concepts.get(bucket) or []:
            raw = concept_name(item)
            canonical = _resolved(index, raw, citekey)
            if not canonical or canonical in seen:
                continue
            seen.add(canonical)
            link = concept_link(index, canonical, raw)
            phrase = concept_used_as(item)
            items.append(f"- {link}: {esc(phrase)}" if used_as and phrase else (f"- {link}" if used_as else link))
        if not items:
            continue
        if used_as:
            lines.append(f"**{bucket.capitalize()}**\n" + "\n".join(items))
        else:
            lines.append(f"**{bucket.capitalize()}:** {', '.join(items)}")
    return lines
