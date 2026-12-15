"""Related works and labels: incomplete downloads, profile order and cut counting, batched commits, the
adapter revision in the cache key, no stored login, `zotwise all` embeds, labels from the JSON, and
robustness to a missing table or a failed model."""

import dataclasses
import io
import json
import sqlite3
from pathlib import Path
from typing import List

import pytest

from zotwise import cli
from zotwise.db.build import build_database
from zotwise.db.command import run_status
from zotwise.related import cache, embeddings, step
from zotwise.related.compare import related_main
from zotwise.related.embeddings import BGE_BASE, SPECTER2, cache_revision
from zotwise.related.profile import profile_text
from zotwise.related.step import embed_profiles
from zotwise.render.citations import CitationContext, paper_label
from zotwise.render.passes import pass_a
from zotwise.render.related_block import load_related

from conftest import zotero_item
from ingest_fakes import config
from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeEmbedder, FakeFactory


# Profile order, concepts without used_as; cut profiles counted.

def test_profile_order_puts_background_last_and_drops_used_as():
    record = {"bib": {"title": "T"}, "core_finding": "Core.", "background_motivation": "Why.",
              "comparison_to_prior": "Better.", "concepts": {"methods": [{"name": "SEC", "used_as": "a check"}],
                                                             "topics": ["HIC"]}}
    assert profile_text("K1", record, {}) == (
        "Title: T\nConcept: SEC\nConcept: HIC\nCore finding: Core.\nRelation to prior work: Better.\n"
        "Background: Why.")


class Counting(FakeEmbedder):
    """A fake with a token limit: one token per word."""

    max_tokens = 5

    def tokens(self, text: str) -> int:
        return len(text.split())


def test_profiles_over_the_limit_are_counted(tmp_path):
    factory = FakeFactory()
    factory.embedder = Counting()
    stats = embed_profiles({"A": "one two", "B": "one two three four five six seven"}, FAKE_MODEL, FAKE_REVISION,
                           tmp_path / "e.sqlite", None, factory)
    assert stats.cut == 1 and stats.cut_tokens == 2 and "1 cut at the model's input limit" in stats.line()


# Vectors are committed in batches.

class Failing(FakeEmbedder):
    def __init__(self, fail_at: int):
        super().__init__()
        self.fail_at = fail_at

    def embed(self, text: str) -> List[float]:
        if len(self.calls) == self.fail_at:
            raise RuntimeError("model fell over")
        return super().embed(text)


def test_a_late_failure_keeps_the_vectors_already_committed(tmp_path):
    factory = FakeFactory()
    factory.embedder = Failing(fail_at=60)
    profiles = {f"K{n:03d}": f"profile number {n}" for n in range(80)}
    with pytest.raises(RuntimeError):
        embed_profiles(profiles, FAKE_MODEL, FAKE_REVISION, tmp_path / "e.sqlite", None, factory)
    conn = cache.open_cache(tmp_path / "e.sqlite")
    assert len(cache.cached_shas(conn, FAKE_MODEL, FAKE_REVISION)) == step.COMMIT_EVERY


# The adapter revision is part of the cache key.

def test_cache_revision_carries_the_adapter_revision():
    assert cache_revision(SPECTER2.model, SPECTER2.revision) == f"{SPECTER2.revision}+{SPECTER2.adapter_revision}"
    assert cache_revision(BGE_BASE.model, BGE_BASE.revision) == BGE_BASE.revision
    assert cache_revision("unknown/model", "abc") == "abc"


# An incomplete snapshot is fetched again; no stored login is ever used.

def test_incomplete_cached_snapshot_is_downloaded_again_without_a_stored_login(tmp_path, monkeypatch):
    import huggingface_hub
    folder = tmp_path / "snap"
    folder.mkdir()
    (folder / "config.json").write_text("{}")
    calls = []

    def snapshot_download(repo, revision, allow_patterns, local_files_only=False, token=None):
        calls.append({"local": local_files_only, "token": token})
        if not local_files_only:
            for name in allow_patterns:
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_text("x")
        return str(folder)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    path, cached = embeddings._fetch("BAAI/bge-base-en-v1.5", BGE_BASE.revision, BGE_BASE.files, None)
    assert path == folder and cached is False
    assert calls == [{"local": True, "token": False}, {"local": False, "token": False}]
    calls.clear()
    assert embeddings._fetch("BAAI/bge-base-en-v1.5", BGE_BASE.revision, BGE_BASE.files, "hf_x")[1] is True
    assert calls == [{"local": True, "token": "hf_x"}]


# `zotwise all` embeds missing profiles and counts papers left without a vector.

def _rec(key: str, year: int) -> dict:
    return {"source": {"path": "x.pdf", "skill_version": "0.5.2", "pages": 3},
            "bib": {"title": f"Title {key}", "authors": [f"Ann {key.title()}"], "year": year, "venue": "V", "doi": None},
            "study_type": "experimental", "core_finding": f"Found {key}.", "concepts": {"topics": ["water"]}}


def _corpus(cfg, keys) -> Path:
    out = cfg.out_dir / "0.6.0"
    out.mkdir(parents=True)
    for n, key in enumerate(keys):
        (out / f"{key}.json").write_text(json.dumps(_rec(key, 2000 + n)))
    return out


def _with_model(cfg):
    return dataclasses.replace(cfg, embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION,
                               related_min_similarity=0.5, related_min_shared_refs=2, related_min_coupling=0.1)


def test_zotwise_all_embeds_missing_profiles(tmp_path, monkeypatch):
    cfg = _with_model(config(tmp_path))
    (tmp_path / "vault").mkdir()
    _corpus(cfg, ["KAAA", "KBBB"])
    cfg.zotero_out_dir.mkdir(parents=True)
    # In Zotero with a PDF on file, so both are in the corpus.
    pdf = {"is_pdf": True, "link_mode": "imported_file", "path": "/x.pdf", "exists": True}
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps(
        {"items": [{"item_key": k, "attachments": [{**pdf, "attachment_key": f"A{k}"}]} for k in ("KAAA", "KBBB")],
         "collections": []}))
    factory = FakeFactory()
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(step, "load_embedder", factory)
    assert cli.main(["all"]) == 0
    assert len(factory.embedder.calls) == 2
    meta = dict(sqlite3.connect(cfg.corpus_db_path).execute("SELECT key, value FROM meta").fetchall())
    assert meta["papers_without_vector"] == "0"


def test_papers_left_without_a_vector_are_counted(tmp_path):
    cfg = _with_model(config(tmp_path))
    paths = sorted(_corpus(cfg, ["KAAA", "KBBB", "KCCC"]).glob("*.json"))
    pass_a(paths, cfg.index_dir, None, {})
    result = build_database(cfg, {}, paths, cfg.index_dir, None, "fp")
    assert result.ok and result.without_vector == 3 and "3 papers without a vector" in result.line()
    meta = dict(sqlite3.connect(cfg.corpus_db_path).execute("SELECT key, value FROM meta").fetchall())
    assert meta["papers_without_vector"] == "3"


# A Cited by or Related label falls back to the citing paper's JSON.

def test_label_of_an_extracted_paper_not_in_zotero_comes_from_its_json():
    ctx = CitationContext(None, {"KAAA": "Aaa - 2000"}, {}, {"KAAA": {"authors": ["Ann Aaa"], "year": 2000}})
    assert paper_label(ctx, "KAAA") == "Aaa 2000"
    snap = {"KZOT": zotero_item("KZOT", "T", [("Bo", "Zot")], 2011)}
    assert paper_label(CitationContext(None, {}, snap, {"KZOT": {"authors": ["X Json"], "year": 1}}), "KZOT") == "Zot 2011"


# A database without the related table, or with NULL lists, is read as no neighbours.

def test_load_related_tolerates_a_missing_table_and_null_columns(tmp_path):
    db = tmp_path / "corpus.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE concepts (concept_key TEXT, canonical TEXT)")
    conn.commit()
    assert load_related(db, {}, {}).rows == {}
    conn.execute("CREATE TABLE related (item_key TEXT, neighbour_key TEXT, rank INTEGER, shared_refs INTEGER, "
                 "shared_concepts TEXT, signals TEXT)")
    conn.execute("INSERT INTO related VALUES ('A', 'B', 1, NULL, NULL, NULL)")
    conn.commit()
    row = load_related(db, {}, {}).rows["A"][0]
    assert row.shared_concepts == () and row.signals == ()


# One line, not a traceback.

def test_related_compare_reports_a_failure_in_one_line(tmp_path, monkeypatch, capsys):
    cfg = config(tmp_path)
    monkeypatch.setattr("zotwise.related.compare.load_config", lambda: cfg)
    # A library to read, so the run gets as far as the model, and a model that cannot be had.
    monkeypatch.setattr("zotwise.related.compare.load_snapshot", lambda path: {})
    cfg.out_dir.mkdir(parents=True)

    def no_model(*args, **kwargs):
        raise OSError("the model could not be downloaded")
    monkeypatch.setattr("zotwise.related.compare._run_model", no_model)
    out = io.StringIO()
    assert related_main(["compare"], out) == 1
    # One line for the failure on stderr, no traceback; the run's log path last on stdout.
    lines = out.getvalue().strip().splitlines()
    assert lines[-1].startswith("Log: ") and not any("Wrote" in x for x in lines)
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "Traceback" not in err
    assert "related compare failed: OSError: the model could not be downloaded" in err


def test_db_status_reports_a_corrupt_database(tmp_path):
    cfg = config(tmp_path)
    cfg.data_dir.mkdir()
    cfg.corpus_db_path.write_bytes(b"not a database at all, just bytes" * 10)
    out = io.StringIO()
    assert run_status(cfg, out) == 1 and "unreadable" in out.getvalue()


def test_build_failure_to_open_keeps_the_previous_database(tmp_path):
    cfg = config(tmp_path)
    cfg.data_dir.mkdir()
    # The previous database: its bytes must survive the failed build untouched.
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("CREATE TABLE papers (item_key TEXT)")
    conn.commit()
    conn.close()
    before = cfg.corpus_db_path.read_bytes()
    (cfg.data_dir / "corpus.sqlite.tmp").mkdir()          # the temp path cannot be opened as a database
    result = build_database(cfg, {}, [], cfg.index_dir, None, "fp")
    assert not result.ok
    assert cfg.corpus_db_path.read_bytes() == before
