"""What a session may not change: one protected list for every
session type. Logs and caches may change while a session runs; the protected paths may not; hidden files
are ignored."""

from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.consolidate import session as consolidate_session
from zotwise.ingest.protected import CHANGED, changes, protected_paths, protected_state
from zotwise.summaries import session as summaries_session


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    vault, data = tmp_path / "vault", tmp_path / "data"
    for d in ("Literature/Extractions", "Literature/Connections/Concepts", "Literature/Answers"):
        (vault / d).mkdir(parents=True)
    (data / "out" / "0.5.2").mkdir(parents=True)
    return Config(vault_root=vault, data_dir=data)


# Every protected path, as a file a stray write would create or rewrite.
PROTECTED = ["out/0.5.2/STRAY.json", "out/_invalid/x.json", "index/concepts.yaml", "zotero/inventory.json",
             "state.sqlite", "corpus.sqlite", "summaries.sqlite", "concepts_merges.yaml", "merges_review.yaml",
             "merges_rejected.yaml", "merges_reverted.yaml", "run_log.jsonl", "pdf_manifest.json"]
VAULT = ["Literature/Extractions/Note.md", "Literature/Connections/Concepts/Hub.md",
         "Literature/Connections/Concepts/Sparse/Hub.md", "Literature/Connections/Concepts/_orphaned/Old.md",
         "Literature/Answers/2026-10-23 Q.md"]
# What other zotwise processes write under data/ while a session runs (the ask server, caches, experiments).
ALLOWED = ["logs/ask/2026-10-23.log", "refs/openalex_works.sqlite", "embeddings/embeddings.sqlite",
           "experiments/e1/manifest.jsonl", "tmp/other/x", "logs/runs/r.log", "corpus.sqlite-wal"]


def _write(root: Path, rel: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")


@pytest.mark.parametrize("rel", PROTECTED)
def test_a_write_to_each_protected_data_path_is_seen(cfg, rel):
    paths = protected_paths(cfg)
    before = protected_state(paths)
    _write(cfg.data_dir, rel)
    assert changes(before, protected_state(paths))


@pytest.mark.parametrize("rel", VAULT)
def test_a_write_to_each_vault_folder_is_seen(cfg, rel):
    paths = protected_paths(cfg)
    before = protected_state(paths)
    _write(cfg.vault_root, rel)
    assert changes(before, protected_state(paths))


def test_a_rewrite_and_a_removal_are_seen(cfg):
    _write(cfg.data_dir, "state.sqlite")
    _write(cfg.data_dir, "index/concepts.yaml")
    paths = protected_paths(cfg)
    before = protected_state(paths)
    (cfg.data_dir / "state.sqlite").write_text("longer")
    (cfg.data_dir / "index" / "concepts.yaml").unlink()
    assert changes(before, protected_state(paths)) == ["index/concepts.yaml", "state.sqlite"]


def test_logs_caches_and_other_data_writes_pass(cfg):
    paths = protected_paths(cfg)
    before = protected_state(paths)
    for rel in ALLOWED:
        _write(cfg.data_dir, rel)
    assert changes(before, protected_state(paths)) == []


def test_hidden_files_are_still_ignored(cfg):
    paths = protected_paths(cfg)
    before = protected_state(paths)
    for rel in ("out/.DS_Store", "out/0.5.2/.DS_Store", "out/.hidden/x.json", "index/.DS_Store"):
        _write(cfg.data_dir, rel)
    _write(cfg.vault_root, "Literature/Connections/Concepts/.DS_Store")
    assert changes(before, protected_state(paths)) == []


def _session(module, cfg: Config, tmp_path: Path, write: str):
    """One consolidate or summaries session whose fake writes `write` under data/ mid-session."""
    inputs, skill = tmp_path / "in", tmp_path / "skill"
    inputs.mkdir(exist_ok=True)
    skill.mkdir(exist_ok=True)
    (skill / "SKILL.md").write_text("x")

    def fake(argv, cwd, log):
        log.write_text("")
        _write(cfg.data_dir, write)
        return 0
    return module.run_session(inputs, cfg.data_dir / "tmp" / "s", cfg.data_dir / "logs" / "s.log",
                              protected_paths(cfg), "claude-opus-5-5", "high", fake, skill)


@pytest.mark.parametrize("module", [consolidate_session, summaries_session])
def test_the_ask_servers_log_and_cache_do_not_fail_a_session(cfg, tmp_path, module):
    # A real stop: the ask server wrote its call log and title cache during a summaries session.
    for rel in ("logs/ask/2026-10-23.log", "refs/openalex_works.sqlite"):
        res = _session(module, cfg, tmp_path, rel)
        assert not (res.reason or "").startswith(CHANGED)


@pytest.mark.parametrize("module", [consolidate_session, summaries_session])
def test_a_protected_write_fails_a_session(cfg, tmp_path, module):
    res = _session(module, cfg, tmp_path, "summaries.sqlite")
    assert res.outcome == module.FAILED and res.reason == f"{CHANGED}: summaries.sqlite"
