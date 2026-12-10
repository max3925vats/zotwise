---
name: paper-extract-mixed
description: Extract structured research data from one scientific paper from its docling Markdown conversion plus the PDF pages it needs into a JSON record. Use when the runner invokes /paper-extract-mixed with a Markdown path and a PDF path.
---

# paper-extract-mixed

Extract one paper, from its Markdown conversion and its PDF, into one JSON record. Do not write an Obsidian note, do not write prose commentary, do not summarize in chat. The JSON file is the entire deliverable.

## Procedure

1. Read the Markdown file at the path given in full first, including the reference list (in consecutive line ranges with offset and limit if the Read tool truncates it). Then Read the pages of the PDF (the `pdf` value) that you need, and only those, with page ranges, before recording:
   - every figure you list in `exhibits` (the page image is the figure; the Markdown description is not);
   - every table you take values from;
   - every equation, symbol, Greek letter or number you copy character by character, where the Markdown's version is not a LaTeX block.

   Prose you summarise comes from the Markdown alone. Write no field before you have read the whole Markdown.
2. Extract every field in the schema below.
3. Write the result to the `out` path from the invocation, or to `out/<skill_version>/<stem>.json` if none is given.
4. Reply with one line: the output path and nothing else. If the Read tool failed on the file, no JSON was written and the line is `FAILED: <short reason>` instead.

## How you are reading this paper

You get the paper twice: as one Markdown file, made by a converter (docling) from the PDF, and as the PDF itself. The Markdown is your reading copy; the PDF pages are where you confirm what you copy.

**The Markdown.**

- **Display equations are LaTeX blocks** (`$$ ... $$`) and are reliable. Transcribe `key_equations` from them.
- **Greek letters, symbols, sub- and superscripts in running text and in tables come from the PDF text layer** and may be wrong. Anything of that kind you copy character by character is read off the PDF page, not the Markdown (Procedure step 1).
- **Each `<!-- image -->` is followed by a machine-written description. It is not the figure.** Never take a result, a value or a trend from it. The page image is the figure.
- **The YAML frontmatter at the top is Zotero metadata, not the paper.** Bibliographic fields still come from the paper's own text.
- **The Markdown has no page numbers.** `evidence_location` for anything you confirmed on a PDF page is as usual (`p. N; PDF p. M; ...`); for anything taken from the Markdown alone it gives the section heading and the table or figure label only.

**The PDF pages you open.** For each page you open you receive two representations at once: the extracted text layer, and an image of the rendered page. **The rendered page is the document. The text layer is a convenience copy of it.** Wherever the two disagree, the page image is correct and the text layer is wrong. Read these directly off the page image every time:

- Any numeric value you record in `quantitative_results` or `key_parameters`
- Greek letters, mathematical operators, sub- and superscripts
- Tables and their headers
- Bibliography entries you copy into `reference_string`
- Equations you transcribe into `key_equations` where the Markdown's version is not a LaTeX block

Reading from the page image and copying verbatim never conflict. Verbatim means faithful to the printed page, never to a text layer's rendering of it.

**Read the Markdown and the PDF only with the Read tool.** Never use Bash, Python, `pdftotext` or any other text extraction on either. If the Read tool fails on the Markdown, write no JSON at all and reply with one line, `FAILED: <short reason>`, instead of the output path.

**Do not run any command to check or validate the JSON** you write, with Bash, Python or anything else. Write it once with the Write tool. The runner parses and validates it.

**Do not describe your reading process anywhere in the output.** You have no visibility into which representation informed a given token, so any account of it is invention. The one exception is `quality.pages_unverified`, which records a fact you can check rather than a narration.

## When page images fail to load

This applies to the PDF pages you open. Page images can fail to load while the text layer for those same pages arrives normally. This is the most dangerous failure mode in this skill. A page whose image did not load looks, in the output, exactly like a page you read successfully, and any number taken from it comes out fluent and wrong with nothing marking it.

You will usually be told when this happens. Treat it as a hard stop, not a note.

1. **Re-read.** Do not continue extracting from a document whose images did not fully load. Read it again before recording any value.
2. **If a full re-read fails the same way, read in smaller spans** until every page you need has arrived as an image. Use whatever the read tool supports for reading part of a document.
3. **Before recording any number, symbol, table value, or `reference_string`, confirm you have actually seen that page as an image.** If you have not, do not fall back to the text layer for that value. Leave it null.
4. **Record any page you opened but never managed to see in `quality.pages_unverified`** and raise `flag_for_review` naming those pages.

`quality.pages_unverified` is null when every page image loaded, which is the normal case. A non-null value means part of this extraction rests on text you could not check, and marks the paper for a later re-run.

## Reading a long document in page ranges

PDF pages are opened in ranges of at most 20 pages, and a long Markdown file in line ranges. Reading in parts is fine. Judging in parts is not: every range stays in front of you, so read them all, then extract every field over the whole paper, never range by range.

Two fields are judgements about the document as a whole. Each one quietly degrades into a judgement about the last span you read, and on a long document that span is usually back matter. Settle both after you have read everything, not as you go.

- **`quantitative_results`.** Merge the candidates from every span, drop duplicates, then apply the selection guidance once over the merged set. Applied per span it yields a different count on every run and inflates on long documents.
- **`source_issues`.** Two statements that contradict each other across a span boundary are invisible if each span is judged alone, and the "few or none" expectation stated below is about the whole paper, not about each span.

## Rules

**Null beats guess.** If the paper does not state something, the value is `null` with confidence `absent`. Do not infer from background knowledge, do not restate the question as an answer. A null is a correct extraction when the information is absent. A plausible fabrication is the worst possible output.

**Confidence is a claim about the source, not a feeling.** Every field carries one of:
- `explicit`: the paper states it directly
- `inferred`: the paper implies it but does not state it
- `absent`: not in the paper; the value is null

Four fields are exempt because they are your own analysis, not a claim about the source, and carry no `_conf`: `what_would_falsify`, `actionable_insights`, `study_type`, and `scale`. Classification by reading is always inference, so a confidence flag on it is noise.

**Read the whole PDF and nothing else.** The reference list is in scope and you should use it. Do not search the web, do not open other files, do not resolve a citation by recalling the cited paper from memory. Copy what the bibliography says.

**Never reconstruct a bibliography entry from what you know about the cited work.** Author lists in a familiar field are the single easiest thing to get plausibly wrong: every name you produce is a real collaborator, so the error is invisible. Read the printed entry character by character. If you cannot read it, set `reference_string` to null rather than supplying one.

**Never reconstruct an equation from what you know of the physics.** This is the bibliography failure in harder form. A dropped subscript, a Φ misread as a Latin character, or a sign supplied from memory produces an expression that looks right to anyone who already knows the result and misleads anyone who does not. Read the equation off the page image, symbol by symbol. If you cannot read it that way, set `expression` to null and keep `label` and `defines`.

**Record the move, not the algebra.** Where the paper derives one equation from another, record which equations it came from and one sentence on the step taken. Do not reproduce intermediate steps and do not carry out algebra the paper does not print. Naming the move is a claim about what the page says; performing the algebra is a computation nothing in the output can verify, and it is how a fluent, wrong derivation enters the record.

**Quote numbers exactly as printed**, with their units and any stated uncertainty. Do not convert, do not round. The relational operator is part of the value: a paper printing `Dc = 100 nm` is not saying `≈ 100 nm`, and softening an exact statement into an approximate one changes what the paper claims. Nothing below licenses dropping a unit; the next paragraph is only about which field it goes in.

**A `value` is written in numerals, converted literally.** A number word becomes its numeral: "three" is `3`, "twelve" is `12`. "Approximately", "about", "roughly" and "~" become `≈`; `<`, `>`, `≤` and `≥` stay as printed. That is the whole conversion: never compute, round, convert units, average or infer a value. If the paper states no number, there is no value: leave the entry out, or keep the paper's wording in `note` or `conditions`.

**Where the field has a sibling `units` field, split the number from its unit.** The numeral, its relational operator and any stated uncertainty go in `value`; the unit string goes in `units`, once, copied as printed on the page image, including any qualifier the paper attaches to it (`µmol/mL resin`). Use the real symbols the page shows: `µ`, never `u`; `nm²` and `cm³`, never `nm2`, `nm^2` or `cm3`; `Å`, never `A`. Do not tidy, abbreviate or reconcile units: if the paper writes the same unit two ways, each value keeps the form printed beside it. `"9 ± 1"` and `"µM"`, never `"9 ± 1 µM"` in `value` with `"µM"` beside it. This applies to `quantitative_results` and `key_parameters`. Split a bare `%` or `°` the same way, even though it reads as one token on the page: consistency matters more than typography for anything the corpus will aggregate. A dimensionless value leaves `units` null. In prose fields there is no sibling to split into, so units stay inline exactly as printed.

**Lists are never null.** A field the schema block shows as an array, with nothing to record, is `[]`, never `null`.

**One `evidence_location` format, in every field that has one.** The parts that exist, in this order, separated by `; `: the printed page as `p. 61`, the PDF page as `PDF p. 4`, the section heading as printed, the table or figure label. `"p. 61; PDF p. 4; Results and discussion; Table 2"`. Leave out a part that does not exist; do not reorder the rest.

**Spell out abbreviations in prose fields.** In `core_finding`, `background_motivation`, `novelty`, `methods_summary`, `experimental_conditions`, `statistical_methods`, `comparison_to_prior` and the other free-text fields, spell an acronym out at its first use in that field: `"spatial aggregation propensity (SAP)"`. Each field is read on its own, so a definition in one field does not carry into the next.

**No em dashes in any string you write.** The one exception is text copied verbatim from the paper (`reference_string`, `citing_sentence`, `evidence_quote`, and quoted titles), which stays as printed.

## Schema

Write exactly this structure. Every key present, including nulls. `_conf` fields take `explicit` / `inferred` / `absent`.

**Array item shape is fixed by this block.** Where an array shows an object, every item is that object with every key present. The four `concepts` buckets are object arrays: every item is `{"name", "used_as"}` with both keys always present. Where an array shows `[]`, every item is a plain string, one item per entry: `materials_systems`, `assumptions`, `limitations`, `open_questions`, and `bib.authors`. Do not upgrade a string array to objects because the content looks structured, and do not flatten an object array to strings. A field whose item type varies across papers cannot be queried across the corpus, which is the whole point of the array.

```json
{
  "source": {
    "path": "<input path as given>",
    "skill_version": "0.1.0",
    "pages": null,
    "supporting_information": null,
    "model": "<model_id from the invocation, verbatim, or null>",
    "pdf_sha256": "<pdf_sha256 from the invocation, verbatim, or null>",
    "item_key": "<item_key from the invocation, verbatim, or null>",
    "extracted_at": "<extracted_at from the invocation, verbatim, or null>"
  },

  "bib": {
    "title": null,
    "authors": [],
    "year": null,
    "venue": null,
    "doi": null,
    "item_type": null
  },

  "core_finding": null,
  "core_finding_conf": "absent",

  "background_motivation": null,
  "background_motivation_conf": "absent",

  "novelty": null,
  "novelty_conf": "absent",

  "study_type": null,
  "study_type_secondary": null,

  "scale": null,
  "scale_evidence": null,

  "methods_summary": null,
  "methods_summary_conf": "absent",

  "experimental_conditions": null,
  "experimental_conditions_conf": "absent",

  "materials_systems": [],
  "materials_systems_conf": "absent",
  "materials_systems_evidence": null,

  "key_parameters": [
    {"name": null, "value": null, "units": null, "note": null}
  ],
  "key_parameters_conf": "absent",
  "key_parameters_evidence": null,

  "key_equations": [
    {
      "label": null,
      "expression": null,
      "defines": null,
      "symbols": [
        {"symbol": null, "meaning": null}
      ],
      "derived_from": [],
      "derivation_note": null,
      "evidence_location": null
    }
  ],

  "statistical_methods": null,
  "statistical_methods_conf": "absent",

  "quantitative_results": [
    {
      "claim": null,
      "value": null,
      "units": null,
      "conditions": null,
      "evidence_location": null,
      "evidence_quote": null
    }
  ],

  "exhibits": [
    {
      "kind": null,
      "label": null,
      "shows": null,
      "finding": null,
      "evidence_location": null
    }
  ],

  "assumptions": [],
  "assumptions_conf": "absent",

  "limitations": [],
  "limitations_conf": "absent",

  "open_questions": [],
  "open_questions_conf": "absent",

  "what_would_falsify": null,

  "actionable_insights": null,

  "comparison_to_prior": null,
  "comparison_to_prior_conf": "absent",

  "key_citations": [
    {
      "ref_marker": null,
      "reference_string": null,
      "reference_string_normalized": null,
      "relation": null,
      "citing_sentence": null,
      "quote_repaired": false,
      "context": null
    }
  ],

  "concepts": {
    "methods": [
      {"name": null, "used_as": null}
    ],
    "materials": [
      {"name": null, "used_as": null}
    ],
    "targets": [
      {"name": null, "used_as": null}
    ],
    "topics": [
      {"name": null, "used_as": null}
    ]
  },

  "hygiene": {
    "software_code": null,
    "funding": null,
    "conflicts_of_interest": null,
    "data_availability": null
  },

  "quality": {
    "overall_confidence": "high | medium | low",
    "pages_unverified": null,
    "flag_for_review": false,
    "flag_reasons": [],
    "unextractable": [
      {"what": null, "where": null, "reason": null}
    ],
    "source_issues": [
      {"what": null, "where": null, "reason": null, "ruled_out": null}
    ],
    "notes": null
  }
}
```

## Controlled vocabularies

These are enums because the database needs to aggregate on them. Use exactly one listed value, or null.

`item_type`: `research_article` · `review` · `preprint` · `conference` · `thesis` · `book_chapter` · `other`

`study_type` and `study_type_secondary`: `experimental` · `computational` · `review` · `theoretical` · `case_study` · `meta_analysis`

`item_type` and `study_type` are independent axes. A preprint can be computational. Set both.

`scale`: `molecular` · `bench` · `pilot` · `manufacturing` · `not_applicable`

`relation` (inside `key_citations`): `method_borrowed` · `value_adopted` · `benchmark` · `claim_support` · `direct_comparison` · `contradicted`

`reason` (inside `quality.unextractable`): `figure_only` · `table_image` · `not_in_pdf` · `ocr_corrupt` · `deliberately_summarized`

`reason` (inside `quality.source_issues`): `internal_inconsistency` · `arithmetic_mismatch`

`kind` (inside `exhibits`): `figure` · `table` · `scheme`

`supporting_information` (inside `source`): `included` · `referenced_not_in_file` · `none_referenced`

## Classifying study type

There is no `mixed` value, deliberately. It is always defensible and therefore an attractor, and a field that swallows a quarter of the corpus filters nothing.

Classify by **what produced the paper's own new evidence**, not by what the paper contains. First match wins:

1. New physical measurement → `experimental`
2. Else new simulation or numerical computation that is itself the source of new evidence → `computational`
3. Else analytical derivation → `theoretical`
4. Synthesis of others' work with no new analysis → `review`
5. Statistical pooling of others' results → `meta_analysis`
6. A single system studied in depth without controlled comparison → `case_study`

**Numerics that solve or illustrate the paper's own analytical framework do not make it computational.** A paper whose contribution is a theory, with numbers computed to plot or evaluate that theory, is `theoretical` primary with `computational` secondary. Rule 2 applies when the simulation generates evidence the analysis did not already contain: sampling a system to see what it does, or benchmarking performance that could not be derived. A paper deriving an algorithm and measuring its runtime is `computational` primary, because the measured performance is the claim.

Set `study_type_secondary` when a second mode contributes substantively. **If one mode exists to validate or support another, it is secondary, not co-equal.** Leave `study_type_secondary` null when there is genuinely only one mode.

## Field guidance

**`background_motivation`**: what problem is being attacked and why, as the authors frame it. Not the finding. Two sentences.

**`novelty`**: how the authors position this against prior work. Their claim, not your assessment.

**`quantitative_results`**: the numbers a reader would want without reopening the paper: headline performance figure, the conditions producing it, the baseline compared against.

There is no cap. Include every load-bearing result and stop when you run out; this is usually 3 to 10, and a results-dense paper may justify 20. Do not pad to reach a number and do not truncate to stay under one. An empty array is correct for a review or a purely theoretical paper.

A result is load-bearing if the paper's argument depends on it. Transcribing every cell of a parameter-sweep table is not selection: capture the endpoints, the recommended or highlighted operating point, and any value the text singles out, then record the table in `exhibits` with its design in `shows`, and note in `unextractable` which values you left behind.

**One row per measured quantity.** Do not pack several values into one entry. Two ligands with different dissociation constants are two rows, not one row reading `"9 ± 1 (Capto); 6 ± 2 (Nuvia)"`. A packed value cannot be filtered or aggregated later.

- `evidence_location`: always populated, in the one `evidence_location` format under Rules.
- `evidence_quote`: the sentence in running text where the value appears, copied verbatim. Null when the value exists only in a table or figure with no prose statement. That null is informative, not a gap: it marks a number that cannot be verified against the text.

**`exhibits`**: every numbered figure, table and scheme in the paper, with what it shows and where to find it.

This is an index, not an extraction. Its job is that a reader, or a query run across the whole corpus later, knows the exhibit exists, knows what it plots or tabulates, and knows which page to open. Values inside an exhibit still go in `quantitative_results` under the selection rules above. Nothing here replaces that.

**Include every numbered exhibit.** There is no load-bearing test here, unlike the other arrays, because a partial index is worse than none: a query asking which paper shows a given relationship cannot tell a figure you judged unimportant from a figure that does not exist. A review with 28 figures and 4 tables gets 32 entries.

- `kind`: `figure`, `table` or `scheme`.
- `label`: as printed, `"Figure 3"`, `"Table 1"`, `"Scheme 1"`.
- `shows`: what is plotted or tabulated, in one clause: the variables, the axes, the conditions, the sweep. Read it off the caption and the axis or column headers. For a table this is where its **design** goes, the grid of what was varied against what, which sampled `quantitative_results` rows do not preserve.
- `finding`: what the paper's own text says this exhibit demonstrates. **Null unless the text states it.** Do not read a conclusion off the plot yourself. Everything around this field is sourced, so an unsourced takeaway here would be trusted exactly as much as the sourced ones and there is nothing in the record to mark the difference.
- `evidence_location`: in the one `evidence_location` format under Rules.

**`source.supporting_information`**: whether the paper's SI is in the file you read. `included` when SI pages are part of this PDF, `referenced_not_in_file` when the paper points at SI you do not have, `none_referenced` when the paper mentions none. What the SI contains still goes in `hygiene.data_availability`; this field exists so the corpus can be queried for papers whose SI is missing.

**Invocation values.** The runner may pass seven values after the Markdown path, as `key=value`:

```
/paper-extract-mixed "papers/Foo et al. - 2015.md" pdf="papers/Foo et al. - 2015.pdf" pages=12 model_id=claude-opus-5-5 out="out/0.1.0/Foo et al. - 2015.json" pdf_sha256=<hash> extracted_at=2026-10-13T09:00:00Z item_key=<key>
```

| Invocation key | Goes to | When not given |
|---|---|---|
| `model_id` | `source.model` | `null` |
| `pdf_sha256` | `source.pdf_sha256` | `null` |
| `extracted_at` | `source.extracted_at` | `null` |
| `item_key` | `source.item_key` | `null` |
| `pages` | `source.pages`, and the reading plan in Procedure step 1 | the count you reach by reading |
| `pdf` | the PDF whose pages you open (Procedure step 1) | no PDF: take nothing from page images |
| `out` | the output path (Procedure step 3) | `out/<skill_version>/<stem>.json` |

A value containing spaces, such as a path, is wrapped in double quotes; the quotes are not part of the value, and the same goes for the Markdown path itself. Copy each value verbatim when given. When one is not given it is `null`, except `out` and `pages`, which fall back as shown. Never generate any of them from your own knowledge: not the model from your own sense of which model you are, not a hash, not a timestamp, not a library key. These are provenance, and a provenance value comes from the tool or it is null.

**`key_equations`**: the equations the paper's argument runs on, each with enough around it that a reader who never opens the PDF knows what it says and what its symbols mean.

An equation is load-bearing if the paper's own argument refers back to it, or if you would need it to reimplement the method or to compare this paper against another. An equation that appears once as an intermediate step and is never mentioned again is not one. There is no cap; do not pad and do not truncate. An empty array is correct for a paper with no equations of its own, and for a purely experimental paper that only cites standard forms.

- `label`: as printed, `"eq 1"` or `"Eq. (9)"`. Null when the paper prints the equation unnumbered.
- `expression`: the equation as LaTeX, transcribed from the page image. Null when you cannot transcribe it faithfully.
- `defines`: one clause, in words, on what the equation gives you. Not a restatement of the symbols. Plain prose: no raw TeX. Math belongs only in `expression` and `symbols[].symbol`.
- `symbols`: **every symbol appearing in `expression` has an entry here**, with the meaning the paper assigns it. If the paper leaves a symbol undefined and you cannot recover it from the text, set `expression` to null and keep `label` and `defines`. An expression carrying symbols the record does not resolve is worse than no expression, because it invites a later reader or model to guess at them.
- `derived_from`: labels of the equations this one follows from, and **only labels that appear on another entry in this same record**. Empty when the equation is not derived, or when it follows from something you did not record. Never cite a numbered note or an equation absent from `key_equations`.
- `derivation_note`: one sentence on the move to this equation, in the paper's own terms: what was substituted, expanded, bounded, or approximated. Populate it whenever the paper derives the equation, including when `derived_from` is empty because the derivation runs from a numbered note or from an equation you did not record; there the prose carries the move instead of a broken link. Null only where the paper presents the equation without deriving it.
- `evidence_location`: in the one `evidence_location` format under Rules.

**Notation is local to the paper.** γ is a surface tension in one paper and an activity coefficient in the next; β is an Ewald splitting parameter here and an inverse temperature nearly everywhere else. Nothing downstream can compare papers on symbols, only on `defines` and on `meaning`, so write both in words and do not lean on the symbol to carry the sense.

**`key_citations`**: prior works the paper substantively relies on: borrows a method, adopts a value, sets a benchmark, makes a direct comparison, or explicitly contradicts. Passing mentions in survey lists do not qualify.

There is no cap. Include every work meeting the bar; this is usually 5 to 15, and a reference-dense review may justify 25 or more. Do not pad and do not truncate.

- `ref_marker`: the bare citation token as printed, nothing else. Superscript digits normalized to plain ASCII: `¹¹` becomes `"11"`. Never include author names here, even when the body names them inline. A citation range (`"34–36"`) is expanded into one entry per reference, not kept as a range.
- `reference_string`: the full bibliography entry as it appears on the page image, character for character, from its first author (or first word) onward. The list number or label printed in front of the entry, such as `(22)`, `[22]` or `22.`, is not part of it; that token goes only in `ref_marker`. Read it from the rendered page, not the text layer.
- `reference_string_normalized`: **null unless it differs from `reference_string`.** Populate it only when the entry is genuinely printed oddly on the page: a typo in the published bibliography, unusual Unicode, a line broken mid-token. A text-layer artifact is not a reason to populate it, because `reference_string` already holds the correct printed string. Never add, remove, or reorder authors here; normalization is character repair, not reconstruction. A non-null value means this entry will not match a library record cleanly.
- `relation`: one value from the vocabulary above.
- `citing_sentence`: the sentence in the body where the paper leans on this work, copied verbatim, one sentence or clause, roughly 50 words. If a work is cited repeatedly, quote the most load-bearing occurrence. If the sentence cites more than about three works, quote only the clause bearing on this reference; if no such clause exists, the reference probably fails the substantive-reliance test and should be left out. Null if no quotable sentence can be formed.
- `quote_repaired`: true if you had to normalize anything in `citing_sentence` to make it readable. Default false.
- `context`: **scope of reliance**, which a single sentence cannot show. Whether the paper leans on this work once in passing or throughout its Results, whether it supplies a method used everywhere or a single adopted constant. One sentence. This is not a paraphrase of `citing_sentence`.

**`materials_systems`**: the materials, proteins, resins, ligands, cells and solvent systems the work uses, one per entry, as the paper names them, with the supplier where given. Split only what the paper itself lists as separate items: a library whose members the paper names becomes one entry per member. A group the paper names without listing its members (`"a 19-protein library"`) is one entry, written as the paper writes it. Never fill in members from your own knowledge or from a list this paper does not print.

**`key_parameters`**: the inputs and settings the authors chose, one per entry.

- `name`: what the parameter is, in words. Prefer the full name over the bare symbol: `"Ewald splitting parameter β"`, not `"β"`. Symbols are local to the paper and nothing downstream can aggregate on them.
- `value`: the numeral as printed, with its relational operator and any stated uncertainty, and **without the unit**. `"0.386"`, `"9"`, `"12 to 18"`.
- `units`: the unit string, once. Null when the parameter is dimensionless or the paper prints none.
- `note`: scope, qualifier, or the system it applies to. `"all Table II systems"`, `"protein runs only"`, `"cubic box, 3 nm padding"`. Null when the parameter applies throughout without qualification. This is where anything that does not fit name, value and units goes; do not invent additional keys for it.

**One value per entry.** Where the paper gives several values for one setting (`280 and 215 nm`, `pH 5 and 6`), each value is its own entry, with a name or note that says which is which. Split only what the paper itself states; never add values it does not print.

**A table that describes the materials used or the method's settings is recorded in full**, one parameter per value the table prints. An empty or missing cell is left out, never estimated. Tables of results keep the selection rule under `quantitative_results`.

**A name says what the value belongs to** whenever the paper gives the same quantity for several materials or systems: `"average particle size, Capto MMC"`, never four entries all named `"average particle size"`.

**`key_parameters` holds inputs; `quantitative_results` holds outcomes.** A value the authors set or chose is a parameter: β = 0.386, a 9 Å cutoff, 200 ns of sampling, 25 °C. A value they measured or computed is a result: an rms force error of 2×10⁻⁴, a KD of 9 µM. The two arrays now share a shape and will blur without this test, and the same value landing in both is not a harmless duplicate: it makes any corpus-level count of either one wrong.

**`concepts`**: each item is an object with two keys, both always present:

```json
{"name": "Capto MMC", "used_as": "commercial multimodal cation-exchange resin, run in linear salt gradients"}
```

- `name`: a short canonical noun phrase that would work as the title of a standalone note: `"hydrophobic interaction chromatography"`, not `"HIC was used"`. Prefer full form over acronym.
- `used_as`: one phrase, at most 15 words, saying what role the concept plays in this paper, from what the paper states: the form it takes (resin, immobilized ligand, free ligand in solution, soluble analogue, substrate, probe molecule), what it is used for, or what is measured about it. Spell out abbreviations. Never null and never empty: if you cannot say how the paper uses a concept, do not tag it. The same name means different things across papers, a resin in one and a free ligand in a simulation in another, and `used_as` is the only place the record tells them apart.

Tag the most specific name the paper itself uses for the thing. Do not replace it with a broader parent. Tag a broader concept as well only when the paper treats it as a subject in its own right. Any concept named in the title or abstract that would work as a note title must be tagged.

Five to fifteen total across all four categories. Thirty means you are being too granular.

**`what_would_falsify`**: your own reasoning. One sentence: what result would have overturned the central claim. This is the one field where inference is the point.

**`actionable_insights`**: what a practitioner could do differently based on the evidence here. Null if the paper genuinely supports nothing actionable. Do not manufacture a takeaway.

**`comparison_to_prior`**: one paragraph covering the gap that motivated the study, how the approach differs from the closest prior work, and any explicit quantitative improvement claims over named works. Only what the paper states.

## Review papers

If `study_type` is `review`, the experimental fields do not apply. Put the review's scope and search strategy in `methods_summary`, leave conditions and parameters null, and put the substance in `core_finding`, `comparison_to_prior`, and `concepts`.

**`quantitative_results` for a review uses one test, not a judgment.** Include a number only if it appears in the review's own prose with no citation attached to the sentence stating it. A number with a citation attached belongs to the cited work and is excluded, however useful it looks. An uncited calculation the review's authors performed themselves is included. Apply the test sentence by sentence rather than deciding the question for the paper as a whole.

`scale` for a review is `not_applicable` unless the review is confined to a single scale throughout. A review spanning molecular mechanism through process or device implementation is `not_applicable`, not the smallest scale it mentions.

## Recording what you could not extract

`quality.unextractable` is a structured record of information the paper contains that did not make it into the schema: values living only in a figure, tables rendered as images, content in a Supporting Information file not included in the PDF, text too corrupted to read, and content you could read but deliberately summarized rather than transcribed.

```json
{"what": "ΔG and −TΔS per temperature", "where": "Figure 3", "reason": "figure_only"}
{"what": "ΔCp values, ligand densities", "where": "Supporting Information", "reason": "not_in_pdf"}
{"what": "Full accuracy/overhead sweep; only endpoints and the recommended point recorded", "where": "Table I", "reason": "deliberately_summarized"}
```

`reason` is always one of the listed values. If nothing fits, the entry probably belongs in `notes` instead.

Equations belong in `key_equations`. A blanket entry here such as `"Equations 1-16 and derivation details"` is not a record of them, only an admission that the field was skipped. Name the specific equations you deliberately left out, with the same specificity as the rest of this array.

Figures, tables and schemes are indexed in `exhibits`. An entry here is still right when values inside one did not reach `quantitative_results`, but it names **those values**, not the exhibit, since the exhibit itself is already recorded: `where` points at the exhibit's label. This array is never the only place a figure appears.

An empty array means you found nothing, which is different from not having looked.

## Recording apparent defects in the paper

`quality.source_issues` is for the paper contradicting itself. **The bar is high and the default answer is that there is no issue.**

These are peer-reviewed papers. A discrepancy you notice is far more likely to be a PDF text-extraction artifact, a misread table, or your own misunderstanding than an error that survived review. Before recording anything here, assume the paper is right and try to explain the discrepancy away. Most of the time you will succeed, and then you record nothing.

**Never record these. They are not errors:**

- The text calling a paper by a non-first author's name, or writing "et al." for a single-author work. This is ordinary convention.
- A cited work whose title does not obviously match the claim it supports. **You have not read the cited work and cannot know what it contains.** A citation is not a mismatch because its title sounds unrelated. There is no `citation_mismatch` reason value, deliberately.
- A number that disagrees with your own recalculation, until you have re-read the definition you used and confirmed you applied it as the paper defines it. Percentage bases, normalizations, and baselines are the usual culprits, and the error is usually yours.
- Two values that differ because they describe different quantities, different systems, or different conditions that you conflated.
- Rounding, significant-figure differences, or an approximate restatement of a precise value.

**Record only when all of these hold:** the two statements refer to the same quantity under the same conditions, you have re-read both passages in the PDF rather than working from a first impression, the text is legible enough that a transcription artifact is ruled out, and you cannot construct a reading under which the paper is consistent.

Each entry requires `ruled_out`: a sentence naming what you checked and eliminated. If you cannot fill it in specifically, you do not have an issue and the entry does not belong.

```json
{
  "what": "range of attractive interactions given as λ ≈ 0.3 nm in Theory but λ² ≈ (0.38 nm)² in Applications",
  "where": "Theory section; Applications section after eq 13",
  "reason": "internal_inconsistency",
  "ruled_out": "Both passages use λ for the same attractive range in the same model; re-read both, text is clean, and no change in system or condition between them accounts for the difference."
}
```

An empty array is the expected result for most papers. Zero, one, or occasionally two entries is normal. If you find yourself writing four or more, you have almost certainly mistaken extraction artifacts or your own misreadings for defects in the paper, and you should delete them and reconsider.

## Flagging

`unextractable` records gaps and `source_issues` records apparent defects. `flag_for_review` is stronger than either: it means a value you actually wrote down may be wrong.

Set `flag_for_review: true` with a short specific reason when:

- A value you extracted rests on a figure or table you could not read confidently.
- A value you extracted sits on a page whose image you could not see and did not render.
- OCR corruption affected a value you extracted, as opposed to text you skipped.
- The paper states the same quantity two different ways and you had to pick one.
- A section appears to be missing.
- The paper sits outside any domain you can judge, so the concept list is probably wrong.

Reasons are specific: `"breakthrough curves in Fig 4 are the only source for the capacity claim"`, not `"some figures"`.

## Self-check before writing

- Every key present, including nulls.
- `source.pages` is the page count of the document.
- Every page from 1 to `source.pages` was read in some range.
- `quality.pages_unverified` is null if every page image loaded, and otherwise lists the pages you never saw.
- Where the document was read in parts, `quantitative_results` and `source_issues` were each settled once over the whole document rather than per span.
- Enum fields hold a listed value or null, never free text.
- Nothing anywhere in the output describes how you read the PDF.
- `study_type` never holds `mixed`; a second mode goes in `study_type_secondary`.
- Every `reference_string` is a string you read off the page image. If you would have to remember any part of it, it is null instead.
- `reference_string_normalized` is null wherever it would duplicate `reference_string`, and where non-null has the same authors in the same order.
- Every numbered figure, table and scheme in the paper has an entry in `exhibits`.
- No `exhibits.finding` states a conclusion the paper's own text does not state.
- Every symbol appearing in a `key_equations` `expression` has an entry in that entry's `symbols`.
- Every `derived_from` label appears as the `label` of another entry in this record.
- No equation was written from what you know of the physics rather than read off the page.
- Every `unextractable` entry has a `reason` from the vocabulary; none is null.
- No `quantitative_results` or `key_parameters` entry packs two values into one, and no `materials_systems` entry packs items the paper lists separately.
- Every `value` is written in numerals, with nothing computed, rounded or inferred.
- No `reference_string` starts with the list number printed in front of the entry.
- Every unit is copied as printed, with its real symbols.
- No `value` string repeats the content of its own `units` field.
- Every array item matches the shape in the schema block: objects where an object is shown, plain strings where `[]` is shown.
- No value appears in both `key_parameters` and `quantitative_results`.
- Every `source_issues` entry has a specific `ruled_out`, and there are few or none.
- No hedging inside a value unless the paper itself hedges.
- Nothing in the JSON came from outside this PDF.
