"""`discovery run --dry-run`: a check that writes nothing, against fake services."""

import hashlib
import io
from pathlib import Path

import pytest

from zotwise.discovery import command
from zotwise.discovery.check import Probes
from zotwise.discovery.store import Candidate, open_store, store_path, upsert

from test_discovery_run import LIBRARY, _setup
from test_discovery_store import T0
from discovery_fakes import FakeWeb

ITEMS = [dict(i, item_type="journalArticle", date_added="2026-12-01T00:00:00Z") for i in LIBRARY]


class Answers:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.calls = fail, []

    def get(self, url, params):
        self.calls.append(url)
        if self.fail:
            raise OSError("down")
        return {}


def _tree(root: Path) -> dict:
    """Every file under root with its hash: the check must leave all of them as they were, and add none. SQLite's
    own -wal and -shm files are left out: a read-only open of a WAL store makes them, with no data in them."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and not p.name.endswith(("-wal", "-shm"))}


def _check(tmp_path, monkeypatch, probes, items=ITEMS, store=True):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb({}), items)
    if store:
        conn = open_store(store_path(cfg.data_dir))
        upsert(conn, Candidate("A paper", doi="10.1/a", authors=({"family": "Lee"},)), "journal", "1", "r", T0)
        conn.close()
    monkeypatch.setattr(command, "check_probes", lambda c: probes)
    before = _tree(tmp_path)
    out = io.StringIO()
    code = command.discovery_main(["run", "--dry-run", "--feeds", "journal,author,europepmc"], out)
    assert _tree(tmp_path) == before          # store, Zotero snapshot, notes, logs: nothing written
    return code, out.getvalue()


def _probes(fail=False, zotero=True):
    return Probes(Answers(fail), Answers(), Answers(), Answers(), keychain=lambda a: True, zotero_up=lambda: zotero)


def test_a_passing_check_writes_nothing_and_says_what_a_run_would_do(tmp_path, monkeypatch):
    code, text = _check(tmp_path, monkeypatch, _probes())
    assert code == 0, text
    assert "ok    crossref: answers (feeds journal)" in text
    assert "ok    store: schema" in text and "A real run would:" in text
    assert "seeds: 6 journal articles with a DOI" in text and "held out of weekly triage: 0" in text
    assert text.rstrip().endswith("Check passed")


def test_a_service_that_does_not_answer_fails_the_check(tmp_path, monkeypatch):
    code, text = _check(tmp_path, monkeypatch, _probes(fail=True))
    assert code == 1 and "FAIL  crossref: did not answer" in text and "Check failed: crossref" in text


def test_zotero_closed_fails_it(tmp_path, monkeypatch):
    code, text = _check(tmp_path, monkeypatch, _probes(zotero=False))
    assert code == 1 and "FAIL  zotero" in text


def test_a_store_the_next_run_would_upgrade_is_said_and_the_check_stops(tmp_path, monkeypatch):
    def old_store(cfg_path):
        import sqlite3
        conn = sqlite3.connect(cfg_path)
        conn.execute("PRAGMA user_version = 12")
        conn.commit()
        conn.close()
    cfg = _setup(tmp_path, monkeypatch, FakeWeb({}), ITEMS)
    open_store(store_path(cfg.data_dir)).close()
    old_store(store_path(cfg.data_dir))
    monkeypatch.setattr(command, "check_probes", lambda c: _probes())
    out = io.StringIO()
    code = command.discovery_main(["run", "-n"], out)
    text = out.getvalue()
    assert code == 0 and "upgrades it to" in text and "A real run would:" not in text


@pytest.mark.parametrize("extra", [["--collect-only"], ["--plan"]])
def test_dry_run_is_a_check_on_its_own(tmp_path, monkeypatch, extra):
    _setup(tmp_path, monkeypatch, FakeWeb({}), ITEMS)
    assert command.discovery_main(["run", "--dry-run", *extra], io.StringIO()) == 2
