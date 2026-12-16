"""Error lines of `zotero inventory`, `zotero authorize`, `discovery topics` and `ingest adopt` go to stderr, never
stdout, so a caller piping stdout or running with --quiet still sees them; their ordinary lines stay on stdout."""

import subprocess
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.discovery import topics as tp
from zotwise.discovery.store import open_store, store_path
from zotwise.exit_codes import EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from zotwise.ingest.adopt import run_adopt
from zotwise.lock import LIBRARY, locks
from zotwise.zotero import command as zc
from zotwise.zotero.api import InventoryUnstable, ZoteroUnreachable
from zotwise.zotero.localwrite import LocalWriteError, ZoteroNotAnswering


def _cfg(tmp_path: Path) -> Config:
    return Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data",
                  zotero_api="http://localhost:23119/api/users/0", zotero_data_dir=tmp_path / "Zotero")


@pytest.mark.parametrize("exc, code, text", [
    (InventoryUnstable("the library changed during the read"), EXIT_STOP, "Zotero library read refused"),
    (ZoteroUnreachable("connection refused"), EXIT_UNREACHABLE, "Zotero local API unreachable"),
])
def test_zotero_inventory_errors_go_to_stderr(tmp_path, capsys, exc, code, text):
    def fetch(url):
        raise exc

    assert zc.run_inventory(_cfg(tmp_path), fetch=fetch, out=None) == code
    got = capsys.readouterr()
    assert text in got.err and text not in got.out
    assert "zotero inventory: http" in got.out               # its own opening line stays on stdout


def test_zotero_inventory_lock_held_goes_to_stderr(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)
    with locks(cfg.data_dir, (LIBRARY,), "another run", lambda m: None):
        assert zc.run_inventory(cfg, fetch=lambda url: [], out=None) == EXIT_LOCK
    got = capsys.readouterr()
    assert got.err.strip() and not got.out.strip()


@pytest.mark.parametrize("exc, code", [
    (ZoteroNotAnswering("Zotero does not answer"), EXIT_UNREACHABLE),
    (LocalWriteError("write refused"), 1),
    (subprocess.CalledProcessError(1, "security"), 1),
])
def test_zotero_authorize_errors_go_to_stderr(monkeypatch, capsys, exc, code):
    def fail(*args, **kwargs):
        raise exc

    monkeypatch.setattr(zc, "authorize", fail)
    assert zc.run_authorize() == code
    got = capsys.readouterr()
    assert "zotero authorize:" in got.err and "zotero authorize:" not in got.out
    assert "Asking Zotero for a local API key" in got.out


def test_zotero_authorize_a_one_time_key_goes_to_stderr(monkeypatch, capsys):
    monkeypatch.setattr(zc, "authorize", lambda *a, **k: False)
    assert zc.run_authorize() == 1
    got = capsys.readouterr()
    assert "allowed one write only" in got.err and "allowed one write only" not in got.out


def test_discovery_topics_failures_go_to_stderr(tmp_path, monkeypatch, capsys):
    conn = open_store(store_path(tmp_path))
    assert tp.topics_command(None, conn, [], None, False, None) == 1     # type: ignore[arg-type]
    got = capsys.readouterr()
    assert "No topic list stored yet" in got.err and "No topic list" not in got.out
    monkeypatch.setattr(tp, "recompute", lambda *a, **k: (None, 3, "counts failed"))
    assert tp.topics_command(None, conn, [], None, True, None) == 1      # type: ignore[arg-type]
    got = capsys.readouterr()
    assert "Recomputing failed (counts failed)" in got.err and "Recomputing failed" not in got.out
    assert "3 OpenAlex requests" in got.out
    conn.close()


def test_ingest_adopt_refused_goes_to_stderr(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert run_adopt(cfg, "exp1", "arm1", ["KA=1"], None) == 1
    got = capsys.readouterr()
    assert "nothing adopted" in got.err and "nothing adopted" not in got.out


def _found(**extra):
    from types import SimpleNamespace
    return SimpleNamespace(item_key="KA", skill_version="0.6.1", run_id="r1", transcript=Path("t.jsonl"),
                           stop_line="limit", auth="auth", model="m", refusal="refused", **extra)


@pytest.mark.parametrize("module, func", [("reclassify", "reclassify"), ("reclassify_auth", "reclassify_auth"),
                                          ("reclassify_refusals", "reclassify_refusals")])
def test_ingest_reclassify_without_a_state_database_or_with_the_lock_held_goes_to_stderr(tmp_path, monkeypatch,
                                                                                          capsys, module, func):
    import importlib
    mod = importlib.import_module(f"zotwise.ingest.{module}")
    monkeypatch.setattr(mod, "find", lambda cfg: [_found()])
    monkeypatch.setattr(mod, "_logged", lambda cfg: set())
    cfg = _cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)
    assert getattr(mod, func)(cfg, None) == 1
    got = capsys.readouterr()
    assert "No state database" in got.err and "No state database" not in got.out
    (cfg.data_dir / "state.sqlite").write_bytes(b"")
    with locks(cfg.data_dir, (LIBRARY,), "another run", lambda m: None):
        assert getattr(mod, func)(cfg, None) == EXIT_LOCK
    got = capsys.readouterr()
    assert "holds the library lock" in got.err and "holds the library lock" not in got.out


def test_ingest_clear_hold_and_release_errors_go_to_stderr(tmp_path, monkeypatch, capsys):
    import sys
    from zotwise.ingest import command as ic
    monkeypatch.setattr(ic, "LOCK_WAIT_SECONDS", 0)            # give up at once instead of waiting for the holder
    cfg = _cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)
    assert ic._with_library_lock(cfg, "ingest clear-hold", sys.stdout, lambda conn: 0) == 1
    got = capsys.readouterr()
    assert "No state database yet" in got.err and "No state database" not in got.out
    (cfg.data_dir / "state.sqlite").write_bytes(b"")
    with locks(cfg.data_dir, (LIBRARY,), "another run", lambda m: None):
        assert ic._with_library_lock(cfg, "ingest clear-hold", sys.stdout, lambda conn: 0) == EXIT_LOCK
    got = capsys.readouterr()
    assert "nothing changed" in got.err and "nothing changed" not in got.out


def test_equations_status_error_goes_to_stderr(tmp_path, monkeypatch, capsys):
    import sys
    from zotwise.equations import command as ec
    from zotwise.equations.due import DueError

    def fail(*args, **kwargs):
        raise DueError("no inventory snapshot")

    monkeypatch.setattr(ec, "plan", fail)
    assert ec.run_status(_cfg(tmp_path), sys.stdout) == 1
    got = capsys.readouterr()
    assert "no inventory snapshot" in got.err and "no inventory snapshot" not in got.out


def test_equations_status_config_error_goes_to_stderr(monkeypatch, capsys):
    from zotwise.config import ConfigError
    from zotwise.equations import command as ec

    def fail():
        raise ConfigError("config.toml: bad value")

    monkeypatch.setattr(ec, "load_config", fail)
    assert ec.equations_main(["status"]) == 1
    got = capsys.readouterr()
    assert "bad value" in got.err and "bad value" not in got.out
