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


def _check(tmp_path, monkeypatch, probes, items=ITEMS, store=True, feeds="journal,author,europepmc", prepare=None):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb({}), items)
    if store:
        conn = open_store(store_path(cfg.data_dir))
        upsert(conn, Candidate("A paper", doi="10.1/a", authors=({"family": "Lee"},)), "journal", "1", "r", T0)
        conn.close()
    if prepare is not None:
        prepare(cfg)
    monkeypatch.setattr(command, "check_probes", lambda c: probes)
    before = _tree(tmp_path)
    out = io.StringIO()
    code = command.discovery_main(["run", "--dry-run", "--feeds", feeds], out)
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
    # The store holds one candidate and no bar yet, so the queue cannot be told.
    assert "  due for weekly triage now: unknown; held out" in text
    assert text.rstrip().endswith("Check passed")


def test_the_check_gives_the_number_due_when_the_queue_can_be_told(tmp_path, monkeypatch):
    # A bar and four scored papers, one under it: the check counts the three the weekly triage would take, the
    # same number the queue gives.
    from zotwise.discovery.queue import due_now
    from zotwise.discovery.store import open_store_readonly
    from zotwise.discovery.triage.store import ensure_tables
    from triage_fakes import add_candidates

    def prepare(cfg):
        add_candidates(cfg, 4, below=(3,))
        conn = open_store(store_path(cfg.data_dir))
        ensure_tables(conn)
        conn.close()
        ro = open_store_readonly(store_path(cfg.data_dir))
        seen.append(due_now(cfg, ro))
        ro.close()
    seen = []
    code, text = _check(tmp_path, monkeypatch, _probes(), prepare=prepare)
    assert code == 0, text
    assert seen == [3] and "  due for weekly triage now: 3; held out" in text, text


def test_a_service_that_does_not_answer_fails_the_check(tmp_path, monkeypatch):
    code, text = _check(tmp_path, monkeypatch, _probes(fail=True))
    assert code == 1 and "FAIL  crossref: did not answer" in text and "Check failed: crossref" in text


def test_zotero_closed_fails_it(tmp_path, monkeypatch):
    code, text = _check(tmp_path, monkeypatch, _probes(zotero=False))
    assert code == 1 and "FAIL  zotero" in text


def test_zotero_is_asked_once(tmp_path, monkeypatch):
    # Zotero can open or close between two asks; one answer gives the line's mark and its words.
    asked = []
    probes = Probes(Answers(), Answers(), Answers(), Answers(), keychain=lambda a: True,
                    zotero_up=lambda: asked.append(1) or not asked[1:])
    code, text = _check(tmp_path, monkeypatch, probes)
    assert len(asked) == 1 and "ok    zotero: the local API answers" in text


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


class TextAnswers(Answers):
    """arXiv answers Atom text, so its probe reads text."""

    def get_text(self, url, params):
        self.calls.append(url)
        if self.fail:
            raise OSError("403 Forbidden")
        return "<feed/>"


def test_arxiv_and_pubmed_are_probed_for_the_findpapers_feeds(tmp_path, monkeypatch):
    arxiv, pubmed = TextAnswers(), Answers()
    probes = Probes(Answers(), Answers(), Answers(), Answers(), keychain=lambda a: True, zotero_up=lambda: True,
                    arxiv=arxiv, pubmed=pubmed)
    code, text = _check(tmp_path, monkeypatch, probes, feeds="keyword,s2_similar")
    assert code == 0, text
    assert "ok    arxiv: answers (feeds keyword)" in text
    assert "ok    pubmed: answers (feeds s2_similar)" in text
    assert arxiv.calls == ["https://export.arxiv.org/api/query"]
    assert pubmed.calls == ["https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"]


def test_a_failed_arxiv_or_pubmed_probe_is_a_warning_never_a_stop(tmp_path, monkeypatch):
    probes = Probes(Answers(), Answers(), Answers(), Answers(), keychain=lambda a: True, zotero_up=lambda: True,
                    arxiv=TextAnswers(fail=True), pubmed=Answers(fail=True))
    code, text = _check(tmp_path, monkeypatch, probes, feeds="keyword,s2_similar")
    assert code == 0, text
    assert "WARN  arxiv: did not answer (OSError: 403 Forbidden); feeds keyword" in text
    assert "WARN  pubmed: did not answer (OSError: down); feeds s2_similar" in text
    assert text.rstrip().endswith("Check passed")


def test_arxiv_and_pubmed_are_not_probed_without_their_feeds(tmp_path, monkeypatch):
    arxiv, pubmed = TextAnswers(), Answers()
    probes = Probes(Answers(), Answers(), Answers(), Answers(), keychain=lambda a: True, zotero_up=lambda: True,
                    arxiv=arxiv, pubmed=pubmed)
    code, text = _check(tmp_path, monkeypatch, probes)
    assert code == 0 and arxiv.calls == [] and pubmed.calls == []


def test_the_dry_run_help_names_every_probed_service():
    from zotwise.discovery.args import OWN_HELP
    text = OWN_HELP[("run", "dry_run")]
    for name in ("Crossref", "OpenAlex", "Europe PMC", "Semantic Scholar", "arXiv", "PubMed", "IMAP"):
        assert name in text
