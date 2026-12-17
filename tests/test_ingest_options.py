"""--model, --effort, --collection, scope_collections and the pinned
effort, end to end with the fake Zotero API and the fake extractor. No test runs claude."""

import contextlib
import dataclasses
import io
import json
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest import state as st
from zotwise.ingest.collections import CollectionError, resolve
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import MODEL_MISMATCH, OK
from zotwise.refs.run import Clients

from ingest_fakes import FakeExtractor, FakeZotero, config, only_run_logs
from refs_fakes import FakeCrossref, FakeOpenAlex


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


def _run(cfg, z, extractor=None, **opts):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                          refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _rows(cfg):
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute("SELECT * FROM extractions ORDER BY id")]


def _log(cfg):
    return [json.loads(line) for line in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]


def _keys(fake):
    return [a[2].split("item_key=")[1] for a in fake.calls]


# Effort and model.

def test_configured_effort_is_passed_and_recorded(env):
    tmp, z, cfg = env
    z.item("K1")
    cfg = dataclasses.replace(cfg, effort="high")
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake)
    assert code == 0 and fake.efforts == ["high"]
    assert _rows(cfg)[0]["effort"] == "high"
    paper, run = _log(cfg)
    assert paper["effort"] == "high" and run["effort"] == "high"
    assert "model claude-opus-5-5, effort high" in text and "for this run only" not in text
    assert "no `effort` line" not in text


def test_missing_effort_line_says_high_once(env):
    tmp, z, cfg = env
    z.item("K1")
    z.item("K2")
    cfg = dataclasses.replace(cfg, effort_missing=True)
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake)
    assert fake.efforts == ["high", "high"]
    assert text.count("config.toml has no `effort` line: using high") == 1


def test_model_and_effort_override_this_run_only(env):
    tmp, z, cfg = env
    z.item("K1")
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake, model="claude-sonnet-5-5", effort="xhigh")
    assert code == 0
    argv = fake.calls[0]
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5" and fake.efforts == ["xhigh"]
    # Judged against the requested model: Sonnet served Sonnet, so ok, not a mismatch.
    row = _rows(cfg)[0]
    assert row["outcome"] == OK and row["model_requested"] == "claude-sonnet-5-5" and row["effort"] == "xhigh"
    assert "model claude-sonnet-5-5 for this run only (config.toml: claude-opus-5-5)" in text
    assert "effort xhigh for this run only (config.toml: high)" in text
    run = _log(cfg)[-1]
    assert run["model"] == "claude-sonnet-5-5" and run["configured_model"] == "claude-opus-5-5"


def test_mismatch_judged_against_requested_model(env):
    tmp, z, cfg = env
    z.item("K1")
    _run(cfg, z, FakeExtractor({"K1": "mismatch"}), model="claude-sonnet-5-5")
    row = _rows(cfg)[0]
    assert row["outcome"] == MODEL_MISMATCH and json.loads(row["models_served"]) == ["claude-haiku-5-5"]


def test_rerun_takes_model_and_effort(env):
    tmp, z, cfg = env
    z.item("K1")
    _run(cfg, z)
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake, rerun=["K1"], limit=1, model="claude-sonnet-5-5", effort="high")
    assert code == 0 and fake.efforts == ["high"] and _rows(cfg)[-1]["model_requested"] == "claude-sonnet-5-5"


def test_dry_run_shows_effort_and_override(env):
    tmp, z, cfg = env
    z.item("K1")
    code, text = _run(cfg, z, dry_run=True, effort="medium")
    assert code == 0 and "model claude-opus-5-5, effort medium" in text
    assert "effort medium for this run only (config.toml: high)" in text and only_run_logs(cfg.data_dir)


def test_effort_column_added_to_an_old_state_database(tmp_path):
    path = tmp_path / "state.sqlite"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE extractions (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, item_key TEXT, "
                "skill_version TEXT, json_path TEXT, model_requested TEXT, models_served TEXT, model_mismatch INTEGER, "
                "sha256_zotero TEXT, sha256_read TEXT, extracted_at TEXT, outcome TEXT, reason TEXT)")
    old.execute("INSERT INTO extractions (item_key, skill_version, outcome) VALUES ('K1', '0.6.0', 'ok')")
    old.commit()
    old.close()
    conn = st.connect(path)
    assert st.verified_keys(conn, "0.6.0") == {"K1"}       # the old rows survive
    assert conn.execute("SELECT effort FROM extractions").fetchone()[0] is None


# Collections: a tree with a duplicate name.

def _tree(z):
    z.collection("CHROM", "Chromatography")
    z.collection("MMC", "Multimodal", "CHROM")
    z.collection("MMCSUB", "Capto", "MMC")
    z.collection("FILT", "Filtration")
    z.collection("FMM", "Multimodal", "FILT")


TREE = [{"key": "CHROM", "name": "Chromatography", "parent_key": None},
        {"key": "MMC", "name": "Multimodal", "parent_key": "CHROM"},
        {"key": "MMCSUB", "name": "Capto", "parent_key": "MMC"},
        {"key": "FILT", "name": "Filtration", "parent_key": None},
        {"key": "FMM", "name": "Multimodal", "parent_key": "FILT"}]


def test_collection_includes_sub_collections():
    assert resolve(["Chromatography"], TREE) == {"CHROM", "MMC", "MMCSUB"}
    assert resolve(["Capto"], TREE) == {"MMCSUB"}


def test_ambiguous_name_lists_both_paths_and_a_path_picks_one():
    with pytest.raises(CollectionError, match="Chromatography/Multimodal; Filtration/Multimodal"):
        resolve(["Multimodal"], TREE)
    assert resolve(["Chromatography/Multimodal"], TREE) == {"MMC", "MMCSUB"}
    assert resolve(["Filtration/Multimodal"], TREE) == {"FMM"}


def test_unknown_name_suggests_close_matches():
    with pytest.raises(CollectionError, match="close matches: Chromatography"):
        resolve(["Chromatografy"], TREE)


def test_a_collection_whose_own_name_holds_a_slash_can_be_chosen():
    tree = TREE + [{"key": "UFDF", "name": "UF/DF", "parent_key": "FILT"}]
    assert resolve(["UF/DF"], tree) == {"UFDF"}
    assert resolve(["Filtration/UF/DF"], tree) == {"UFDF"}
    # A name that is no collection's own is still read as a path.
    assert resolve(["Chromatography/Multimodal"], tree) == {"MMC", "MMCSUB"}


def _library(z):
    _tree(z)
    z.item("KIN", added="2025-01-01", collections=("MMCSUB",))
    z.item("KTOP", added="2024-01-01", collections=("CHROM",))
    z.item("KOUT", added="2025-06-01", collections=("FMM",))
    z.item("KNONE", added="2025-07-01")


def test_collection_option_restricts_the_queue(env):
    tmp, z, cfg = env
    _library(z)
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake, collections=["Chromatography"])
    assert code == 0 and _keys(fake) == ["KIN", "KTOP"]
    assert "--collection Chromatography: 2 items with sub-collections, 2 eligible" in text


def test_ambiguous_collection_stops_before_anything_is_written(env):
    tmp, z, cfg = env
    _library(z)
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake, collections=["Multimodal"])
    assert code == 1 and fake.calls == [] and "Chromatography/Multimodal; Filtration/Multimodal" in text
    assert not (cfg.data_dir / "zotero" / "inventory.json").exists() and not (cfg.data_dir / "state.sqlite").exists()


def test_unknown_collection_stops_with_close_matches(env):
    tmp, z, cfg = env
    _library(z)
    code, text = _run(cfg, z, collections=["Filtratoin"])
    assert code == 1 and "close matches: Filtration" in text


def test_items_intersect_with_collection(env):
    tmp, z, cfg = env
    _library(z)
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake, items=["KOUT", "KIN"], collections=["Chromatography/Multimodal"])
    assert _keys(fake) == ["KIN"] and "KOUT (outside --collection Chromatography/Multimodal)" in text


def test_scope_limits_new_extraction_and_items_ignore_it(env):
    tmp, z, cfg = env
    _library(z)
    cfg = dataclasses.replace(cfg, scope_collections=("Filtration",))
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake)
    assert _keys(fake) == ["KOUT"] and "scope_collections Filtration: 1 items with sub-collections" in text
    fake = FakeExtractor()
    code, text = _run(cfg, z, fake, items=["KTOP"])
    assert _keys(fake) == ["KTOP"]
    assert "listed with --items outside scope_collections (extracted anyway): KTOP" in text
    # The scope limits only extraction: both papers have notes.
    notes = sorted(p.name for p in (cfg.vault_root / "Literature" / "Extractions").glob("*.md"))
    assert len(notes) == 2


def test_collection_option_replaces_the_scope(env):
    tmp, z, cfg = env
    _library(z)
    cfg = dataclasses.replace(cfg, scope_collections=("Filtration",))
    fake = FakeExtractor()
    _run(cfg, z, fake, collections=["Capto"])
    assert _keys(fake) == ["KIN"]


def test_dry_run_counts_collection_items_and_eligible(env):
    tmp, z, cfg = env
    _library(z)
    z.item("KNOPDF", collections=("MMC",), pdf=None)
    code, text = _run(cfg, z, dry_run=True, collections=["Chromatography"])
    assert code == 0 and "--collection Chromatography: 3 items with sub-collections, 2 eligible" in text
    assert only_run_logs(cfg.data_dir)


def test_ingest_limit_from_config(env):
    tmp, z, cfg = env
    for k in ("K1", "K2", "K3"):
        z.item(k)
    fake = FakeExtractor()
    _run(dataclasses.replace(cfg, ingest_limit=2), z, fake)
    assert len(fake.calls) == 2


def test_item_types_and_extract_tag_from_config(env):
    tmp, z, cfg = env
    z.item("KBOOK", item_type="book")
    z.item("KTHESIS", item_type="thesis", tags=("digest",))
    fake = FakeExtractor()
    _run(dataclasses.replace(cfg, item_types=("book",), extract_tag="digest"), z, fake)
    assert sorted(_keys(fake)) == ["KBOOK", "KTHESIS"]


@pytest.mark.parametrize("argv, code", [
    (["--collection", "RPI", "--limit", "1", "--parse-only"], 0),
    (["--refused", "--model", "claude-opus-5", "--limit", "1", "--parse-only"], 0),
    (["rerun", "--older-only", "--limit", "1", "--parse-only"], 0),
    (["--check", "--limit", "1", "--parse-only"], 2),                 # the script once accepted this
    (["rerun", "KEY1", "--limit", "1", "--parse-only"], 2),           # arguments refused: 2, as everywhere
    (["status", "--parse-only"], 2),                                  # would run: not a batch command
])
def test_parse_only_checks_the_arguments_and_runs_nothing(tmp_path, monkeypatch, argv, code):
    # scripts/auto_run.sh asks zotwise whether a batch would accept its arguments.
    from zotwise.ingest import command
    cfg = config(tmp_path)
    monkeypatch.setattr(command, "load_config", lambda: cfg)

    def never(*args, **kwargs):
        raise AssertionError("--parse-only started a run")
    monkeypatch.setattr(command, "run_ingest", never)
    monkeypatch.setattr(command, "_status", never)
    assert command.ingest_main(argv, io.StringIO()) == code
    assert not cfg.data_dir.exists()


def test_a_root_collection_named_like_a_path_does_not_win_silently():
    # "Filtration/Multimodal" is both a root collection's own name and the path of a sub-collection.
    tree = TREE + [{"key": "ODD", "name": "Filtration/Multimodal", "parent_key": None}]
    with pytest.raises(CollectionError, match="ambiguous, it names 2 collections"):
        resolve(["Filtration/Multimodal"], tree)
    # The unambiguous spellings still work.
    assert resolve(["Chromatography/Multimodal"], tree) == {"MMC", "MMCSUB"}


def test_ingest_help_says_every_run_builds_the_database_again_while_a_record_is_skipped(tmp_path, monkeypatch, capsys):
    from zotwise.ingest import command
    monkeypatch.setattr(command, "load_config", lambda: config(tmp_path))
    with pytest.raises(SystemExit) as stop:
        command.ingest_main(["--help"], io.StringIO())
    assert stop.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "while the last corpus database build skipped a record, every run builds the database again" in text
    # The examples stay last, as every command's help has them.
    assert text.rstrip().split("examples:")[1].split() == ["zotwise", "ingest", "-n", "zotwise", "ingest", "-l", "5",
                                                           "-c", "Chromatography"]
