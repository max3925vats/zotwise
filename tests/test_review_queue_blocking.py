"""The review queue's candidate blocking (audit S-1): the same rows as comparing every pair, from far
fewer comparisons. The reference below is the all-pairs loop as it stood before the change."""

import json
import random
from pathlib import Path
from typing import Dict, List

from zotwise.render.concepts import ConceptEntry, normalize
from zotwise.render.merges import is_suppressed
from zotwise.render.review_queue import build_review_rows, candidate_pairs, near_miss_reason

VOCAB = Path(__file__).parent / "fixtures" / "concept_vocabulary.json"


def _reference(entries: Dict[str, ConceptEntry], related=None) -> List[List[str]]:
    """build_review_rows before blocking: every pair of entries (kept here as the oracle)."""
    ordered = sorted((e for e in entries.values() if e.stems), key=lambda e: e.key)
    rows = []
    for i, left in enumerate(ordered):
        for right in ordered[i + 1:]:
            hit = near_miss_reason(left.key, right.key)
            if hit is None or (related and is_suppressed(left, right, related)):
                continue
            a, b = sorted((left, right), key=lambda e: e.canonical.casefold())
            rows.append([a.canonical, b.canonical, hit[0], f"{hit[1]:.3f}", str(len(a.stems)), str(len(b.stems)),
                         ",".join(a.kinds), ",".join(b.kinds), a.stems[0], b.stems[0]])
    rows.sort(key=lambda row: (row[0].casefold(), row[1].casefold()))
    return rows


def _real() -> Dict[str, ConceptEntry]:
    return {e["key"]: ConceptEntry(e["key"], e["canonical"], e["raws"], e["kinds"], e["stems"])
            for e in json.loads(VOCAB.read_text())}


def _synthetic(n: int, seed: int = 7) -> Dict[str, ConceptEntry]:
    """n entries built from the real concept words, with plurals, acronyms and one- and two-letter
    edits mixed in so every reason fires."""
    rng = random.Random(seed)
    words = sorted({w for e in _real().values() for w in e.key.split() if w.isalpha()})
    entries: Dict[str, ConceptEntry] = {}
    while len(entries) < n:
        name = " ".join(rng.sample(words, rng.randint(1, 4)))
        roll = rng.random()
        if roll < 0.1 and len(name) > 3:
            pos = rng.randrange(len(name))
            name = name[:pos] + rng.choice("aeiou") + name[pos + 1:]
        elif roll < 0.15:
            name = name + "es"
        elif roll < 0.2 and " " in name:
            parts = name.split()
            name = "".join(p[0] for p in parts) + " " + parts[-1]
        key = normalize(name)
        if key and key not in entries:
            entries[key] = ConceptEntry(key, name, [name], ["topics"], [f"K{len(entries):07d}"])
    return entries


def test_same_rows_as_all_pairs_on_the_real_vocabulary():
    entries = _real()
    assert build_review_rows(entries) == _reference(entries)


def test_same_rows_as_all_pairs_on_a_synthetic_vocabulary_with_every_reason():
    entries = _synthetic(1500)
    rows = build_review_rows(entries)
    assert rows == _reference(entries)
    assert {r[2] for r in rows} == {"plural", "acronym_expansion", "edit_distance"}


def test_relate_suppression_is_unchanged():
    entries = _real()
    rows = _reference(entries)
    related = {frozenset({normalize(rows[0][0]), normalize(rows[0][1])})} if rows else set()
    assert build_review_rows(entries, related) == _reference(entries, related)


def test_far_fewer_comparisons_than_every_pair():
    entries = _synthetic(3000)
    ordered = sorted(entries.values(), key=lambda e: e.key)
    assert len(candidate_pairs(ordered)) < len(ordered) ** 2 / 2 / 50
