"""The prefilter's arithmetic on small hand-built vectors with known answers."""

import math
from datetime import date

import numpy as np
import pytest

from zotwise.discovery import score as sc


def _at(cos: float) -> list:
    """A 2D unit vector at the given cosine to e1."""
    return [cos, math.sqrt(1 - cos * cos)]


def test_top_five_mean_to_a_reference_set():
    x = np.array([[1.0, 0.0], [0.0, 2.0]])          # e1, and e2 at length 2 (length does not matter)
    ref = np.array([_at(c) for c in (0.9, 0.8, 0.7, 0.6, 0.5, 0.1)])
    got = sc.top_k_to(x, ref, 5)
    assert got[0] == pytest.approx(0.7)              # (0.9 + 0.8 + 0.7 + 0.6 + 0.5) / 5
    sines = sorted((math.sqrt(1 - c * c) for c in (0.9, 0.8, 0.7, 0.6, 0.5, 0.1)), reverse=True)
    assert got[1] == pytest.approx(sum(sines[:5]) / 5)


def test_fewer_reference_vectors_than_five_and_none():
    x = np.array([[1.0, 0.0]])
    assert sc.top_k_to(x, np.array([_at(0.9), _at(0.5)]), 5)[0] == pytest.approx(0.7)
    assert sc.top_k_to(x, np.zeros((0, 0)), 5)[0] == 0.0          # no profiles: p is 0
    assert sc.top_k_to(np.zeros((0, 2)), np.array([_at(0.9)]), 5).shape == (0,)


def test_a_zero_vector_scores_zero_not_nan():
    assert sc.top_k_to(np.array([[0.0, 0.0]]), np.array([_at(0.9)]), 5)[0] == 0.0


def test_label_similarity_is_zero_below_three_labels():
    x = np.array([[1.0, 0.0]])
    two = np.array([_at(0.9), _at(0.8)])
    assert sc.label_similarity(x, two)[0] == 0.0
    four = np.array([_at(c) for c in (0.9, 0.8, 0.7, 0.2)])
    assert sc.label_similarity(x, four)[0] == pytest.approx(0.8)    # top 3
    assert sc.label_similarity(x, np.zeros((0, 0)))[0] == 0.0


def test_leave_one_out_leaves_out_itself_and_a_duplicate_twin():
    d = 1 / math.sqrt(2)
    # e1 twice (a duplicate Zotero item), e2, and the diagonal.
    lib = np.array([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0], [d, d]])
    got = sc.leave_one_out(lib)
    # e1: the twin is left out; e2 (0) and the diagonal (d) remain.
    assert got[0] == pytest.approx(d / 2) and got[1] == pytest.approx(d / 2)
    assert got[2] == pytest.approx(d / 3)              # e2: e1, e1 (0 each), diagonal (d)
    assert got[3] == pytest.approx(d)                  # the diagonal: d to each of the three
    # The 5th percentile, numpy's linear rule: sorted values, position 0.05 * 3 = 0.15.
    ordered = sorted([d / 2, d / 2, d / 3, d])
    expected = ordered[0] + 0.15 * (ordered[1] - ordered[0])
    assert sc.percentile(got, 5) == pytest.approx(expected)


def test_a_vector_with_only_its_twin_has_no_value_and_is_left_out_of_the_bar():
    lib = np.array([[1.0, 0.0], [1.0, 0.0]])
    got = sc.leave_one_out(lib)
    assert np.isnan(got).all()
    assert sc.percentile(got, 5) is None


def test_leave_one_out_matches_a_plain_loop():
    rng = np.random.default_rng(7)
    lib = rng.normal(size=(40, 6))
    lib[5] = lib[4] * 3.0                              # a twin at another length: cosine 1
    got = sc.leave_one_out(lib)
    u = lib / np.linalg.norm(lib, axis=1, keepdims=True)
    for i in range(len(lib)):
        sims = sorted((float(u[i] @ u[j]) for j in range(len(lib)) if j != i and float(u[i] @ u[j]) < 0.995),
                      reverse=True)
        assert got[i] == pytest.approx(sum(sims[:5]) / 5)
    assert sc.percentile(got, 5) == pytest.approx(float(np.percentile(got, 5)))


def test_chunks_give_the_same_answer(monkeypatch):
    rng = np.random.default_rng(3)
    x, ref = rng.normal(size=(25, 4)), rng.normal(size=(9, 4))
    whole = sc.top_k_to(x, ref, 5)
    monkeypatch.setattr(sc, "CHUNK", 4)
    assert np.allclose(sc.top_k_to(x, ref, 5), whole)


def test_cold_version_hashes_keys_of_both_kinds_in_any_order():
    digest = sc.keys_hash(["b", "a"], ["c"])
    assert digest == sc.keys_hash(["a", "b"], ["c"]) and len(digest) == 8
    assert digest != sc.keys_hash(["a", "b"], ["c", "d"])
    assert digest != sc.keys_hash(["a", "b", "c"], [])           # the kind is part of the key
    assert sc.cold_version(date(2026, 11, 22), digest) == f"cold-2026-11-22-{digest}"
