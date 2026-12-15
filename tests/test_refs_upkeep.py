"""Reference upkeep in every ingest, the shared lock, and the retraction flag.
Fakes only: no test here touches the network."""

import io
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from zotwise import cli
from zotwise.config import Config
from zotwise.ingest import command
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs import command as refs_command
from zotwise.refs.command import format_status
from zotwise.refs.run import Clients, plan, resolve, status

from conftest import zotero_item
from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

T0 = datetime(2026, 10, 14, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    return tmp_path, z, config(tmp_path)


def _ingest(cfg, z, oa, fake=None, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=fake or FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), oa))
    return code, out.getvalue()


# The references step on every run.

def test_empty_queue_ingest_still_runs_6b_and_the_render_check(env, verbose):
    tmp, z, cfg = env
    # A book is never queued, so this run extracts nothing; its DOI still gets an OpenAlex list.
    z.item("KBOOK", item_type="book", doi="10.1/book")
    oa = FakeOpenAlex({"10.1/book": ("WB", [])})
    oa.retracted = {"10.1/book"}
    fake = FakeExtractor()
    code, text = _ingest(cfg, z, oa, fake)
    assert code == 0 and fake.calls == [] and "0 queued of 0 eligible" in text
    assert [c["filter"] for c in oa.calls] == ["doi:10.1/book"]
    assert "References: OpenAlex: 1 of 1 due items fetched" in text
    assert "Render: " in text                                       # the render check ran and reported
    assert "Library papers OpenAlex marks retracted: 1\n" in text                # a count by default
    line = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert line["references"][0].startswith("OpenAlex: 1 of 1") and line["retracted"] == ["KBOOK"]
    status_out = io.StringIO()
    command._status(cfg, status_out)
    assert "Library papers OpenAlex marks retracted: 1\n  KBOOK" in status_out.getvalue()
    # Nothing due on the next empty run: the step runs, fetches nothing.
    code, text = _ingest(cfg, z, oa)
    assert len(oa.calls) == 1 and "References: OpenAlex: 0 of 0 due items fetched" in text


def test_item_older_than_180_days_is_refetched_inside_ingest(env):
    tmp, z, cfg = env
    z.item("KBOOK", item_type="book", doi="10.1/book")
    z.item("KOTHER", item_type="book", doi="10.1/other")
    oa = FakeOpenAlex({"10.1/book": ("WB", []), "10.1/other": ("WO", [])})
    _ingest(cfg, z, oa)
    cache = sqlite3.connect(cfg.refs_dir / "openalex_cache.sqlite")
    old = (datetime.now(timezone.utc) - timedelta(days=181)).isoformat()
    cache.execute("UPDATE works SET fetched_at = ? WHERE item_key = 'KBOOK'", (old,))
    cache.commit()
    cache.close()
    dry = io.StringIO()
    run_ingest(cfg, Options(dry_run=True), fetch=z, extractor=FakeExtractor(), out=dry)
    assert "OpenAlex lists due for 1 library items (180_days 1)" in dry.getvalue()
    code, text = _ingest(cfg, z, oa)
    assert code == 0 and oa.calls[-1]["filter"] == "doi:10.1/book" and len(oa.calls) == 2


# Shared lock.

def _held(cfg: Config) -> Path:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "out").mkdir(exist_ok=True)
    path = cfg.data_dir / "library.lock"
    path.write_text("pid 1 ingest run X\n")
    return path


def test_refs_resolve_exits_with_the_lock_message_while_held(env, monkeypatch, capsys):
    tmp, z, cfg = env
    lock_path = _held(cfg)
    (cfg.data_dir / "zotero").mkdir()
    (cfg.data_dir / "zotero" / "inventory.json").write_text(json.dumps({"items": []}))
    monkeypatch.setattr(refs_command, "load_config", lambda: cfg)

    def no_network(c):
        raise AssertionError("resolve reached the network while the lock was held")
    monkeypatch.setattr(refs_command, "make_clients", no_network)
    out = io.StringIO()
    assert refs_command.refs_main(["resolve"], out=out) == 5
    assert "another zotwise run" in capsys.readouterr().err and lock_path.exists()
    out = io.StringIO()
    assert refs_command.refs_main(["status"], out=out) == 0          # status takes no lock


def test_corpus_render_exits_with_the_lock_message_comparison_render_does_not(env, monkeypatch, caplog):
    tmp, z, cfg = env
    lock_path = _held(cfg)
    (cfg.data_dir / "out" / "0.6.0").mkdir()
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    ran = []
    monkeypatch.setattr(cli, "_passes", lambda args, *rest: ran.append(args.target) or 0)
    with caplog.at_level(logging.ERROR):
        assert cli.main(["all"]) == 5
    assert "another zotwise run" in caplog.text and ran == [] and lock_path.exists()
    # A version alone would overwrite the real vault and index: refused before anything runs.
    assert cli.main(["all", "0.6.0"]) == 2 and ran == []
    compare = ["--vault", str(tmp / "compare"), "--index-dir", str(tmp / "compare" / ".index")]
    assert cli.main(["all", "0.6.0", *compare]) == 0 and ran == ["0.6.0"]
    lock_path.unlink()
    assert cli.main(["all"]) == 0 and ran == ["0.6.0", None] and not lock_path.exists()


# Retraction flag.

def _item(key: str, doi: str) -> dict:
    return zotero_item(key, f"{key} title", [("A.", "Author")], 2010, doi=doi, version=1)


@pytest.fixture()
def refs_cfg(tmp_path: Path) -> Config:
    return Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")


def test_retracted_item_shows_in_refs_status(refs_cfg, verbose):
    items = [_item("A", "10.1/a"), _item("B", "10.1/b"), _item("C", "10.1/c")]
    oa = FakeOpenAlex({"10.1/a": ("WA", []), "10.1/b": ("WB", [])})       # C unknown to OpenAlex
    oa.retracted = {"10.1/a"}
    resolve(refs_cfg, items, [], Clients(FakeCrossref(), oa), now=T0)
    s = status(refs_cfg, items, [])
    assert s["retracted"] == [{"item_key": "A", "title": "A title"}] and s["coverage"]["flag_known"] == 2
    text = format_status(s)
    assert "Retraction flag known for 2 of 2 items OpenAlex knows" in text
    assert text.endswith("Library papers OpenAlex marks retracted: 1\n  A  A title")
    # A paper that has left the library is not listed, though its cache row stays.
    assert status(refs_cfg, items[1:], [])["retracted"] == []


def test_cached_item_without_the_flag_counts_as_due_once(refs_cfg):
    refs_cfg.refs_dir.mkdir(parents=True)
    old = sqlite3.connect(refs_cfg.refs_dir / "openalex_cache.sqlite")
    old.execute("CREATE TABLE works (item_key TEXT PRIMARY KEY, doi TEXT, work_id TEXT, referenced_works TEXT, "
                "has_list INTEGER, zotero_version INTEGER, fetched_at TEXT)")
    # A known work and a DOI OpenAlex does not know, both fetched before the flag existed.
    old.executemany("INSERT INTO works VALUES (?, ?, ?, '[]', 0, 1, ?)",
                    [("A", "10.1/a", "WA", T0.isoformat()), ("Z", "10.1/z", None, T0.isoformat())])
    old.commit()
    old.close()
    items = [_item("A", "10.1/a"), _item("Z", "10.1/z")]
    later = T0 + timedelta(days=1)
    p = plan(refs_cfg, items, [], now=later)                            # read-only, old schema
    assert p["openalex_due"] == 1 and p["openalex_reasons"] == {"no_retraction_flag": 1}
    assert status(refs_cfg, items, [])["retracted"] == []               # nothing known yet, no error
    oa = FakeOpenAlex({"10.1/a": ("WA", [])})
    resolve(refs_cfg, items, [], Clients(FakeCrossref(), oa), now=later)
    assert [c["filter"] for c in oa.calls] == ["doi:10.1/a"]
    resolve(refs_cfg, items, [], Clients(FakeCrossref(), oa), now=later)
    assert len(oa.calls) == 1 and status(refs_cfg, items, [])["coverage"]["flag_known"] == 1


def test_flag_known_counts_only_items_that_still_have_a_doi(refs_cfg):
    items = [_item("A", "10.1/a"), _item("B", "10.1/b")]
    resolve(refs_cfg, items, [], Clients(FakeCrossref(), FakeOpenAlex({"10.1/a": ("WA", []), "10.1/b": ("WB", [])})),
            now=T0)
    # B lost its DOI in Zotero since; its cache row still holds a flag, but the denominator no longer has it.
    no_doi = {**items[1], "doi": None}
    s = status(refs_cfg, [items[0], no_doi], [])
    assert s["coverage"]["flag_known"] == 1
    c = s["coverage"]
    assert c["flag_known"] <= c["with_list"] + c["without_list"] - c["not_in_openalex"]
