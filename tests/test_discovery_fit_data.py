"""The learned fit's training set: no feature sees its own label."""

import urllib.request

import numpy as np

from zotwise.discovery.bars import ensure_bar
from zotwise.discovery.features import _p_excluding
from zotwise.discovery.fit.data import (FEATURES, build_training, fold_pool, full_pool, label_columns, matrix)
from zotwise.discovery.score import TOP_A, top_k_to
from zotwise.discovery.store import Candidate, mark_in_library, upsert
from zotwise.discovery.vectors import embed_library, library_matrices
from zotwise.net.services import openalex_client

from discovery_fakes import KEY, FakeWeb, openalex_page, openalex_work
from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, TEXTS, _cfg, _store

# A seventh library item, a near twin of the first (cosine about 0.999 under the fake embedder).
TWIN = {"item_key": "LIB00009", "title": TEXTS[0][0] + "s", "abstract": TEXTS[0][1], "doi": "10.5/twin",
        "first_author": {"last": "Roe"}}
ITEMS = LIBRARY + [TWIN]


def _setup(tmp_path, items=ITEMS):
    cfg = _cfg(tmp_path, items)
    conn = _store(cfg)
    factory = FakeFactory()
    embed_library(cfg, items, factory)
    bar, _ = ensure_bar(conn, library_matrices(cfg, items), NOW)
    return cfg, conn, factory, bar


def _label(conn, cid, label="pos", weight=1.0, source="zotero_save"):
    conn.execute("INSERT OR REPLACE INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,?)",
                 (cid, label, weight, source, "t"))
    conn.commit()


def _cand(conn, title, abstract, doi, feed="journal"):
    return upsert(conn, Candidate(title, doi=doi, abstract=abstract, abstract_source="crossref" if abstract else None,
                                  authors=({"family": "Doe"},)), feed, "d", "r", NOW)


def test_a_library_positive_does_not_see_its_own_vector_or_its_twin(tmp_path):
    cfg, conn, factory, bar = _setup(tmp_path)
    own = _cand(conn, TEXTS[0][0], TEXTS[0][1], "10.5/lib0")
    mark_in_library(conn, ITEMS)
    _label(conn, own)
    ts = build_training(cfg, conn, ITEMS, None, NOW, factory, bar)
    lib = library_matrices(cfg, ITEMS)
    keep = [i for i, k in enumerate(lib.title_abstract_keys) if k not in ("LIB00000", "LIB00009")]
    want = top_k_to(ts.vecs, lib.title_abstract[keep], TOP_A)[0]
    assert ts.base[0]["a"] == round(float(want), 6)
    assert ts.base[0]["a"] < 0.99            # not its own vector (which would be 1)


def test_p_skips_its_own_profile_and_duplicates():
    rng = np.random.default_rng(0)
    profiles = rng.normal(size=(8, 6))
    keys = [f"K{i}" for i in range(8)]
    vec = profiles[[2]] + 1e-6
    got = _p_excluding(vec, profiles, keys, None, [frozenset({"K2"})])
    want = top_k_to(vec, np.delete(profiles, 2, axis=0), TOP_A)
    assert np.allclose(got, want)
    # The twin rule alone, with no key: the same vector at cosine 1 is left out too.
    assert np.allclose(_p_excluding(vec, profiles, keys, None, [frozenset()]), want)


def _labelled_set(tmp_path, n_pos=5, n_neg=5):
    cfg, conn, factory, bar = _setup(tmp_path)
    words = ["capture", "filtration", "polishing", "virus", "adsorption", "resin", "plasmid", "membrane", "ligand",
             "buffer", "column", "elution"]
    ids = []
    for i in range(n_pos + n_neg):
        cid = _cand(conn, f"Study of {words[i]} number {'x' * i}", f"On {words[i]} {words[-1 - i]}.", f"10.7/{i}")
        _label(conn, cid, "pos" if i < n_pos else "neg", 1.0 if i < n_pos else 0.5,
               "zotero_save" if i < n_pos else "unsaved")
        ids.append(cid)
    return cfg, conn, factory, bar, ids


def test_label_columns_never_include_the_row_itself(tmp_path):
    cfg, conn, factory, bar, _ = _labelled_set(tmp_path)
    ts = build_training(cfg, conn, ITEMS, None, NOW, factory, bar)
    s_pos, s_neg = label_columns(ts, full_pool(ts))
    pos = np.flatnonzero(ts.y == 1)
    i = pos[0]
    others = np.delete(pos, 0)
    assert np.isclose(s_pos[i], top_k_to(ts.vecs[[i]], ts.vecs[others], 3)[0])
    assert s_pos[i] < 0.999
    X = matrix(ts, s_pos, s_neg)
    assert X.shape == (10, len(FEATURES)) and list(FEATURES[:5]) == ["a", "p", "s_pos", "s_neg", "cites"]


def test_fold_label_features_use_only_other_folds(tmp_path):
    cfg, conn, factory, bar, _ = _labelled_set(tmp_path)
    ts = build_training(cfg, conn, ITEMS, None, NOW, factory, bar)
    folds = np.array([0, 1, 2, 0, 1, 2, 0, 1, 2, 0])
    pool = fold_pool(ts, folds, 0)
    assert not pool[:, folds == 0].any()               # nobody sees fold 0's labels in fold 0's fit
    s_pos, _ = label_columns(ts, pool)
    i = 0                                               # a positive in fold 0
    seen = np.flatnonzero((folds != 0) & (ts.y == 1))
    assert len(seen) >= 3
    assert np.isclose(s_pos[i], top_k_to(ts.vecs[[i]], ts.vecs[seen], 3)[0])
    j = 1                                               # a positive in fold 1: other training labels, not itself
    seen_j = np.flatnonzero((folds != 0) & (ts.y == 1) & (np.arange(10) != j))
    want = top_k_to(ts.vecs[[j]], ts.vecs[seen_j], 3)[0] if len(seen_j) >= 3 else 0.0
    assert np.isclose(s_pos[j], want)


def test_unknown_cites_counted_and_no_enrich_makes_no_request(tmp_path, monkeypatch):
    cfg, conn, factory, bar, ids = _labelled_set(tmp_path, 3, 3)
    web = FakeWeb({"api.openalex.org": lambda path, params: openalex_page([])})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    ts = build_training(cfg, conn, ITEMS, None, NOW, factory, bar)
    assert ts.n_unknown_cites == 6 and ts.enrich is None and web.requests == []


def test_unknown_cites_are_counted_over_the_rows_the_fit_uses(tmp_path):
    cfg, conn, factory, bar, ids = _labelled_set(tmp_path, 3, 3)
    # A labelled candidate with no text to embed is left out of the fit, so its citations are not the fit's.
    cur = conn.execute("INSERT INTO candidates (title, doi, authors, in_library) VALUES (NULL, '10.7/x', '[]', 0)")
    _label(conn, int(cur.lastrowid))
    ts = build_training(cfg, conn, ITEMS, None, NOW, factory, bar)
    assert ts.not_embedded == 1 and ts.n_unknown_cites == 6


def test_enrichment_takes_labelled_library_candidates(tmp_path, monkeypatch):
    cfg, conn, factory, bar = _setup(tmp_path)
    own = _cand(conn, TEXTS[0][0], TEXTS[0][1], "10.5/lib0")
    other = _cand(conn, "Unlabelled paper", "Text.", "10.8/u")
    mark_in_library(conn, ITEMS)
    _label(conn, own)

    def oa(path, params):
        work = openalex_work("W900", "10.5/lib0")
        work["referenced_works"] = ["https://openalex.org/W900", "https://openalex.org/W901"]
        return openalex_page([work])

    web = FakeWeb({"api.openalex.org": oa})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    ts = build_training(cfg, conn, ITEMS, openalex_client(KEY), NOW, factory, bar)
    assert ts.enrich is not None and ts.enrich.enriched == 1 and ts.n_unknown_cites == 0
    # Its own OpenAlex ID (a library ID) is not counted: one library citation, not two.
    assert conn.execute("SELECT library_cites FROM candidates WHERE cand_id = ?", (own,)).fetchone()[0] == 1
    assert conn.execute("SELECT enriched_at FROM candidates WHERE cand_id = ?", (other,)).fetchone()[0] is None
    assert len(web.requests) == 1 and "10.8" not in web.requests[0][0]


def test_labelled_candidates_are_embedded_once(tmp_path):
    cfg, conn, factory, bar, _ = _labelled_set(tmp_path, 3, 3)
    before = len(factory.embedder.calls)
    build_training(cfg, conn, ITEMS, None, NOW, factory, bar)
    first = len(factory.embedder.calls) - before
    build_training(cfg, conn, ITEMS, None, NOW, factory, bar)
    assert first == 6 and len(factory.embedder.calls) - before == 6
