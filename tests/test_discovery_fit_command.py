"""`discovery fit` and the status lines."""

import io
import os
from datetime import datetime, timezone

from zotwise.discovery.bars import _insert, Bar
from zotwise.discovery.fit import command as fc
from zotwise.discovery.fit import decide as d
from zotwise.discovery.fit.data import FEATURES
from zotwise.discovery.fit.week import Week
from zotwise.discovery.store import open_store, store_path
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME, lock

import numpy as np

from fit_fakes import synthetic
from test_discovery_prefilter import _cfg

NOW = datetime(2026, 12, 2, 6, tzinfo=timezone.utc)
INVENTORY_WRITTEN = datetime(2026, 11, 29, 6, tzinfo=timezone.utc)
COLD_V = "cold-2026-11-22-0123456789ab"


def _labels(conn, pos, neg_ticks, unsaved=0):
    rows = [(i, "pos", 1.0, "zotero_save") for i in range(pos)]
    rows += [(1000 + i, "neg", 1.0, "tick") for i in range(neg_ticks)]
    rows += [(2000 + i, "neg", 0.5, "unsaved") for i in range(unsaved)]
    conn.executemany("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,?)",
                     [(*r, "2026-11-30T06:00:00+00:00") for r in rows])
    conn.commit()


def _env(tmp_path, monkeypatch, pos, ticks, unsaved=0):
    cfg = _cfg(tmp_path)
    # The inventory's write time on the test's fixed clock, before the labels' time: otherwise it is the real
    # clock, and once that passes the labels' time the fit stops on "labels sync first".
    written = INVENTORY_WRITTEN.timestamp()
    os.utime(cfg.zotero_out_dir / "inventory.json", (written, written))
    conn = open_store(store_path(cfg.data_dir))
    _labels(conn, pos, ticks, unsaved)
    _insert(conn, Bar(COLD_V, 0.4, 0.3, 6, 6, NOW.isoformat()))
    conn.close()
    rng = np.random.default_rng(5)
    week = Week("run-7", list(range(40)), rng.normal(size=(40, len(FEATURES))), 12)
    monkeypatch.setattr(d, "build_training", lambda *a, **k: synthetic(60, 60))
    monkeypatch.setattr(d, "last_week", lambda *a, **k: week)
    return cfg


def _run(cfg, client=None):
    out = io.StringIO()
    code = fc.fit_command(cfg, [], client, "fit-1", out, None, NOW)
    return code, out.getvalue().splitlines()


def test_a_preview_fit_reports_and_writes_nothing(tmp_path, monkeypatch):
    cfg = _env(tmp_path, monkeypatch, 30, 10, 30)          # 30 positive, 25 negative by weight
    code, lines = _run(cfg)
    assert code == 0, lines
    assert lines[0] == "discovery fit (no enrichment)"
    assert lines[1] == ("Labels: pos zotero_save 30 (weight 30), neg tick 10 (weight 10), neg unsaved 30 "
                        "(weight 15)")
    assert any(ln.startswith("Fit learned-2026-12-02-") and ln.endswith("(preview: below 100 positive and 100 "
                                                                         "negative by weight)") for ln in lines)
    assert "Enrichment skipped (--no-enrich)" in lines
    assert any(ln.startswith("Chosen C: ") for ln in lines)
    assert any(ln.startswith("Out-of-fold recall at the bar: ") and "title only" in ln for ln in lines)
    assert any(ln.startswith("Last week's candidates (40 from run-7): above the bar learned ") and
               ln.endswith("cold 30 percent") for ln in lines)
    coef = next(ln for ln in lines if ln.startswith("Coefficients (standardised): "))
    assert "s_pos " in coef and "title_only " in coef
    pair = next(ln for ln in lines if ln.startswith("logistic: log loss "))
    assert " | boosted (shadow): log loss " in pair and pair.count("of 40") == 2
    assert any(ln.startswith("A run fit like it would") for ln in lines)
    assert "A run fit needs 70 more positive and 75 more negative" in lines
    assert lines[-1] == f"Score in use: cold {COLD_V}"
    assert "Not stored: a preview writes nothing" in lines
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM bars WHERE kind = 'learned'").fetchone()[0] == 0
    assert not any("\u2014" in ln for ln in lines)


def test_a_no_enrich_fit_above_the_run_line_is_a_preview_too(tmp_path, monkeypatch):
    cfg = _env(tmp_path, monkeypatch, 120, 120)
    code, lines = _run(cfg)                      # no client: --no-enrich
    assert code == 0, lines
    assert any(ln.startswith("Fit learned-") and ln.endswith("(preview: --no-enrich)") for ln in lines)
    assert "Not stored: a preview writes nothing" in lines
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM bars WHERE kind = 'learned'").fetchone()[0] == 0


def test_an_enriched_fit_above_the_run_line_stores_a_manual_row(tmp_path, monkeypatch):
    cfg = _env(tmp_path, monkeypatch, 120, 120)
    out = io.StringIO()
    code = fc.fit_command(cfg, [], object(), "fit-1", out, None, NOW)     # any client: enrichment on
    assert code == 0, out.getvalue()
    conn = open_store(store_path(cfg.data_dir))
    row = conn.execute("SELECT fit_id, kind, active_from FROM fits").fetchone()
    assert (row["kind"], row["active_from"]) == ("manual", None) and row["fit_id"].endswith("-m")


def test_below_twenty_counts_only_and_no_row(tmp_path, monkeypatch):
    cfg = _env(tmp_path, monkeypatch, 30, 10, 10)          # 15 negative by weight
    code, lines = _run(cfg)
    assert code == 0
    assert lines[-2] == ("No fit: needs 5 more negative (30 positive, 15 negative by weight; a preview needs 20 of "
                         "each, a run fit 100)")
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 0


def test_a_held_lock_stops_at_once(tmp_path, monkeypatch):
    cfg = _env(tmp_path, monkeypatch, 30, 30)
    with lock(cfg.data_dir / LOCK_NAME, "another run", lambda m: None):
        code, lines = _run(cfg)
    assert code == 5
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 0


def test_a_stale_label_set_says_to_sync_first(tmp_path, monkeypatch):
    cfg = _env(tmp_path, monkeypatch, 30, 30)
    inventory = cfg.zotero_out_dir / "inventory.json"
    later = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
    os.utime(inventory, (later, later))
    _, lines = _run(cfg)
    assert lines[1] == "The Zotero inventory is newer than the newest label: run `zotwise discovery labels sync` first"


def test_status_lines(tmp_path, monkeypatch):
    cfg = _env(tmp_path, monkeypatch, 120, 120)
    conn = open_store(store_path(cfg.data_dir))
    assert fc.status_lines(conn, cfg) == [f"Score in use: cold {COLD_V}", "Newest fit: none"]
    _run(cfg, object())       # enriched and above the run line: stored
    lines = fc.status_lines(conn, cfg)
    assert lines[0] == f"Score in use: cold {COLD_V}"
    assert lines[1].startswith("Newest fit: learned-2026-12-02-") and "(manual, 2026-12-02): 60 positive, 30 " \
        "negative by weight; recall " in lines[1]
