"""Speed changes that must not change a result (audit S-3, RD-5, H11): each compares the faster path with
the plain one it replaced."""

import random

import numpy as np

from zotwise.related.select import Thresholds, select_all, select_for, similarity_table
from zotwise.render.concepts import ConceptEntry, normalize
from zotwise.render import merges as merges_mod
from zotwise.render.merges import apply_absorbs


def test_coupling_through_the_reference_index_selects_the_same_neighbours():
    rng = random.Random(3)
    refs_pool = [f"W{n}" for n in range(300)]
    library = [f"K{n:03d}" for n in range(120)]
    refs = {k: frozenset(rng.sample(refs_pool, rng.randint(0, 25))) for k in library}
    extracted = library[:40]
    vectors = {k: np.array([rng.random() for _ in range(8)]) for k in extracted}
    concepts = {k: frozenset(rng.sample(["a", "b", "c", "d"], 2)) for k in extracted}
    cited = {frozenset((extracted[0], extracted[1]))}
    for th in (Thresholds(0.5, 2, 0.05), Thresholds(0.9, 1, 0.0), Thresholds(0.5, 0, 0.0)):
        fast = select_all(extracted, vectors, refs, cited, concepts, th)
        sims = similarity_table(vectors)
        plain = {p: select_for(p, sims, refs, cited, concepts, th) for p in sorted(extracted)}
        assert fast == plain


def test_absorbs_normalize_each_spelling_once_with_the_same_result(monkeypatch):
    def entries():
        out = {}
        for n in range(200):
            key = f"concept {n}"
            out[key] = ConceptEntry(key, key, [key, f"Concept-{n}", f"concept {n}s"], ["topics"], [f"K{n}"])
        return out

    merges = [{"absorb_into": f"concept {n}", "absorb": [f"Concept-{n + 100}", f"missing {n}"]} for n in range(50)]
    calls = []
    real = merges_mod.normalize
    monkeypatch.setattr(merges_mod, "normalize", lambda s: (calls.append(s), real(s))[1])
    got = entries()
    extra = apply_absorbs(got, merges)
    assert len(calls) < 2000                                  # was about 600 per absorbed name
    monkeypatch.setattr(merges_mod, "normalize", real)
    want = entries()
    assert apply_absorbs(want, merges) == extra and got == want and normalize("X") == "x"


# S-3: a steady-state render parses each index file and each note's frontmatter once, and reads each hub once.

def _library(tmp_path):
    import json as _json
    from zotwise.render.passes import pass_a
    corpus, index, vault = tmp_path / "corpus", tmp_path / "index", tmp_path / "vault"
    corpus.mkdir()
    for n in range(6):
        record = {"source": {"path": "x.pdf", "skill_version": "0.5.2", "pages": 3},
                  "bib": {"title": f"Title {n}", "authors": [f"Ann Author{n}"], "year": 2000 + n, "venue": "V",
                          "doi": None},
                  "study_type": "experimental", "core_finding": "Found.", "concepts": {"topics": ["water", f"t{n}"]}}
        (corpus / f"K{n:07d}.json").write_text(_json.dumps(record))
    pass_a(corpus, index, None, {})
    return corpus, index, vault


def test_steady_state_pass_b_parses_each_frontmatter_once(tmp_path, monkeypatch):
    from ruamel.yaml import YAML
    from zotwise.render.passes import render_notes
    corpus, index, vault = _library(tmp_path)
    render_notes(corpus, vault, index, {})
    loads = []
    real = YAML.load
    monkeypatch.setattr(YAML, "load", lambda self, stream: (loads.append(1), real(self, stream))[1])
    report = render_notes(corpus, vault, index, {})
    assert report.changed == [] and len(loads) == 6          # the six notes; index files parsed already


def test_steady_state_pass_c_reads_each_hub_once(tmp_path, monkeypatch):
    from zotwise.render import hub_orphans, note_io
    from zotwise.render.hubs import pass_c
    from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames
    corpus, index, vault = _library(tmp_path)
    entries, names = _load_yaml(index / INDEX_NAME), load_notenames(index)
    pass_c(corpus, vault, entries, names)
    reads = []
    real = note_io.read_note
    monkeypatch.setattr(hub_orphans, "read_note", lambda p: (reads.append(p.name), real(p))[1])
    monkeypatch.setattr(note_io, "read_note", lambda p: (reads.append(p.name), real(p))[1])
    report = pass_c(corpus, vault, entries, names)
    assert report.written == [] and sorted(reads) == sorted(f"{e['canonical']}.md" for e in entries)
