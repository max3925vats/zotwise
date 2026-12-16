"""Wiring that other tests replace: the live probes of `discovery run --dry-run`, the arXiv User-Agent the keyword
feed's Engine sets, and `discovery run` when Zotero does not answer. Nothing reaches the network: the probes are
built, never called, and the Engine factory is a stub."""

import io
import json


from zotwise.config import Config
from zotwise.discovery import command, sunday
from zotwise.discovery import findpapers_feed as fpf
from zotwise.discovery.store import open_store, store_path
from zotwise.zotero.api import ZoteroUnreachable


def test_the_arxiv_probe_carries_the_arxiv_address_only(tmp_path):
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path, crossref_mailto="crossref@example.org",
                 arxiv_mailto="arxiv@example.org")
    probes = command.check_probes(cfg)
    agent = probes.arxiv.headers["User-Agent"]
    assert "arxiv@example.org" in agent and "crossref@example.org" not in agent


def test_the_engine_sets_the_arxiv_agent_with_the_arxiv_address(monkeypatch):
    # findpapers is a main dependency, so a plain import: were a findpapers update to move the connector, the
    # agent would silently go unset in production (arxiv_user_agent returns False), and this must fail, not skip.
    import findpapers.connectors.arxiv as arxiv
    original = arxiv.ArxivConnector._prepare_headers
    monkeypatch.setattr(fpf, "engine", lambda key: object())     # a stub Engine: nothing is built or asked
    try:
        assert fpf.LazyEngine(None, contact="arxiv@example.org").get() is not None
        headers = arxiv.ArxivConnector()._prepare_headers({})
        assert headers["User-Agent"] == "zotwise/1.0 (mailto:arxiv@example.org)"
    finally:
        arxiv.ArxivConnector._prepare_headers = original  # type: ignore[method-assign]


def _cfg(tmp_path, monkeypatch):
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", zotero_api="http://127.0.0.1:23119/api",
                 zotero_data_dir=tmp_path / "zotero")
    cfg.data_dir.mkdir(parents=True)
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    return cfg


def test_discovery_run_exits_2_and_writes_nothing_when_zotero_does_not_answer(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path, monkeypatch)
    before = (cfg.zotero_out_dir / "inventory.json").read_text()

    def unreachable(fetch, *a, **k):
        raise ZoteroUnreachable("connection refused")

    monkeypatch.setattr(sunday, "build_inventory", unreachable)
    code = command.discovery_main(["run"], io.StringIO())
    assert code == 2
    assert "nothing written" in capsys.readouterr().err
    assert (cfg.zotero_out_dir / "inventory.json").read_text() == before
    conn = open_store(store_path(cfg.data_dir))
    try:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_labels_sync_exits_2_when_zotero_does_not_answer(tmp_path, monkeypatch, capsys):
    _cfg(tmp_path, monkeypatch)

    def unreachable(fetch, *a, **k):
        raise ZoteroUnreachable("connection refused")

    monkeypatch.setattr(sunday, "build_inventory", unreachable)
    assert command.discovery_main(["labels", "sync"], io.StringIO()) == 2
    assert "nothing written" in capsys.readouterr().err
