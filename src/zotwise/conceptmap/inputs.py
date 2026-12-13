"""What the map reads from the corpus database: hubs, shared papers between hubs, broader links, and the first
sentence of each hub's library summary. Read-only; the caller holds the library lock or reads a copy."""

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

from .model import MapError

Pair = Tuple[str, str]


@dataclass(frozen=True)
class Hub:
    key: str
    canonical: str
    papers: int
    hub_path: str           # vault-relative, with .md


@dataclass(frozen=True)
class MapInputs:
    hubs: Dict[str, Hub]                 # every concept, main and sparse
    shared: Dict[Pair, int]              # (a, b) with a < b -> papers carrying both
    broader: List[Pair]                  # (narrower, broader), both concept keys
    first_sentence: Dict[str, str]       # concept key -> the summary's first sentence, citations taken out
    min_papers: int                      # a hub with at least this many papers is a main hub
    papers_of: Dict[str, frozenset] = field(default_factory=dict)   # concept key -> item keys carrying it

    def main_keys(self) -> List[str]:
        return sorted(k for k, h in self.hubs.items() if h.papers >= self.min_papers)

    def weight(self, a: str, b: str) -> float:
        """Shared papers over the smaller hub's paper count: 1.0 when one hub's papers all carry the other."""
        pair = (a, b) if a < b else (b, a)
        n = self.shared.get(pair, 0)
        if not n:
            return 0.0
        return n / max(1, min(self.hubs[a].papers, self.hubs[b].papers))

    def neighbours(self) -> Dict[str, Dict[str, float]]:
        """Concept key -> {other key: weight} over every pair that shares a paper."""
        out: Dict[str, Dict[str, float]] = {}
        for (a, b) in self.shared:
            if a in self.hubs and b in self.hubs:
                w = self.weight(a, b)
                out.setdefault(a, {})[b] = w
                out.setdefault(b, {})[a] = w
        return out


_CITE = re.compile(r"\s*\[@[^\]]*\]")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'])")


def first_sentence(text: str, limit: int = 300) -> str:
    """The first sentence of a summary, citation markers removed, cut at `limit` characters on a word."""
    plain = " ".join(_CITE.sub("", text or "").split())
    if not plain:
        return ""
    head = _SENTENCE_END.split(plain, maxsplit=1)[0]
    if len(head) <= limit:
        return head
    cut = head.rfind(" ", 0, limit)
    return head[:cut if cut > 0 else limit].rstrip(",;: ") + "…"


def read_inputs(db_path: Path, min_papers: int) -> MapInputs:
    """The map's inputs from the corpus database at `db_path`.

    Raises:
        MapError: When the database is missing or lacks a table the map reads.
    """
    if not db_path.exists():
        raise MapError(f"{db_path} does not exist: run `zotwise db build` (or any render) first")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        hubs = {k: Hub(k, c or k, int(p or 0), h or "")
                for k, c, p, h in conn.execute("SELECT concept_key, canonical, papers, hub_path FROM concepts")}
        shared: Dict[Pair, int] = {}
        for a, b, n in conn.execute("SELECT key_a, key_b, shared FROM concept_cooccurrence"):
            if a in hubs and b in hubs and a != b and n:
                shared[(a, b) if a < b else (b, a)] = int(n)
        broader = sorted({(f, t) for f, t in conn.execute(
            "SELECT from_key, to_key FROM concept_links WHERE type = 'broader'") if f in hubs and t in hubs})
        carried: Dict[str, set] = {}
        for item, k in conn.execute("SELECT DISTINCT item_key, concept_key FROM paper_concepts"):
            if k in hubs:
                carried.setdefault(k, set()).add(item)
        sentences: Dict[str, str] = {}
        try:
            for k, text in conn.execute("SELECT concept_key, in_library FROM concept_summaries"):
                if k in hubs and text:
                    sentences[k] = first_sentence(text)
        except sqlite3.OperationalError:
            pass    # a database built before summaries existed has no table: no sentences
    except sqlite3.OperationalError as exc:
        raise MapError(f"{db_path.name}: {exc}; rebuild it with `zotwise db build`") from None
    finally:
        conn.close()
    return MapInputs(hubs, shared, broader, sentences, min_papers, {k: frozenset(v) for k, v in carried.items()})
