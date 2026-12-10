"""Tables of <data_dir>/corpus.sqlite.

A schema change is a code change, a SCHEMA_VERSION bump and one rebuild; there are no migrations,
since the file is always rebuilt from scratch.
"""

from typing import Dict, Tuple

SCHEMA_VERSION = "5"

PROSE_FIELDS: Tuple[str, ...] = (
    "core_finding", "background_motivation", "novelty", "methods_summary", "experimental_conditions",
    "comparison_to_prior", "actionable_insights", "what_would_falsify",
)
LIST_FIELDS: Tuple[str, ...] = ("materials_systems", "assumptions", "limitations", "open_questions")

_PROSE_COLS = ",\n    ".join(f"{f} TEXT, {f}_conf TEXT" for f in PROSE_FIELDS)

# Column lists per table, in insert order. `where` is quoted in SQL: it is a keyword.
COLUMNS: Dict[str, Tuple[str, ...]] = {
    "papers": ("item_key", "note_path", "skill_version", "model", "extracted_at", "title", "year", "venue", "doi",
               "item_type", "study_type", "study_type_secondary", "scale", "overall_confidence", "flag_for_review",
               *(c for f in PROSE_FIELDS for c in (f, f"{f}_conf"))),
    "authors": ("item_key", "position", "last_name", "first_name"),
    "concepts": ("concept_key", "canonical", "kinds", "papers", "hub_path"),
    "paper_concepts": ("item_key", "concept_key", "category", "name", "used_as"),
    "results": ("item_key", "position", "claim", "value", "units", "conditions", "evidence_location",
                "evidence_quote", "check"),
    "parameters": ("item_key", "position", "name", "value", "units", "note", "check"),
    "equations": ("item_key", "position", "label", "expression", "defines", "symbols", "evidence_location",
                  "expression_source", "expression_confidence"),
    "exhibits": ("item_key", "position", "kind", "label", "shows", "finding", "evidence_location"),
    "list_items": ("item_key", "field", "position", "text", "conf"),
    "key_citations": ("item_key", "position", "ref_marker", "reference_string", "ref_hash", "relation",
                      "citing_sentence", "context", "doi", "cited_key"),
    "citations": ("citing_key", "cited_key", "doi", "in_openalex", "key_citation", "ref_markers", "ref_hashes",
                  "relations"),
    "issues": ("item_key", "kind", "what", "where", "reason", "ruled_out"),
    "related": ("item_key", "neighbour_key", "rank", "similarity", "shared_refs", "coupling", "shared_concepts",
                "signals"),
    "concept_links": ("from_key", "to_key", "type", "decided_by", "confidence"),
    "concept_cooccurrence": ("key_a", "key_b", "shared"),
    "fts": ("item_key", "field", "text"),
    # The stored summary text of every concept whose hub renders it.
    "concept_summaries": ("concept_key", "in_library", "roles", "development", "agreements", "cited", "papers",
                          "summary_written_at", "explainer", "explainer_kind", "explainer_written_at"),
    "concept_fts": ("concept_key", "part", "text"),
}
# Tables whose item_key must join to a papers row (a build check). `citations` is a copy of the
# state table and holds citing items outside the corpus; `related` neighbours may be unextracted,
# but the paper a list belongs to is always extracted.
CHILD_TABLES: Tuple[str, ...] = ("authors", "paper_concepts", "results", "parameters", "equations", "exhibits",
                                 "list_items", "key_citations", "issues", "related", "fts")

DDL = f"""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE papers (
    item_key TEXT PRIMARY KEY,
    note_path TEXT,               -- vault-relative
    skill_version TEXT,
    model TEXT,
    extracted_at TEXT,
    title TEXT, year INTEGER, venue TEXT, doi TEXT, item_type TEXT,   -- Zotero first, JSON second
    study_type TEXT, study_type_secondary TEXT, scale TEXT,
    overall_confidence TEXT, flag_for_review INTEGER,
    {_PROSE_COLS}
);
CREATE TABLE authors (item_key TEXT, position INTEGER, last_name TEXT, first_name TEXT);
CREATE TABLE concepts (
    concept_key TEXT PRIMARY KEY, -- hub identity, after merges
    canonical TEXT,
    kinds TEXT,                   -- JSON list of buckets
    papers INTEGER,
    hub_path TEXT                 -- vault-relative
);
CREATE TABLE paper_concepts (item_key TEXT, concept_key TEXT, category TEXT, name TEXT, used_as TEXT);
-- check (schema 5): the row's outcome in data/checks.sqlite, NULL when not checked.
CREATE TABLE results (item_key TEXT, position INTEGER, claim TEXT, value TEXT, units TEXT, conditions TEXT,
                      evidence_location TEXT, evidence_quote TEXT, "check" TEXT);
CREATE TABLE parameters (item_key TEXT, position INTEGER, name TEXT, value TEXT, units TEXT, note TEXT,
                         "check" TEXT);
CREATE TABLE equations (item_key TEXT, position INTEGER, label TEXT, expression TEXT, defines TEXT,
                        symbols TEXT, evidence_location TEXT, expression_source TEXT, expression_confidence TEXT);
CREATE TABLE exhibits (item_key TEXT, position INTEGER, kind TEXT, label TEXT, shows TEXT, finding TEXT,
                       evidence_location TEXT);
CREATE TABLE list_items (item_key TEXT, field TEXT, position INTEGER, text TEXT, conf TEXT);
CREATE TABLE key_citations (item_key TEXT, position INTEGER, ref_marker TEXT, reference_string TEXT,
                            ref_hash TEXT, relation TEXT, citing_sentence TEXT, context TEXT,
                            doi TEXT, cited_key TEXT);
CREATE TABLE citations (citing_key TEXT, cited_key TEXT, doi TEXT, in_openalex INTEGER, key_citation INTEGER,
                        ref_markers TEXT, ref_hashes TEXT, relations TEXT);
CREATE TABLE issues (item_key TEXT, kind TEXT, what TEXT, "where" TEXT, reason TEXT, ruled_out TEXT);
CREATE TABLE related (
    item_key TEXT, neighbour_key TEXT, rank INTEGER,
    similarity REAL, shared_refs INTEGER, coupling REAL,
    shared_concepts TEXT,         -- JSON list of concept keys
    signals TEXT                  -- JSON list: content, coupling
);
CREATE TABLE concept_links (
    from_key TEXT, to_key TEXT,   -- concept keys after merges
    type TEXT,                    -- broader (to is broader than from) or related (one row each way)
    decided_by TEXT, confidence TEXT
);
CREATE TABLE concept_cooccurrence (
    key_a TEXT, key_b TEXT,       -- each pair once, key_a < key_b
    shared INTEGER                -- papers carrying both
);
CREATE VIRTUAL TABLE fts USING fts5(item_key UNINDEXED, field UNINDEXED, text,
                                    tokenize = 'unicode61 remove_diacritics 2');
CREATE TABLE concept_summaries (
    concept_key TEXT PRIMARY KEY, -- concepts.concept_key
    in_library TEXT, roles TEXT,  -- roles: one "- " bullet per line; citations as written, [@KEY]
    development TEXT, agreements TEXT,
    cited TEXT,                   -- JSON list of item keys
    papers INTEGER,               -- the concept's paper count now
    summary_written_at TEXT,
    explainer TEXT,               -- general knowledge, not from the papers: keep that label when quoting it
    explainer_kind TEXT,          -- long, short or not_general
    explainer_written_at TEXT
);
-- Summaries and explainers for full-text search, one row per concept and part (summary or explainer).
CREATE VIRTUAL TABLE concept_fts USING fts5(concept_key UNINDEXED, part UNINDEXED, text,
                                            tokenize = 'unicode61 remove_diacritics 2');
""" + "".join(f"CREATE INDEX {t}_item ON {t} (item_key);\n" for t in CHILD_TABLES if t != "fts")
