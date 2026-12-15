"""Feed pruning by marginal yield."""

import io
import math

import numpy as np
import pytest

from zotwise.discovery import command, pruning
from zotwise.discovery.store import Candidate, open_store, store_path, upsert

from test_discovery_prefilter import NOW, _cfg


def _beta_tail(k: int, n: int, p: float = 0.01) -> float:
    """The Beta(1 + k, 1 + n - k) mass above p, by numeric integration (no scipy), in log space for stability."""
    a, b = 1 + k, 1 + n - k
    x = np.linspace(0.0, 1.0, 400_001)[1:-1]
    log_pdf = (a - 1) * np.log(x) + (b - 1) * np.log1p(-x) - (math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b))
    pdf = np.exp(log_pdf)
    above = x > p
    return float(np.trapezoid(pdf[above], x[above]) / np.trapezoid(pdf, x))


@pytest.mark.parametrize("k,n", [(0, 50), (0, 250), (1, 300), (3, 200), (5, 400), (10, 500)])
def test_the_binomial_form_is_the_beta_tail(k, n):
    assert pruning.tail_above(k, n) == pytest.approx(_beta_tail(k, n), abs=2e-4)


def test_k_zero_proposes_from_about_300_not_at_200():
    assert pruning.tail_above(0, 200) > 0.05
    assert pruning.tail_above(0, 297) >= 0.05 > pruning.tail_above(0, 298)
    assert not pruning.UnitYield(("feed", "x"), 200, 0, 0).proposed
    assert pruning.UnitYield(("feed", "x"), 300, 0, 0).proposed
    assert not pruning.UnitYield(("feed", "x"), 300, 5, 5).proposed


def _runs(conn):
    for run_id, kind in (("week-1", "run"), ("backlog-1", "backlog"), ("backfill-2024-03-journal-x", "backfill"),
                         ("dry-1", "dry_run")):
        conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                     (run_id, kind, NOW.isoformat(), NOW.isoformat(), "ok", "{}"))


def _add(conn, i, sightings, section="close", label=None):
    cid = 0
    for feed, detail, run in sightings:
        cid = upsert(conn, Candidate(f"Paper {i}", doi=f"10.6/{i}"), feed, detail, run, NOW)
    conn.execute("INSERT INTO shown (cand_id, note_date, section) VALUES (?, '2026-11-29', ?)", (cid, section))
    if label:
        conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,'t')",
                     (cid, *label))
    return cid


def _yields(conn):
    return {y.unit: (y.shown, y.positives, y.marginal) for y in pruning.yields(conn)}


def test_a_positive_found_by_two_feeds_is_marginal_for_neither(tmp_path):
    conn = open_store(store_path(tmp_path))
    _runs(conn)
    save = ("pos", 1.0, "zotero_save")
    _add(conn, 1, [("journal", "0021-9673", "week-1"), ("topic", "T7", "week-1")], label=save)
    _add(conn, 2, [("journal", "0021-9673", "week-1"), ("journal", "1234-5678", "week-1")], label=save)
    _add(conn, 3, [("topic", "T7", "week-1")], label=("neg", 0.5, "unsaved"))
    got = _yields(conn)
    assert got[("feed", "journal")] == (2, 2, 1)       # paper 2 found by journal alone among feeds
    assert got[("feed", "topic")] == (2, 1, 0)
    assert got[("journal", "0021-9673")] == (2, 2, 0)  # paper 2 also found by the other ISSN
    assert got[("journal", "1234-5678")] == (1, 1, 0)
    assert got[("topic", "T7")] == (2, 1, 0)


def test_backlog_and_backfill_notes_and_sightings_are_ignored(tmp_path):
    conn = open_store(store_path(tmp_path))
    _runs(conn)
    _add(conn, 1, [("journal", "0021-9673", "week-1")])
    _add(conn, 2, [("journal", "0021-9673", "week-1")], section="backlog")
    _add(conn, 3, [("journal", "0021-9673", "week-1")], section="backfill")
    _add(conn, 4, [("journal", "1111-1111", "backfill-2024-03-journal-x")])
    _add(conn, 5, [("journal", "2222-2222", "dry-1")])
    got = _yields(conn)
    assert got[("feed", "journal")] == (1, 0, 0)
    assert ("journal", "1111-1111") not in got and ("journal", "2222-2222") not in got


def test_alert_queries_are_grouped_through_alert_messages(tmp_path):
    conn = open_store(store_path(tmp_path))
    _runs(conn)
    conn.executemany("INSERT INTO alert_messages (msg_uid, account, alert_date, alert_query, status) "
                     "VALUES (?, 'a', 't', ?, 'parsed')", [("m1", "protein A"), ("m2", "protein A"),
                                                            ("m3", "Smith J")])
    _add(conn, 1, [("scholar_alert", "m1", "week-1")], section="scholar_alert")
    _add(conn, 2, [("scholar_alert", "m2", "week-1")], section="scholar_alert",
         label=("pos", 1.0, "zotero_save"))
    _add(conn, 3, [("scholar_alert", "m3", "week-1")], section="scholar_alert")
    got = _yields(conn)
    assert got[("scholar_alert", "protein A")] == (2, 1, 1)
    assert got[("scholar_alert", "Smith J")] == (1, 0, 0)


def test_proposals_come_first_in_the_report(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    _runs(conn)
    for i in range(300):
        _add(conn, i, [("europepmc", "query a", "week-1")])
    for i in range(300, 310):
        _add(conn, i, [("journal", "0021-9673", "week-1")], label=("pos", 1.0, "zotero_save"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["feeds"], out) == 0
    lines = out.getvalue().splitlines()
    assert lines[0] == "discovery feeds"
    assert lines[1].endswith(": 2")
    assert lines[2].startswith("  drop feed europepmc: shown 300, marginal positives 0, P 0.04")
    assert lines[3].startswith("  drop europepmc query a: shown 300")
    assert not any("\u2014" in ln for ln in lines)
    assert pruning.proposal_count(open_store(store_path(cfg.data_dir))) == 2


def test_a_topic_sighting_that_names_no_topic_counts_for_the_feed_only(tmp_path):
    conn = open_store(store_path(tmp_path))
    _runs(conn)
    _add(conn, 1, [("topic", "", "week-1")])
    got = _yields(conn)
    assert ("feed", "topic") in got and ("topic", "") not in got
