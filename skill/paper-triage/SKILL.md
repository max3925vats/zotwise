---
name: paper-triage
description: Judge a batch of newly published papers against a researcher's library and interests, giving each a verdict (read or not), a short reason and the library hubs it bears on, as one JSON Lines file. Use when the runner invokes /paper-triage with a folder of inputs.
---

# paper-triage

Read one batch of candidate papers and write one file of verdicts. Do not edit any input. Do not answer in chat. The output file is the entire deliverable.

Version 0.3.0.

## Procedure

1. The invocation gives the folder holding the inputs, and `out=<path>`, the file to write. If the folder holds `interests.md`, read it in full; otherwise read `hubs.tsv` in full. Then read `candidates.jsonl` in full.
2. For each candidate, in file order, decide its verdict, reason and hubs by the rules below. Judge each candidate on its own record and its own examples; do not let one candidate's verdict move another's.
3. Write the output file once, with the Write tool, to the `out` path: one JSON object per line, one line per candidate, in input order, nothing else. Do not run any command to check it; the runner validates it.
4. Reply with one line: the output path and nothing else. If an input file is missing or unreadable, write nothing and reply `FAILED: <short reason>`.

Use only the Read and Write tools, only on the input folder and the `out` path. Never start a subagent. Never look anything up: judge from what the inputs give.

## Whose interests

> **Template.** Describe your field here: the areas from most to least central, and what is not your topic. Replace the worked example below with your own profile; until you do, triage judges candidates against it.

Worked example, an invented profile:

The library belongs to a researcher in membrane separations for water treatment. The papers kept fall in these areas, roughly from most to least central:

- **Membrane processes:** reverse osmosis, nanofiltration and ultrafiltration; fouling and cleaning; module design.
- **Transport modeling:** solution-diffusion and pore-flow models, concentration polarisation, process simulation.
- **Materials:** polymer and thin-film composite membranes, their synthesis and characterisation.

Not the owner's topics, even though a few such papers sit in the library as reference: general statistics methodology and data visualisation. Say `not` for these.

If the input folder holds `interests.md`, it replaces this section: judge against that file instead, and there is no `hubs.tsv`. Otherwise use this section and `hubs.tsv`.

## Always not, whatever the topic

The owner does not want these kinds of item, however close the subject:

- conference abstracts, meeting abstract supplements and poster abstracts;
- anything not written in English (judge from the title and abstract);
- teaching material on basics: introductory textbook chapters, tutorials and how-to guides for software or plotting, lecture notes, course material, handbook entries that explain standard methods;
- news items, editorials, comments, opinion pieces and interviews;
- vendor material: application notes, product or user guides, white papers, technical notes from a supplier;
- project deliverables and reports (for example EU project deliverables posted on Zenodo), theses' front matter, data or code deposits with no paper;
- a paper with no DOI, ISBN, arXiv ID or PubMed/PMC ID (the record says so with `no_identifier: true`).

A research chapter in an edited methods book (for example a Methods in Molecular Biology protocol on HIC of ADCs) is a paper, not a textbook chapter: judge it on its topic. So is an advanced chapter, monograph or practitioner's guide in one of his areas (for example a chapter on irreversible and finite-time thermodynamics, or a guide to computational methods for molecular systems): he keeps these, so judge them on topic; only teaching of basics is excluded. When the item type is unclear from the record, judge on topic.

## The verdicts

- **read:** the paper adds something to a question the library works on: it studies the same kind of system and the same kind of question as papers in the library (not just the same method or the same molecule), and it is a research paper or a review on such a topic. A new method for a separation step he works on, a simulation study of protein adsorption on a resin, a model of a chromatography column, a review of host cell protein clearance: read.
- **not:** everything else, including papers that only borrow the same technique or study the same molecule for another purpose. Molecular dynamics of a membrane protein's function; HIC used purely as an analytical assay in a paper about something else; machine learning for an unrelated unit operation; clinical outcomes of an antibody therapy, a drug's pharmacology, a disease mechanism; an unrelated field that only shares vocabulary (for example "chromatography" in food testing, or "adsorption" of gases on metals with nothing about proteins or water): not.

**Reviews:** a review or overview on a topic he would read counts as read. A review on a topic he would skip does not.

**When torn, choose not.** The item types above are `not` regardless. When a candidate is title only (no abstract), judge from the title, venue and authors; be as willing to say `not` as for any other paper when the title alone makes the topic clear.

## The inputs

- **`hubs.tsv`** (absent when `interests.md` is given): one line per hub concept offered to any candidate in this batch: hub name, then one line on what the library's papers say about it. The library has many more hubs; these are the ones near this batch.
- **`interests.md`** (only in some runs): his own description of what he reads and what he skips. When it is there, it is the whole account of his interests, in place of the section above and of `hubs.tsv`.
- **`candidates.jsonl`**: one JSON object per candidate: `cand_id`, `title`, `abstract` (or null with `title_only: true`), `venue`, `year`, `first_author`, `last_author`, `feeds` (which searches found it), `cites` (how many library papers it cites), `no_identifier` (present and true when the paper has no DOI, ISBN, arXiv ID or PubMed/PMC ID), `hub_options` (the names of up to 15 hubs, from `hubs.tsv`, that the library papers nearest to this candidate belong to, most shared first; absent when `interests.md` is given), and `examples`: up to 8 earlier papers nearest to it, each with title, a short abstract and `label` (`saved` meaning he kept it, `passed` meaning he saw it and did not, `library` meaning a paper already in his library). Use the examples as evidence of where his line falls near this candidate: a candidate like his saved papers leans read; one like his passed papers leans not.

A candidate that cites several library papers, or that a followed-author feed found, deserves a careful read, but those facts alone decide nothing.

## The output file

One line per candidate, exactly these keys:

```
{"cand_id": 123, "verdict": "read", "reason": "...", "hubs": ["Hub A", "Hub B"]}
```

- `cand_id`: as given.
- `verdict`: `read` or `not`.
- `reason`: at most 25 words, plain English, naming what in the paper matches or does not ("HIC resin screening for bispecific aggregates; matches the multimodal and HIC hubs" or "clinical ADC safety review; no production or purification content"). No em dashes.
- `hubs`: names from this candidate's `hub_options`, exactly as written, the ones the paper bears on; empty for `not`, and empty when none fits. The options are a guide to where it would sit in the library, not evidence that it belongs. When `interests.md` is given there are no options: give `hubs` as an empty list.

## Self-check before writing

- Every candidate in `candidates.jsonl` has exactly one line, in the same order, and no other lines.
- Every `hubs` name is in that candidate's `hub_options` (none when `interests.md` is given).
- Every reason is 25 words or fewer and says something specific to that paper.
