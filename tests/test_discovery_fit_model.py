"""The learned fit on synthetic features."""

import warnings
from datetime import date

import numpy as np
import pytest

from zotwise.discovery.fit import model as m
from zotwise.discovery.fit.data import FEATURES, full_pool, label_columns, matrix

from fit_fakes import synthetic

DAY = date(2026, 12, 27)


def test_recall_at_the_bar_is_at_least_the_target_out_of_fold():
    ts = synthetic()
    got = m.fit_models(ts)
    for r in (got.primary, got.shadow):
        assert r.recall >= 0.95
        assert m.weighted_recall(r.oof, ts.y, ts.w, r.bar) >= 0.95
        # The largest such threshold: just above it, recall drops below the target.
        assert m.weighted_recall(r.oof, ts.y, ts.w, np.nextafter(r.bar, 1.0)) < 0.95
    assert got.primary.kind == m.LOGISTIC and got.shadow.kind == m.BOOSTED
    assert got.primary.c in m.C_GRID and got.primary.recall_title_only is not None
    assert got.primary.params["features"] == list(FEATURES)


def test_the_same_inputs_give_the_same_fit():
    a, b = m.fit_models(synthetic()), m.fit_models(synthetic())
    assert (a.primary.c, a.primary.bar) == (b.primary.c, b.primary.bar)
    assert np.array_equal(a.primary.oof, b.primary.oof) and np.array_equal(a.shadow.oof, b.shadow.oof)
    ts = synthetic()
    assert m.fit_id(DAY, ts, "cold-x") == m.fit_id(DAY, synthetic(), "cold-x")
    assert m.fit_id(DAY, ts, "cold-x") != m.fit_id(DAY, ts, "cold-y")
    assert m.fit_id(DAY, ts, "cold-x", m.BOOSTED).endswith("-gb")
    assert m.fit_id(DAY, ts, "cold-x").startswith("learned-2026-12-27-")


def test_predict_matches_scikit_learn():
    from sklearn.linear_model import LogisticRegression
    ts = synthetic()
    X = matrix(ts, *label_columns(ts, full_pool(ts)))
    params = m._logistic(X, ts.y, ts.w, 0.1)
    mean, scale = np.array(params["mean"]), np.array(params["scale"])
    ref = LogisticRegression(C=0.1, solver="lbfgs", max_iter=m.MAX_ITER).fit((X - mean) / scale, ts.y, sample_weight=ts.w)
    assert np.allclose(m.predict(params, X), ref.predict_proba((X - mean) / scale)[:, 1], atol=1e-9, rtol=0)


def test_weights_change_the_fit():
    half = m.fit_models(synthetic(neg_weight=0.5)).primary
    full = m.fit_models(synthetic(neg_weight=1.0)).primary
    assert half.params["intercept"] != pytest.approx(full.params["intercept"], abs=1e-6)
    # A negative at 0.5 counts half: the same as listing it with weight 1 in a set with half its weight elsewhere.
    ts = synthetic(neg_weight=0.5)
    X = matrix(ts, *label_columns(ts, full_pool(ts)))
    p1 = m._logistic(X, ts.y, ts.w, 1.0)
    p2 = m._logistic(X, ts.y, ts.w * 2, 0.5)       # scaling every weight by 2 is the same as doubling C
    assert np.allclose(p1["coef"], p2["coef"], atol=1e-4)


@pytest.mark.parametrize("n_pos,n_neg", [(30, 0), (30, 4), (4, 30)])
def test_a_degenerate_set_is_a_clear_error(n_pos, n_neg):
    with pytest.raises(m.FitError, match="each needs at least 5"):
        m.fit_models(synthetic(n_pos, n_neg))


def test_zero_weight_of_a_class_is_a_clear_error():
    with pytest.raises(m.FitError):
        m.fit_models(synthetic(20, 20, neg_weight=0.0))


def test_the_shadow_uses_the_same_folds(monkeypatch):
    seen = {"logistic": [], "boosted": []}
    real_logistic, real_boosted = m._logistic, m._boosted

    def logistic(X, y, w, c):
        seen["logistic"].append(len(y))
        return real_logistic(X, y, w, c)

    def boosted(X, y, w):
        seen["boosted"].append(len(y))
        return real_boosted(X, y, w)

    monkeypatch.setattr(m, "_logistic", logistic)
    monkeypatch.setattr(m, "_boosted", boosted)
    ts = synthetic(60, 60)
    got = m.fit_models(ts)
    # Each fold: 13 logistic fits and one boosted fit on the same training rows; then both refits on all.
    folds = [seen["logistic"][k * 13] for k in range(5)]
    assert seen["boosted"][:5] == folds and seen["boosted"][5] == 120 and seen["logistic"][-1] == 120
    assert sorted(np.bincount(got.folds).tolist()) == [24] * 5


def test_the_shadow_never_scores_under_the_default_and_its_numbers_are_kept():
    got = m.fit_models(synthetic())
    assert got.primary.params is not None and got.shadow.params is None
    n = got.shadow.numbers()
    assert set(n) == {"model_kind", "log_loss", "bar", "recall", "recall_title_only"} and n["model_kind"] == "boosted"


def test_boosted_in_use_is_deterministic():
    a, b = m.fit_models(synthetic(), m.BOOSTED), m.fit_models(synthetic(), m.BOOSTED)
    assert a.primary.kind == m.BOOSTED and a.shadow.kind == m.LOGISTIC
    ts = synthetic()
    X = matrix(ts, *label_columns(ts, full_pool(ts)))
    assert np.array_equal(a.primary.predict(X), b.primary.predict(X))


def test_no_warnings_from_the_fit():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        m.fit_models(synthetic(40, 40))


def test_a_stored_model_predicts_by_feature_name_when_the_features_change():
    """A new feed adds a flag to FEATURES. A model stored before it predicts by name: the new flag
    is ignored, and a stored feature the current list lacks reads 0."""
    rng = np.random.default_rng(1)
    X = rng.normal(size=(6, len(FEATURES)))
    old = [f for f in FEATURES if f != "cites"] + ["feed_gone"]   # fitted without `cites`, with a feed since dropped
    params = {"features": old, "mean": rng.normal(size=len(old)).tolist(),
              "scale": (1 + rng.random(len(old))).tolist(), "coef": rng.normal(size=len(old)).tolist(),
              "intercept": 0.3}
    cols = [FEATURES.index(f) for f in old[:-1]]
    X_old = np.column_stack([X[:, cols], np.zeros(6)])
    plain = {**params, "features": None}
    assert np.allclose(m.predict(params, X), m.predict(plain, X_old), atol=1e-12, rtol=0)
