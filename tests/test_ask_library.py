"""The ask tools `search`, `paper`, `concept`, `related`, `citing_lineage`, and the Obsidian link."""

import sqlite3

import pytest

from ask_fakes import A, B, C, U, build
from zotwise.ask import library
from zotwise.ask.common import Refusal, obsidian_link


@pytest.fixture
def cfg(tmp_path):
    return build(tmp_path)


# The Obsidian link.

def test_obsidian_link_encodes_vault_name_and_path(cfg):
    link = obsidian_link(cfg.vault_root, "Literature/Extractions/Smith et al. - 2019.md")
    assert link == ("obsidian://open?vault=Test%27s%20Vault"
                    "&file=Literature%2FExtractions%2FSmith%20et%20al.%20-%202019")


def test_obsidian_link_encodes_ampersand_and_hash(tmp_path):
    link = obsidian_link(tmp_path / "A & B", "Notes/C#1 & D.md")
    assert link == "obsidian://open?vault=A%20%26%20B&file=Notes%2FC%231%20%26%20D"


# search

def test_search_papers(cfg):
    out = library.search(cfg, "hydrophobic patch", "papers")
    assert [h["item_key"] for h in out["hits"]] == [B]
    assert out["hits"][0]["field"] == "core_finding" and "[hydrophobic]" in out["hits"][0]["snippet"]


def test_search_concepts(cfg):
    out = library.search(cfg, "hydrophobic", "concepts")
    assert out["hits"] == [{**out["hits"][0], "kind": "concept", "concept_key": "capto mmc",
                            "canonical": "Capto MMC", "field": "explainer"}]


def test_search_all_merges_both(cfg):
    kinds = {h["kind"] for h in library.search(cfg, "hydrophobic", "all")["hits"]}
    assert kinds == {"paper", "concept"}


def test_search_text_fts_cannot_parse_falls_back_to_words(cfg):
    out = library.search(cfg, 'hydrophobic "patch', "papers")
    assert [h["item_key"] for h in out["hits"]] == [B]


def test_search_caps_at_30(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.executemany("INSERT INTO fts (item_key, field, text) VALUES (?, 'limitations', 'resin resin')",
                     [(A,)] * 40)
    conn.commit()
    conn.close()
    out = library.search(cfg, "resin", "papers")
    assert out["hit_count"] == library.SEARCH_MAX_HITS and out["truncated"]


def test_search_all_gives_papers_and_concepts_each_their_own_share(cfg):
    # bm25 from two indexes is on two scales: short concept rows would win a merged cut outright.
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.executemany("INSERT INTO fts (item_key, field, text) VALUES (?, 'limitations', ?)",
                     [(A, "resin " + "filler " * 200)] * 40)
    conn.executemany("INSERT INTO concept_fts (concept_key, part, text) VALUES (?, 'explainer', 'resin resin')",
                     [("capto mmc",)] * 15)
    conn.commit()
    conn.close()
    out = library.search(cfg, "resin", "all")
    kinds = [h["kind"] for h in out["hits"]]
    assert kinds.count("paper") == library.SEARCH_SHARE_PAPERS == 20
    assert kinds.count("concept") == library.SEARCH_SHARE_CONCEPTS == 10
    assert out["truncated"] and any("20 papers and 10 concepts" in n for n in out["notes"])
    # A kind with fewer hits than its share leaves the other's share as it is.
    assert [h["kind"] for h in library.search(cfg, "hydrophobic", "all")["hits"]].count("concept") == 1


def test_search_on_a_build_without_concept_fts_says_so(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("DROP TABLE concept_fts")
    conn.commit()
    conn.close()
    out = library.search(cfg, "hydrophobic", "all")
    assert {h["kind"] for h in out["hits"]} == {"paper"} and "not in this database build" in out["notes"][0]


def test_search_on_a_build_without_fts_says_so(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("DROP TABLE fts")
    conn.commit()
    conn.close()
    out = library.search(cfg, "hydrophobic", "all")
    assert {h["kind"] for h in out["hits"]} == {"concept"}
    assert any("paper text" in n and "not in this database build" in n for n in out["notes"])


def test_search_retries_only_on_fts_query_errors(monkeypatch):
    # A fault that is not about the query text (a locked or damaged database) must surface as it is: retrying
    # with the words quoted cannot help and would only hide the cause.
    class Conn:
        calls = 0

        def execute(self, sql, params):
            Conn.calls += 1
            raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        library._match(Conn(), "SELECT 1", "hydrophobic", 5)  # type: ignore[arg-type]
    assert Conn.calls == 1


@pytest.mark.parametrize("text", ['"abc', "a AND", "foo:bar", "*a", "c++", "it's"])
def test_search_text_fts_rejects_falls_back_without_error(cfg, text):
    library.search(cfg, text, "papers")


@pytest.mark.parametrize("text, scope", [("", "all"), ("x", "everything")])
def test_search_refusals(cfg, text, scope):
    with pytest.raises(Refusal):
        library.search(cfg, text, scope)


# paper

def test_paper_returns_note_path_link_and_markdown(cfg):
    out = library.paper(cfg, A.lower())
    assert out["note_path"] == f"Literature/Extractions/Paper {A}.md"
    assert out["markdown"].startswith("---\nzotero_key: AAAA1111")
    assert out["obsidian_link"].endswith(f"&file=Literature%2FExtractions%2FPaper%20{A}")


@pytest.mark.parametrize("key, reason", [("../etc", "not a Zotero item key"), ("ZZZZ0000", "not an extracted"),
                                         (U, "not an extracted")])
def test_paper_refusals(cfg, key, reason):
    with pytest.raises(Refusal, match=reason):
        library.paper(cfg, key)


def test_paper_whose_note_path_leaves_the_vault_is_refused(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("UPDATE papers SET note_path = '../../secret.md' WHERE item_key = ?", (A,))
    conn.commit()
    conn.close()
    with pytest.raises(Refusal, match="outside the vault"):
        library.paper(cfg, A)


# concept: key, canonical, alias, a paper's own spelling, a miss

@pytest.mark.parametrize("name", ["capto mmc", "Capto MMC", "capto-MMC", "CaptoMMC", "Capto MMC resin",
                                  "Capto MMC resins"])
def test_concept_resolves_key_name_and_aliases(cfg, name):
    out = library.concept(cfg, name)
    assert out["concept_key"] == "capto mmc" and out["markdown"].startswith("---\ntype: paper-concept")
    assert out["obsidian_link"].endswith("&file=Literature%2FConnections%2FConcepts%2FCapto%20MMC")


def test_concept_falls_back_to_a_spelling_papers_used(cfg):
    (cfg.index_dir / "concepts.yaml").write_text("[]\n")    # no aliases in the index at all
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("UPDATE paper_concepts SET name = 'MMC resin from Cytiva' WHERE item_key = ?", (B,))
    conn.commit()
    conn.close()
    assert library.concept(cfg, "MMC resin from Cytiva")["concept_key"] == "capto mmc"


def test_concept_miss_and_missing_hub(cfg):
    with pytest.raises(Refusal, match="no concept named"):
        library.concept(cfg, "protein A")
    with pytest.raises(Refusal, match="not in the vault"):
        library.concept(cfg, "solvation")


def test_concept_with_no_noted_papers_reads_its_hub(cfg):
    # solvation has no paper_concepts rows: the papers list is empty, never a failed query.
    (cfg.vault_root / "Literature/Connections/Concepts/solvation.md").write_text("# solvation\n")
    out = library.concept(cfg, "solvation")
    assert out["paper_cites"] == [] and out["markdown"] == "# solvation\n"


def test_concept_whose_hub_cannot_be_read_is_a_refusal_naming_it(cfg):
    # A folder where the hub should be: an OSError other than a missing file, as an iCloud placeholder gives.
    (cfg.vault_root / "Literature/Connections/Concepts/solvation.md").mkdir()
    with pytest.raises(Refusal, match="solvation.md cannot be read: "):
        library.concept(cfg, "solvation")


# related and citing_lineage

def test_related_says_why_each_qualified(cfg):
    out = library.related(cfg, A)["related"]
    assert [r["item_key"] for r in out] == [C, U]
    assert out[0]["why"] == "content similarity 0.950; 6 shared references (coupling 0.30)"
    assert out[0]["shared_concepts"] == ["Capto MMC"] and out[0]["extracted"]
    # An unextracted neighbour takes its title and year from the Zotero snapshot.
    assert out[1]["title"] == "An unextracted neighbour" and out[1]["year"] == 2012 and not out[1]["extracted"]


def test_related_caps_at_10(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.executemany("INSERT INTO related (item_key, neighbour_key, rank, signals) VALUES (?, ?, ?, '[]')",
                     [(B, f"N{i:07d}", i) for i in range(15)])
    conn.commit()
    conn.close()
    assert len(library.related(cfg, B)["related"]) == library.RELATED_MAX


def test_lineage_both_directions(cfg):
    cites = library.citing_lineage(cfg, A, "cites")
    assert [p["item_key"] for p in cites["papers"]] == [B]   # the row with no cited key is left out
    assert cites["papers"][0]["relations"] == ["method_borrowed"] and cites["papers"][0]["key_citation"]
    cited_by = library.citing_lineage(cfg, A, "cited_by")
    assert [(p["item_key"], p["year"]) for p in cited_by["papers"]] == [(C, 2021)]


def test_lineage_caps_at_50_oldest_first(cfg):
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.executemany("INSERT INTO citations (citing_key, cited_key, in_openalex, key_citation) VALUES (?, ?, 1, 0)",
                     [(f"X{i:07d}", B) for i in range(60)])
    conn.commit()
    conn.close()
    out = library.citing_lineage(cfg, B, "cited_by")
    assert len(out["papers"]) == library.LINEAGE_MAX and out["count"] == 61 and out["truncated"]
    assert out["papers"][0]["item_key"] == A     # 2019 sorts before items with no year


def test_lineage_direction_refused(cfg):
    with pytest.raises(Refusal, match="direction"):
        library.citing_lineage(cfg, A, "sideways")
