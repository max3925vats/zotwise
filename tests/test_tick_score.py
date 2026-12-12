"""Scoring arms against the reading ticks: the weighted kept, noise and shown shares, the bar, and the report."""

import argparse
import io
from datetime import date

import pytest

from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.ticks import ensure_table as ensure_ticks
from zotwise.discovery.triage import tick_sample
from zotwise.discovery.triage.command import trial_command
from zotwise.discovery.triage.store import ensure_tables
from zotwise.discovery.triage.tick_sample import Stratum, TickMember, ensure_tick_sample
from zotwise.discovery.triage.tick_score import report, score

from triage_fakes import add_candidates, make_config

MEMBERS = [TickMember(1, "close, read", 4, True), TickMember(2, "close, read", 4, True),
           TickMember(3, "close, not read", 6, False), TickMember(4, "close, not read", 6, False),
           TickMember(5, "not", 10, False), TickMember(6, "not", 10, False)]


def test_weighted_shares():
    # Weights: close read 4/2 = 2, close not read 6/2 = 3, not 10/2 = 5.
    s = score("X", {1: True, 2: False, 3: True, 4: False, 5: True, 6: None}, MEMBERS)
    assert s.kept == pytest.approx(2 / 4)
    assert s.noise == pytest.approx((3 + 5) / (2 + 3 + 5))
    assert s.shown == pytest.approx(1000 * 10 / 20)
    assert s.failed == [6] and s.judged == 6 and not s.passes
    assert s.strata == {"close, read": (1, 2), "close, not read": (1, 2), "not": (1, 2)}


def test_the_bar_and_what_each_arm_missed():
    good = score("G", {1: True, 2: True, 3: True, 4: False, 5: False, 6: False}, MEMBERS)
    assert good.kept == 1 and good.noise == pytest.approx(3 / 7) and not good.passes
    best = score("H", {1: True, 2: True}, MEMBERS)
    assert best.passes and best.judged == 2
    text = report("s", MEMBERS, [good, best], date(2026, 12, 12))
    assert "Passing: H." in text and "- G: noise 0.429 is 0.095 over 0.333" in text
    text = report("s", MEMBERS, [good, best, score("I", {1: True, 2: True}, MEMBERS)], date(2026, 12, 12))
    assert "Passing, side by side above: H, I." in text


def test_score_ticks_reads_today_and_the_arms(tmp_path, monkeypatch):
    monkeypatch.setitem(tick_sample.DESIGNS, "t", (Stratum("close, read", "close", True, None, None),
                                                    Stratum("close, not read", "close", False, None, None)))
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 4)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    ensure_ticks(conn)
    conn.executemany("INSERT INTO reading_ticks (cand_id, list, read, imported_at) VALUES (?, 'close', ?, 't')",
                     [(ids[0], 1), (ids[1], 1), (ids[2], 0), (ids[3], 0)])
    ensure_tick_sample(conn, "t", "now")
    conn.executemany("INSERT INTO triage (cand_id, prompt_hash, verdict, skill_version, time) VALUES (?,?,?,?,?)",
                     [(c, "h", "close", "0.2.1", "t") for c in ids])
    conn.executemany("INSERT INTO trial_verdicts (sample, model, effort, route, skill_version, variant, cand_id, "
                     "verdict) VALUES ('t', 'm', 'medium', 'subscription', '0.3.0', 'B', ?, ?)",
                     [(ids[0], "read"), (ids[1], "read"), (ids[2], "not"), (ids[3], None)])
    conn.commit()
    conn.close()
    out = io.StringIO()
    args = argparse.Namespace(batch=None, from_ticks=False, score_ticks=True, sample="t", run_id="r")
    assert trial_command(cfg, [], args, out, today=date(2026, 12, 12)) == 0
    text = out.getvalue()
    assert "A (0.2.1, today's triage): kept 1.000, noise 0.500" in text and "fails" in text
    assert "B (0.3.0, m:medium): kept 1.000, noise 0.000" in text and "1 could not triage; passes" in text
    written = (cfg.data_dir / "discovery" / "redesign_test_report.md").read_text()
    assert "| B (0.3.0, m:medium) | 1.000 | 0.000 |" in written and f"c{ids[3]}" in written
