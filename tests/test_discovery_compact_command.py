"""`discovery compact`: VACUUM of the store, then the embedding cache, under both locks; refused while either is
held, and when the disk has less room than the larger file."""

import contextlib
import hashlib
import io

from zotwise.discovery import command
from zotwise.discovery import compact as compact_mod
from zotwise.discovery.store import store_path
from zotwise.discovery.tidy import tidy
from zotwise.exit_codes import EXIT_LOCK, EXIT_STOP
from zotwise.lock import DISCOVERY, LIBRARY as LIBRARY_LOCK, locks

from test_discovery_tidy_parts import LIBRARY, NOW, OLD, _bar, _cfg, _cand, _score, _scored_store


def _main(argv):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out)
    return code, out.getvalue() + err.getvalue()


def _tidied(tmp_path, monkeypatch):
    """A store and cache with much removed by the tidy, so their files hold free pages."""
    cfg = _cfg(tmp_path)
    conn, version = _scored_store(cfg)
    _bar(conn, "cold-2026-01-01-retired00000", at="2026-01-01T00:00:00+00:00")
    for cid in range(100, 400):
        _cand(conn, cid, f"Old paper {cid}", "An abstract " * 200, first_seen=OLD)
        # A row under the score in use as well: a paper whose only row is retired and has no cached vector keeps
        # that row, and with no score in use it never becomes a seen record, so the tidy would free nothing here.
        _score(conn, cid, version)
        _score(conn, cid, "cold-2026-01-01-retired00000")
    conn.commit()
    tidy(cfg, conn, LIBRARY, NOW)
    conn.close()
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    return cfg


def _digest(cfg):
    return [hashlib.sha256(p.read_bytes()).hexdigest() for p in (store_path(cfg.data_dir), cfg.embeddings_path)]


def test_compact_gives_the_free_pages_back_and_prints_the_sizes(tmp_path, monkeypatch):
    cfg = _tidied(tmp_path, monkeypatch)
    before = store_path(cfg.data_dir).stat().st_size
    code, text = _main(["compact"])
    assert code == 0, text
    assert store_path(cfg.data_dir).stat().st_size < before
    assert "store: " in text and " before, " in text and " after (" in text and "embedding cache: " in text


def test_compact_refuses_while_either_lock_is_held(tmp_path, monkeypatch):
    cfg = _tidied(tmp_path, monkeypatch)
    for domain in (LIBRARY_LOCK, DISCOVERY):
        before = _digest(cfg)
        with locks(cfg.data_dir, (domain,), "someone else", lambda m: None):
            code, _ = _main(["compact"])
        assert code == EXIT_LOCK and _digest(cfg) == before


def test_compact_refuses_when_the_disk_has_less_room_than_the_larger_file(tmp_path, monkeypatch):
    cfg = _tidied(tmp_path, monkeypatch)
    before = _digest(cfg)
    larger = max(store_path(cfg.data_dir).stat().st_size, cfg.embeddings_path.stat().st_size)
    monkeypatch.setattr(compact_mod, "_disk_free", lambda path: larger - 1)
    code, text = _main(["compact"])
    assert code == EXIT_STOP and "refused, nothing changed" in text and _digest(cfg) == before
