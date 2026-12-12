"""The trial sample drawn from reading ticks: strata, populations, a fixed draw, reuse, and the command line."""

import argparse
import io

import pytest

from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage import tick_sample
from zotwise.discovery.triage.command import trial_command
from zotwise.discovery.triage.store import ensure_tables
from zotwise.discovery.triage.tick_sample import SampleError, Stratum, draw, ensure_tick_sample, load

from triage_fakes import add_candidates, make_config

DESIGN = (Stratum("close, read", "close", True, 2, None), Stratum("close, not read", "close", False, 2, None),
          Stratum("adj, read", "adj", True, None, 100), Stratum("adj, not read", "adj", False, 2, 100))


def _store(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 20)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    tick_sample.ensure_table(conn)  # the ticks table, as an import makes it
    rows = [(c, "close", int(i < 4)) for i, c in enumerate(ids[:10])]
    rows += [(c, "adj", int(i < 1)) for i, c in enumerate(ids[10:20])]
    conn.executemany("INSERT INTO reading_ticks (cand_id, list, read, imported_at) VALUES (?,?,?,'t')", rows)
    conn.commit()
    return cfg, conn, ids


def test_strata_and_populations(tmp_path):
    _, conn, ids = _store(tmp_path)
    got = draw(conn, DESIGN)
    by = {}
    for m in got:
        by.setdefault(m.stratum, []).append(m)
    assert {k: len(v) for k, v in by.items()} == {"close, read": 2, "close, not read": 2, "adj, read": 1,
                                                  "adj, not read": 2}
    # A whole list stands for itself; a sampled list for its share of the group.
    assert by["close, read"][0].population == 4 and by["close, not read"][0].population == 6
    assert by["adj, read"][0].population == pytest.approx(10) and by["adj, not read"][0].population == 90
    assert all(m.read for m in by["close, read"]) and not any(m.read for m in by["adj, not read"])
    assert [m.position for m in got] == list(range(7))
    assert [m.cand_id for m in got] == [m.cand_id for m in draw(conn, DESIGN)]      # fixed seed
    conn.close()


def test_stored_once_and_reused(tmp_path, monkeypatch):
    monkeypatch.setitem(tick_sample.DESIGNS, "t", DESIGN)
    _, conn, _ = _store(tmp_path)
    first, fresh = ensure_tick_sample(conn, "t", "now")
    again, fresh2 = ensure_tick_sample(conn, "t", "later")
    assert fresh and not fresh2 and [m.cand_id for m in first] == [m.cand_id for m in again]
    assert load(conn, "t")[0].stratum == first[0].stratum
    conn.close()


def test_a_short_list_or_unknown_design_stops(tmp_path, monkeypatch):
    _, conn, _ = _store(tmp_path)
    with pytest.raises(SampleError, match="only 9"):
        draw(conn, (Stratum("x", "adj", False, 50, 100),))
    with pytest.raises(SampleError, match="not imported"):
        draw(conn, (Stratum("x", "none", None, 1, None),))
    with pytest.raises(SampleError, match="no tick design"):
        ensure_tick_sample(conn, "nope", "now")
    conn.close()


def test_from_ticks_on_the_command_line(tmp_path, monkeypatch):
    monkeypatch.setitem(tick_sample.DESIGNS, "t", DESIGN)
    cfg, conn, _ = _store(tmp_path)
    conn.close()
    args = argparse.Namespace(batch=None, from_ticks=True, sample="t", run_id="r1", score=False)
    out = io.StringIO()
    assert trial_command(cfg, [], args, out) == 0
    assert "7 papers (drawn now)" in out.getvalue() and "adj, not read: 2 drawn, 0 read, standing for 90" in \
        out.getvalue()
