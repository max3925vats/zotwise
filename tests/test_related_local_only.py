"""Loading an embedding model only from the Hugging Face cache: nothing is downloaded, and a model that is not
cached (or only partly) is a NotCached error, so an offline reader can skip it and say so."""

from pathlib import Path

import pytest

from zotwise.related import embeddings
from zotwise.related.embeddings import BGE_BASE, NotCached


def _fake_hub(monkeypatch, folder: Path, cached: bool):
    import huggingface_hub
    from huggingface_hub.errors import LocalEntryNotFoundError
    calls = []

    def snapshot_download(repo, revision, allow_patterns, local_files_only=False, token=None):
        calls.append(local_files_only)
        if not local_files_only:
            raise AssertionError("a cache-only load tried to download")
        if not cached:
            raise LocalEntryNotFoundError("not in the cache")
        return str(folder)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    return calls


def test_cache_only_fetch_never_downloads(tmp_path, monkeypatch):
    calls = _fake_hub(monkeypatch, tmp_path, cached=False)
    with pytest.raises(NotCached, match="not in the Hugging Face cache"):
        embeddings._fetch("BAAI/bge-base-en-v1.5", BGE_BASE.revision, BGE_BASE.files, None, local_only=True)
    assert calls == [True]


def test_cache_only_fetch_refuses_an_incomplete_snapshot(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text("{}")
    calls = _fake_hub(monkeypatch, tmp_path, cached=True)
    with pytest.raises(NotCached, match="incomplete"):
        embeddings._fetch("BAAI/bge-base-en-v1.5", BGE_BASE.revision, BGE_BASE.files, None, local_only=True)
    assert calls == [True]


def test_cache_only_fetch_returns_a_complete_snapshot(tmp_path, monkeypatch):
    for name in BGE_BASE.files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    calls = _fake_hub(monkeypatch, tmp_path, cached=True)
    assert embeddings._fetch("BAAI/bge-base-en-v1.5", BGE_BASE.revision, BGE_BASE.files, None,
                             local_only=True) == (tmp_path, True)
    assert calls == [True]
