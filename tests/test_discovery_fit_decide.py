"""Qualify and switch."""

import dataclasses
import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from zotwise.discovery.bars import Bar, _insert, active_model
from zotwise.discovery.fit import decide as d
from zotwise.discovery.fit.data import FEATURES
from zotwise.discovery.fit.model import BOOSTED, ModelResult
from zotwise.discovery.fit.week import Week
from zotwise.discovery.store import open_store, store_path

from fit_fakes import synthetic
from test_discovery_prefilter import _cfg

SUNDAY = datetime(2026, 12, 27, 6, tzinfo=timezone.utc)
COLD_V = "cold-2026-11-22-0123456789ab"


def _result(recall=0.96):
    return ModelResult("logistic", np.zeros(1), 0.4, 0.3, recall, None)


@pytest.mark.parametrize("recall,learned,cold,prev,ok,why", [
    (0.96, 0.10, 0.20, None, True, None),
    (0.94, 0.10, 0.20, None, False, "recall"),
    (0.96, 0.25, 0.20, None, False, "not below the cold share"),
    (0.96, 0.10, None, None, False, "no candidates"),
    (0.96, 0.19, 0.30, 0.09, False, "more than doubled"),
    (0.96, 0.18, 0.30, 0.09, True, None),
    (0.96, 0.04, 0.30, 0.09, False, "more than halved"),
    (0.96, 0.045, 0.30, 0.09, True, None),
    (0.96, 0.10, 0.20, 0.0, True, None),
])
def test_qualify(recall, learned, cold, prev, ok, why):
    got, reason = d.qualify(_result(recall), learned, cold, prev)
    assert got is ok
    assert (reason is None) if why is None else (why in reason)


def _labels(conn, pos, ticks, unsaved):
    rows = [(i, "pos", 1.0, "zotero_save") for i in range(pos)]
    rows += [(1000 + i, "neg", 1.0, "tick") for i in range(ticks)]
    rows += [(2000 + i, "neg", 0.5, "unsaved") for i in range(unsaved)]
    conn.executemany("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,'t')", rows)
    conn.commit()


def test_eligibility_counts_by_weight(tmp_path):
    conn = open_store(store_path(tmp_path))
    _labels(conn, 100, 50, 99)
    e = d.eligibility(conn)
    assert (e.pos_weight, e.neg_weight) == (100.0, 99.5) and not e.ok(d.RUN_MIN) and e.ok(d.PREVIEW_MIN)
    assert e.missing(d.RUN_MIN) == "needs 0.5 more negative"
    _labels(conn, 0, 0, 0)
    conn.execute("INSERT INTO labels VALUES (5000, 'neg', 0.5, 'unsaved', 't')")
    assert d.eligibility(conn).ok(d.RUN_MIN)


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    """fit_and_decide with a synthetic training set and week, and qualify answering from a script."""
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    _labels(conn, 120, 120, 0)
    base = Bar(COLD_V, 0.4, 0.3, 6, 6, SUNDAY.isoformat())
    _insert(conn, base)
    rng = np.random.default_rng(3)
    X = rng.normal(size=(50, len(FEATURES)))
    monkeypatch.setattr(d, "build_training", lambda *a, **k: synthetic(seed=len(script["seen"])))
    # Each run its own week: a rerun of the same week never makes a streak.
    monkeypatch.setattr(d, "last_week", lambda *a, **k: Week(f"run-{len(script['seen'])}", list(range(50)), X, 20))
    script = {"answers": [], "seen": []}

    def qualify(result, share, cold, prev):
        script["seen"].append(prev)
        ok = script["answers"].pop(0)
        return ok, None if ok else "scripted"

    monkeypatch.setattr(d, "qualify", qualify)

    def run(answers, kinds, cfg_=None):
        script["answers"] = list(answers)
        outs = []
        for i, kind in enumerate(kinds):
            outs.append(d.fit_and_decide(cfg_ or cfg, conn, [], None, SUNDAY + timedelta(days=7 * len(outs)),
                                         None, base, kind, f"run-{i}"))
        return outs

    return cfg, conn, run


def test_qualify_fail_qualify_does_not_switch(scripted):
    cfg, conn, run = scripted
    outs = run([True, False, True], [d.RUN] * 3)
    assert [o.active for o in outs] == [False, False, False]
    assert active_model(conn, cfg).model_version == COLD_V


def test_two_qualifying_in_a_row_switch_and_then_each_qualifying_replaces(scripted):
    cfg, conn, run = scripted
    outs = run([True, True, False, True], [d.RUN] * 4)
    assert [o.active for o in outs] == [False, True, False, True]
    assert "previous learned model stays in use" in outs[2].reason
    assert active_model(conn, cfg).model_version == outs[3].fit_id


def test_a_non_qualifying_fit_leaves_the_one_in_use(scripted):
    cfg, conn, run = scripted
    outs = run([True, True, False], [d.RUN] * 3)
    assert active_model(conn, cfg).model_version == outs[1].fit_id


def test_a_manual_fit_neither_breaks_nor_makes_a_streak(scripted):
    cfg, conn, run = scripted
    outs = run([True, False, True], [d.RUN, d.MANUAL, d.RUN])
    assert [o.active for o in outs] == [False, False, True]
    assert conn.execute("SELECT COUNT(*) FROM fits WHERE kind = 'manual' AND active_from IS NOT NULL").fetchone()[0] == 0


def test_manual_fits_never_count_as_the_previous_share(scripted, monkeypatch):
    cfg, conn, run = scripted
    seen = []
    real = d.previous_run_fit
    monkeypatch.setattr(d, "previous_run_fit", lambda *a: seen.append(real(*a)) or seen[-1])
    outs = run([True, True, True], [d.RUN, d.MANUAL, d.RUN])
    assert seen[0] is None and seen[1]["fit_id"] == outs[0].fit_id
    assert seen[2]["fit_id"] == outs[0].fit_id          # the manual fit in between is skipped


def test_off_stores_and_reports_but_switches_nothing(scripted):
    cfg, conn, run = scripted
    off = dataclasses.replace(cfg, discovery_learned="off")
    outs = run([True, True], [d.RUN, d.RUN], off)
    assert [o.active for o in outs] == [False, False] and all(o.qualifies for o in outs)
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 2
    assert active_model(conn, cfg).model_version == COLD_V


def test_below_the_minimum_no_run_fit(tmp_path):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    _labels(conn, 120, 50, 99)       # 99.5 negative by weight
    base = Bar(COLD_V, 0.4, 0.3, 6, 6, SUNDAY.isoformat())
    out = d.fit_and_decide(cfg, conn, [], None, SUNDAY, None, base, d.RUN)
    assert not out.fitted and out.error == "needs 0.5 more negative"
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 0


def test_the_fits_row_carries_both_models(scripted):
    cfg, conn, run = scripted
    out = run([True], [d.RUN])[0]
    row = conn.execute("SELECT * FROM fits").fetchone()
    assert row["model_kind"] == "logistic" and row["c"] is not None and row["model"]
    assert row["week_candidates"] == 50 and row["share_cold"] == pytest.approx(0.4)
    shadow = json.loads(row["shadow"])
    assert shadow["model_kind"] == "boosted" and {"log_loss", "bar", "recall", "week_kept"} <= set(shadow)
    bar = conn.execute("SELECT kind, base_version FROM bars WHERE model_version = ?", (out.fit_id,)).fetchone()
    assert tuple(bar) == ("learned", COLD_V)


def test_boosted_in_use_gets_its_own_id_and_streak(scripted):
    cfg, conn, run = scripted
    boosted = dataclasses.replace(cfg, discovery_learned_model=BOOSTED)
    outs = run([True, True], [d.RUN, d.RUN], boosted)
    assert outs[1].active and outs[1].fit_id.endswith("-gb")
    assert active_model(conn, boosted).model_version == outs[1].fit_id
    assert active_model(conn, cfg).model_version == COLD_V       # no logistic fit is in use


def test_a_same_day_rerun_gets_its_own_id_and_never_replaces_the_fit_in_use(scripted, monkeypatch):
    cfg, conn, run = scripted
    outs = run([True, True], [d.RUN] * 2)
    monkeypatch.setattr(d, "build_training", lambda *a, **k: synthetic(seed=1))     # the second fit's labels
    monkeypatch.setattr(d, "qualify", lambda *a: (False, "scripted"))
    in_use = outs[1].fit_id
    assert active_model(conn, cfg).model_version == in_use
    # The same day, the same labels and a failing check: before, the rerun took the same id and its row
    # replaced the one in use with no active date, so the learned bar went off without a word.
    again = d.fit_and_decide(cfg, conn, [], None, SUNDAY + timedelta(days=7, hours=2), None,
                             Bar(COLD_V, 0.4, 0.3, 6, 6, SUNDAY.isoformat()), d.RUN, "run-again")
    assert again.fit_id != in_use and again.fit_id.startswith(in_use)
    row = conn.execute("SELECT active_from FROM fits WHERE fit_id = ?", (in_use,)).fetchone()
    assert row["active_from"] is not None
    assert active_model(conn, cfg).model_version in (in_use, again.fit_id)
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 3
