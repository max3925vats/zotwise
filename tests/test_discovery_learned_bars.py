"""Store versions 7 and 8, and learned bars kept apart from the cold bar."""

import dataclasses
from datetime import datetime, timezone

import numpy as np
import pytest

from zotwise.config import ConfigError, load_config
from zotwise.discovery.backlog import calibrate, match
from zotwise.discovery.bars import Bar, _insert, active_model, current_bar, insert_learned
from zotwise.discovery.store import SCHEMA_VERSION, open_store, store_path

from test_discovery_prefilter import _cfg

NOW = datetime(2026, 11, 26, 6, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 27, 6, tzinfo=timezone.utc)
COLD_V = "cold-2026-11-22-0123456789ab-c89abcdef"


def _cold(conn):
    bar = Bar(COLD_V, 0.4, 0.3, 10, 4, NOW.isoformat(), np.ones(3), np.zeros(3), 5, 2)
    _insert(conn, bar)
    return bar


def _fit(conn, fit_id, active_from=None, model_kind="logistic"):
    conn.execute("INSERT INTO fits (fit_id, kind, base_version, fitted_at, model_kind, active_from) "
                 "VALUES (?, 'run', ?, ?, ?, ?)", (fit_id, COLD_V, LATER.isoformat(), model_kind, active_from))
    conn.commit()


def test_a_version_6_store_opens_at_the_current_version_with_every_row_kept(tmp_path):
    path = store_path(tmp_path)
    conn = open_store(path)
    _cold(conn)
    conn.execute("DROP TABLE fits")
    conn.execute("PRAGMA user_version = 6")
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (1, 'pos', 1.0, 'tick', 't')")
    conn.commit()
    conn.close()
    conn = open_store(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM fits").fetchone()[0] == 0
    assert tuple(conn.execute("SELECT cand_id, label FROM labels").fetchone()) == (1, "pos")
    got = current_bar(conn, True)
    assert got is not None and got.model_version == COLD_V and got.base_version is None


def test_a_learned_row_never_reads_as_the_cold_bar(tmp_path):
    conn = open_store(store_path(tmp_path))
    cold = _cold(conn)
    learned = insert_learned(conn, "learned-2026-12-27-aaaaaaaa", 0.31, cold, LATER)
    assert learned.centered and learned.means is not None
    assert np.array_equal(learned.means[0], cold.mean_title_abstract)
    got = current_bar(conn, True)
    assert got is not None and got.model_version == COLD_V
    assert calibrate._version(conn) == COLD_V
    assert match._latest_version(conn) == COLD_V


def test_active_model(tmp_path):
    cfg = dataclasses.replace(_cfg(tmp_path), discovery_cuts=("centered",))
    conn = open_store(store_path(cfg.data_dir))
    cold = _cold(conn)
    fit_id = "learned-2026-12-27-aaaaaaaa"
    insert_learned(conn, fit_id, 0.31, cold, LATER)
    _fit(conn, fit_id)
    assert active_model(conn, cfg).model_version == COLD_V          # fitted, not in use
    conn.execute("UPDATE fits SET active_from = ? WHERE fit_id = ?", (LATER.isoformat(), fit_id))
    conn.commit()
    got = active_model(conn, cfg)
    assert got.model_version == fit_id and got.learned and got.title_abstract == got.title_only == 0.31
    assert active_model(conn, dataclasses.replace(cfg, discovery_learned="off")).model_version == COLD_V
    # A logistic fit in use does not stand in for the boosted model.
    assert active_model(conn, dataclasses.replace(cfg, discovery_learned_model="boosted")).model_version == COLD_V


def test_config_learned_keys(tmp_path):
    path = tmp_path / "config.toml"
    base = f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path / "data"}"\n'
    path.write_text(base, encoding="utf-8")
    cfg = load_config(path)
    assert (cfg.discovery_learned, cfg.discovery_learned_model) == ("auto", "logistic")
    path.write_text(base + 'discovery_learned = "off"\ndiscovery_learned_model = "boosted"\n', encoding="utf-8")
    cfg = load_config(path)
    assert (cfg.discovery_learned, cfg.discovery_learned_model) == ("off", "boosted")
    path.write_text(base + 'discovery_learned = "on"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_a_version_7_store_opens_at_the_current_version_with_every_row_kept(tmp_path):
    path = store_path(tmp_path)
    conn = open_store(path)
    _cold(conn)
    _fit(conn, "learned-2026-12-27-aaaaaaaa")
    conn.execute("DROP TABLE s2_ids")
    conn.execute("PRAGMA user_version = 7")
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (1, 'neg', 1.0, 'tick', 't')")
    conn.commit()
    conn.close()
    conn = open_store(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM s2_ids").fetchone()[0] == 0
    assert tuple(conn.execute("SELECT cand_id, label FROM labels").fetchone()) == (1, "neg")
    assert conn.execute("SELECT fit_id FROM fits").fetchone()[0] == "learned-2026-12-27-aaaaaaaa"
    assert current_bar(conn, True).model_version == COLD_V


def test_a_new_store_is_created_with_s2_ids(tmp_path):
    conn = open_store(store_path(tmp_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(s2_ids)")]
    assert cols == ["doi", "paper_id", "fetched_at"]
