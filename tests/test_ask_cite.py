"""Every result naming a library paper carries a `cite` string built by code."""

import sqlite3

import pytest

from ask_fakes import A, B, C, U, build
from zotwise.ask import library
from zotwise.ask.common import cite, cites
from zotwise.ask.query import run_sql
from zotwise.ask.server import _header

VAULT = "vault=Test%27s%20Vault"


@pytest.fixture
def cfg(tmp_path):
    return build(tmp_path)


def _link(key: str) -> str:
    return f"obsidian://open?{VAULT}&file=Literature%2FExtractions%2FPaper%20{key}"


def test_cite_encodes_the_apostrophe_and_a_subfolder(cfg):
    out = cite(cfg.vault_root, "Smith 2019", "Literature/Extractions/Sub folder/Smith et al. - 2019.md")
    assert out == (f"[Smith 2019](obsidian://open?{VAULT}"
                   "&file=Literature%2FExtractions%2FSub%20folder%2FSmith%20et%20al.%20-%202019)")


def test_cite_keeps_brackets_out_of_the_link_text(cfg):
    assert cite(cfg.vault_root, "O[Neil] 2001", "N.md").startswith("[O(Neil) 2001](")


def test_cites_label_is_first_author_and_year_unknown_without_authors(cfg):
    with sqlite3.connect(cfg.corpus_db_path) as conn:
        conn.row_factory = sqlite3.Row
        out = cites(conn, cfg.vault_root, [A, B, C, U])
    assert out == {A: f"[Smith 2019]({_link(A)})", B: f"[Unknown 2015]({_link(B)})", C: f"[Lee 2021]({_link(C)})"}


def test_same_label_stays_distinct_by_url(cfg):
    with sqlite3.connect(cfg.corpus_db_path) as conn:
        conn.execute("INSERT INTO papers (item_key, note_path, year) VALUES "
                     "('DDDD4444', 'Literature/Extractions/Smith - 2019 - Other.md', 2019)")
        conn.execute("INSERT INTO authors VALUES ('DDDD4444', 1, 'Smith', NULL)")
        conn.row_factory = sqlite3.Row
        out = cites(conn, cfg.vault_root, [A, "DDDD4444"])
    assert out[A].startswith("[Smith 2019](") and out["DDDD4444"].startswith("[Smith 2019](")
    assert out[A] != out["DDDD4444"]


def test_paper_carries_cite_and_the_text_output_shows_it(cfg):
    out = library.paper(cfg, A)
    assert out["cite"] == f"[Smith 2019]({_link(A)})"
    assert f"cite: [Smith 2019]({_link(A)})" in _header(out).split("\n\n")[0]


def test_concept_lists_each_paper_with_its_cite(cfg):
    out = library.concept(cfg, "Capto MMC")
    assert out["paper_cites"] == [{"item_key": B, "cite": f"[Unknown 2015]({_link(B)})"},
                                  {"item_key": A, "cite": f"[Smith 2019]({_link(A)})"}]
    head = _header(out).split("\n\n")[0]
    assert f"- {B}: [Unknown 2015]({_link(B)})" in head and f"- {A}: [Smith 2019]({_link(A)})" in head


def test_search_paper_hits_carry_cite(cfg):
    hits = library.search(cfg, "hydrophobic", "all")["hits"]
    assert [h["cite"] for h in hits if h["kind"] == "paper"] == [f"[Unknown 2015]({_link(B)})"]
    assert all("cite" not in h for h in hits if h["kind"] == "concept")


def test_related_and_lineage_carry_cite_and_none_for_unextracted(cfg):
    rel = {r["item_key"]: r["cite"] for r in library.related(cfg, A)["related"]}
    assert rel == {C: f"[Lee 2021]({_link(C)})", U: None}
    cites_ = library.citing_lineage(cfg, A, "cites")["papers"]
    assert [p["cite"] for p in cites_] == [f"[Unknown 2015]({_link(B)})"]
    cited_by = library.citing_lineage(cfg, A, "cited_by")["papers"]
    assert [p["cite"] for p in cited_by] == [f"[Lee 2021]({_link(C)})"]


def test_sql_with_item_key_gains_a_cite_column(cfg):
    out = run_sql(cfg, "SELECT item_key, year FROM papers ORDER BY year")
    assert out["columns"] == ["item_key", "year", "cite"]
    assert out["rows"] == [[B, 2015, f"[Unknown 2015]({_link(B)})"], [A, 2019, f"[Smith 2019]({_link(A)})"],
                           [C, 2021, f"[Lee 2021]({_link(C)})"]]


def test_sql_without_item_key_has_no_cite_column(cfg):
    out = run_sql(cfg, "SELECT title, year FROM papers ORDER BY year")
    assert out["columns"] == ["title", "year"] and all(len(r) == 2 for r in out["rows"])
