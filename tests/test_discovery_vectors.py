"""Library vectors from title and abstract, and title only."""

import dataclasses
import sqlite3

import pytest

from zotwise.config import Config
from zotwise.discovery import vectors as vec
from zotwise.discovery.store import open_store, store_path
from zotwise.related.embeddings import BGE_BASE, SPECTER2

from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory

ITEMS = [
    {"item_key": "AAAA0001", "title": "Protein A capture", "abstract": "We capture antibodies.", "doi": "10.1/A"},
    {"item_key": "BBBB0002", "title": "Depth filtration", "abstract": None, "doi": "https://doi.org/10.1/B"},
    {"item_key": "CCCC0003", "title": "Viral clearance", "abstract": ""},
    {"item_key": "DDDD0004", "title": "", "abstract": "no title, skipped"},
]


def _cfg(tmp_path) -> Config:
    return Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", embedding_model=FAKE_MODEL,
                  embedding_revision=FAKE_REVISION)


def _stored_abstracts(cfg: Config, abstracts: dict) -> None:
    """What `discovery library-abstracts` leaves in the candidates store: DOI -> abstract or None."""
    conn = open_store(store_path(cfg.data_dir))
    conn.executemany("INSERT INTO library_abstracts (doi, abstract, fetched_at) VALUES (?, ?, 't')",
                     list(abstracts.items()))
    conn.commit()
    conn.close()


def test_inverted_index_rebuilds_in_word_order():
    inverted = {"capture": [2], "We": [0], "antibodies": [3, 5], "can": [1], "and": [4]}
    assert vec.rebuild_abstract(inverted) == "We can capture antibodies and antibodies"
    assert vec.rebuild_abstract({}) is None and vec.rebuild_abstract(None) is None


def test_texts_for_zotero_abstract_openalex_abstract_and_none(tmp_path):
    cfg = _cfg(tmp_path)
    _stored_abstracts(cfg, {"10.1/b": "Depth filters", "10.1/a": "ignored", "10.1/c": None})
    texts = {t.item_key: t for t in vec.library_texts(cfg, ITEMS)}
    assert set(texts) == {"AAAA0001", "BBBB0002", "CCCC0003"}
    a, b, c = texts["AAAA0001"], texts["BBBB0002"], texts["CCCC0003"]
    # Zotero's abstract wins over OpenAlex's.
    assert (a.title_abstract, a.abstract_source) == ("Protein A capture[SEP]We capture antibodies.", "zotero")
    assert (b.title_abstract, b.abstract_source) == ("Depth filtration[SEP]Depth filters", "openalex")
    assert (c.title_abstract, c.abstract_source) == (None, None)
    assert [t.title_only for t in (a, b, c)] == ["Protein A capture", "Depth filtration", "Viral clearance"]


def test_no_store_or_an_old_store_gives_no_abstracts(tmp_path):
    cfg = _cfg(tmp_path)
    assert vec.openalex_abstracts(cfg.data_dir, ITEMS) == {}
    assert not store_path(cfg.data_dir).exists()     # read-only: nothing created
    store_path(cfg.data_dir).parent.mkdir(parents=True)
    sqlite3.connect(store_path(cfg.data_dir)).close()  # a store from before library_abstracts existed
    assert vec.openalex_abstracts(cfg.data_dir, ITEMS) == {}


def test_separator_comes_from_the_model():
    assert vec.separator_for(SPECTER2.model) == vec.separator_for(BGE_BASE.model) == "[SEP]"
    assert vec.paper_texts([ITEMS[0]], {}, "</s>")[0].title_abstract == "Protein A capture</s>We capture antibodies."


def test_embed_library_caches_both_kinds_then_matrices_read_them(tmp_path):
    cfg = _cfg(tmp_path)
    factory = FakeFactory()
    stats = vec.embed_library(cfg, ITEMS, factory)
    assert stats.embedded == 4 and len(factory.loads) == 1        # 3 title-only, 1 title-abstract
    assert sorted(factory.embedder.calls) == sorted(["Protein A capture", "Depth filtration", "Viral clearance",
                                                     "Protein A capture[SEP]We capture antibodies."])
    again = vec.embed_library(cfg, ITEMS, factory)
    assert again.embedded == 0 and len(factory.loads) == 1        # all cached: nothing loaded
    lib = vec.library_matrices(cfg, ITEMS)
    assert lib.title_abstract_keys == ["AAAA0001"] and lib.title_abstract.shape == (1, 26)
    assert lib.title_only_keys == ["AAAA0001", "BBBB0002", "CCCC0003"] and lib.title_only.shape == (3, 26)
    counts = vec.vector_counts(cfg, vec.library_texts(cfg, ITEMS))
    assert counts == {"title_abstract": 1, "title_only": 3}


def test_embed_library_refuses_a_tokenizer_with_another_separator(tmp_path):
    factory = FakeFactory()
    factory.embedder.separator = "</s>"
    with pytest.raises(ValueError, match="separator"):
        vec.embed_library(_cfg(tmp_path), ITEMS, factory)


def test_no_model_configured(tmp_path):
    cfg = dataclasses.replace(_cfg(tmp_path), embedding_model=None)
    assert vec.vector_counts(cfg, []) is None and vec.library_matrices(cfg, ITEMS).title_only_keys == []
    with pytest.raises(ValueError):
        vec.embed_library(cfg, ITEMS, FakeFactory())
