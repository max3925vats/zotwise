# Guide to corpus.sqlite

Hand-written companion to the live schema above. The database is the corpus
flattened for SQL: one row per extracted paper in `papers`, child tables keyed by `item_key`. It is rebuilt in
full on every ingest and never edited, so what it says is what the newest extraction of each paper says.

## What each table holds

- `papers`: one row per extracted paper. `item_key` is the Zotero item key and the join key for every child
  table. `note_path` is the vault-relative path of the paper note (pass it to `paper()`, or build the Obsidian
  link from it). Title, year, venue, DOI and item type come from Zotero, the extraction as fallback.
  `study_type` and `study_type_secondary` classify the work; `scale` is the length or process scale;
  `overall_confidence` is the extraction's own rating. The prose fields (`core_finding`, `background_motivation`,
  `novelty`, `methods_summary`, `experimental_conditions`, `comparison_to_prior`, `actionable_insights`,
  `what_would_falsify`) each have a `_conf` column.
- `authors`: one row per author, `position` from 1 (first author), last and first name.
- `concepts`: one row per concept hub, after merges. `concept_key` is the hub's identity, `canonical` its
  display name, `kinds` a JSON list of buckets, `papers` how many papers carry it, `hub_path` the hub note.
- `paper_concepts`: which paper carries which concept. `category` is the bucket (`methods`, `materials`,
  `targets`, `topics`); `name` is the spelling the paper used; `used_as` is a free-text phrase saying what role
  the concept plays in that paper (null for extractions before skill 0.6.0).
- `results`: claims with a value: `claim`, `value`, `units`, `conditions`, and where in the paper
  (`evidence_location`, `evidence_quote`), and `"check"`, the integrity check's outcome (below).
- `parameters`: named settings and constants (`name`, `value`, `units`, `note`), and `"check"`.
- `"check"` on `results` and `parameters` (quote the name in SQL: `check` is a keyword) is what a code check
  found on the PDF: `found` (the quote, or the value's numbers, are on the cited page), `number_mismatch` (the
  quote's words are there but a number in it is not), `not_found` (not on the pages cited, or for a parameter
  nowhere in the PDF text), `not_verifiable` (a figure, a scheme, or a page whose text code cannot read: say
  nothing either way), `no_page` (the location names no PDF page), `page_out_of_range` (the location names PDF
  pages, none of them in the PDF: say nothing either way; rows checked before this outcome existed say `no_page`
  until their paper is checked again), or null (not checked). `check` is a
  text-layer signal, not a verdict: a single `not_found` or `number_mismatch` row is right about 1 time in 10
  (most are PDF text faults: a broken layout, a lost minus or `≈`, OCR `o` for `0`). Quote the row as the
  extraction gave it; you may mention the flag ("flagged by the text check"), but never call the value wrong
  on it. Notes show no flag on rows, only the head's `Checks:` counts.
- `equations`: `label`, `expression`, what it `defines`, `symbols` (JSON).
- `exhibits`: figures, tables and schemes: `kind`, `label`, what it `shows`, its `finding`.
- `list_items`: one row per entry of `materials_systems`, `assumptions`, `limitations`, `open_questions`
  (`field` says which).
- `key_citations`: the references the extraction judged important, with `relation` (how the paper uses the
  cited work), the `citing_sentence`, and the resolved `doi` and `cited_key` (a library item key, or null when
  the cited work is not in the library).
- `citations`: every citing and cited pair inside the library, both layers: `in_openalex` (from OpenAlex
  reference lists) and `key_citation` (from a resolved key citation, with its `relations` as a JSON list). A row
  with a null `cited_key` is a key citation resolved to a DOI outside the library. `citing_key` can be an
  unextracted library item, so join it to `papers` with a LEFT JOIN when that matters.
- `issues`: problems the extraction recorded: `source_issue`, `unextractable`, `flag_reason`.
- `related`: up to 5 related papers per paper, with `similarity`, `shared_refs`, `coupling`, `shared_concepts`
  (JSON concept keys) and `signals` (JSON: `content`, `coupling`). `neighbour_key` can be unextracted.
- `concept_links`: decisions between concepts: `broader` (the `to_key` concept is broader than `from_key`) or
  `related` (stored once each way), with who decided and how confident.
- `concept_cooccurrence`: concept pairs sharing papers, `key_a < key_b`, `shared` = papers carrying both.
- `concept_summaries` (when present): the library summary of a concept (`in_library`, `roles`, `development`,
  `agreements`, `cited` item keys) and the background `explainer`. The explainer is general knowledge, not from
  the papers: keep that label whenever it is quoted. Cite a summary through the papers it cites.
- `fts` and `concept_fts`: FTS5 full-text indexes over paper text (one row per paper per field) and over
  summaries and explainers. Use `search()` for them, or `fts MATCH 'term'` in SQL.
- `meta`: schema version, build time, the corpus fingerprint, row counts.

## Rules for queries

- **Join papers by `item_key`.** Every child table carries it.
- **Concept names go through `concept_key`.** Never match `paper_concepts.name` alone: papers spell the same
  concept differently, and merges have already mapped those spellings to one key. Find the key first
  (`SELECT concept_key, canonical, papers FROM concepts WHERE canonical LIKE '%capto%'`, or `concept()`, which
  resolves aliases), then join `paper_concepts` on it.
- **Counts of rows are not comparable.** The number of `results`, `parameters` or `materials_systems` rows a
  paper has depends on the paper's form and the skill version that extracted it. Never present such a count as
  a measure of a paper, or compare papers by it. Counting papers (`COUNT(DISTINCT item_key)`) is fine.
- **Years** are integers from Zotero; a few may be null.
- Text values are as extracted; match with `LIKE` (case-insensitive for ASCII) or the FTS indexes.
- One SELECT or WITH per call, at most 200 rows and 5 seconds. Aggregate or add `LIMIT` rather than paging.

## Worked examples

Computational papers on solvation, by year:

```sql
SELECT p.year, COUNT(DISTINCT p.item_key) AS papers
FROM papers p
JOIN paper_concepts pc ON pc.item_key = p.item_key
WHERE p.study_type = 'computational'
  AND pc.concept_key IN (SELECT concept_key FROM concepts WHERE concept_key LIKE '%solvation%')
GROUP BY p.year ORDER BY p.year;
```

Papers that carry a concept, with the role it plays in each (after finding the key):

```sql
SELECT p.item_key, p.year, p.title, pc.category, pc.used_as
FROM paper_concepts pc JOIN papers p USING (item_key)
WHERE pc.concept_key = 'capto mmc'
ORDER BY p.year;
```

Reported values for a quantity, with where each comes from:

```sql
SELECT p.item_key, p.year, r.claim, r.value, r.units, r.conditions, r.evidence_location
FROM results r JOIN papers p USING (item_key)
WHERE r.claim LIKE '%binding free energy%'
ORDER BY p.year LIMIT 50;
```

Which library papers contradict or adopt values from a given paper:

```sql
SELECT c.citing_key, p.year, p.title, c.relations
FROM citations c LEFT JOIN papers p ON p.item_key = c.citing_key
WHERE c.cited_key = 'TEST0001' AND c.key_citation = 1;
```

Full text inside SQL, combined with a filter:

```sql
SELECT f.item_key, p.year, f.field, snippet(fts, 2, '[', ']', '...', 12) AS snippet
FROM fts f JOIN papers p USING (item_key)
WHERE fts MATCH '"hydrophobic patch"' AND p.year >= 2015
ORDER BY bm25(fts) LIMIT 20;
```
