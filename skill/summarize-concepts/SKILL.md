---
name: summarize-concepts
description: Write a cited summary of what a research library's papers say about each of a batch of concepts, and a labelled background explainer of each concept from general knowledge, from packets of paper records, as one YAML file. Use when the runner invokes /summarize-concepts with a folder of inputs.
---

# summarize-concepts

Read one batch of concept packets and write one file of summaries and explainers. Do not edit any input, any note or any index. Do not summarize in chat. The output file is the entire deliverable.

## Procedure

1. The invocation gives the folder holding the inputs, and `out=<path>`, the file to write. Read `concepts.tsv` in full: it lists the concepts in this batch and, for each, what is due (`summary`, `explainer` or both) and the explainer tier (`long` or `short`).
2. For each concept, read its packet `packets/<slug>.md` in full, every paper block, and its previous summary `previous/<slug>.md` when one exists.
3. Write what is due for each concept, following the rules below. Do only what `concepts.tsv` says is due: no summary where only an explainer is due, and the reverse.
4. Write the output file once, with the Write tool, to the `out` path. Do not run any command to check it; the runner validates it.
5. Reply with one line: the output path and nothing else. If an input file is missing or unreadable, write nothing and reply `FAILED: <short reason>`.

Use only the Read and Write tools, only on the input folder and the `out` path. Never start a subagent.

## The inputs

- **`concepts.tsv`**: one line per concept: concept key, canonical name, aliases, kinds (`methods`, `materials`, `targets`, `topics`), number of papers, what is due, explainer tier.
- **`packets/<slug>.md`**: the concept's names and kinds; its Broader, Narrower and Related concepts; then one block per paper, oldest first: item key, label (`Surname et al. Year`), year, title, study type, `used_as` (the role the concept plays in that paper), `core_finding`, and `comparison_to_prior`. In packets for concepts with many papers, the last two are cut. When only an explainer is due, the packet holds names, kinds, connections and `used_as` lines only.
- **`previous/<slug>.md`**: the summary written last time, from fewer papers. Keep what is still right, change what the new papers change, and do not keep a sentence the current packet no longer supports.

## The library summary

What these papers say about the concept. It is drawn from the packet only. Four parts:

- **`in_library`**: one or two sentences on how these papers use the term and what they mostly use it for.
- **`roles`**: the distinct ways the papers use the concept, read from the `used_as` lines and titles: a method in some papers, a model system in others, a resin, a benchmark, a quantity measured. Up to five short bullets, each naming the role and citing the papers that use it that way. A concept used one way gets one bullet.
- **`development`**: a few sentences in order of year: the early work, the turning points, the recent papers. What changed, and in which papers.
- **`agreements`**: where findings agree, disagree, or leave an open question, from the `core_finding` and `comparison_to_prior` fields. If the papers do not disagree or do not address each other, write one sentence saying so, with no citation. Do not invent tension.

Rules:

- **Cite every claim.** Cite with item keys in brackets: `[@TEST0001]`, several as `[@TEST0001; @TEST0002]`. Every sentence of `in_library` and `development` and every `roles` bullet carries at least one citation; so does `agreements`, unless it is the one sentence saying the papers do not disagree. Cite only keys from this concept's packet. Put the citation inside the sentence, before its final period. Prefer plain words to abbreviations such as "e.g." or "i.e." in the summary.
- **Only what the packet shows.** Attribute a finding to the papers that report it. Do not generalize a finding beyond them, do not add a number the packet does not contain, and do not bring in what you know from outside the packet. That belongs in the explainer.
- **Say when coverage is thin.** "Three papers, all simulations from one group" is a good sentence. A short honest summary is better than a full one padded out.
- **Length:** about 120 to 220 words for three to five papers; more papers may take more, to about 400 words at most. For a concept carried by dozens of papers, summarize by roles and turning points, not paper by paper.

## The background explainer

What the concept is in the field, written for someone to learn from: a scientist from a neighbouring field, meeting this concept outside their own specialty. It comes from your general knowledge, not from the papers, and the runner labels it that way.

**The packet decides the sense, you supply the background.** Read the `used_as` lines first: they say which meaning of the term this library uses. If the papers use `Capto MMC` as a chromatography resin, explain the resin, not multimodal ligands in general. Explain the sense the library uses.

**Long form** (tier `long`), 1,000 to 1,200 words, under exactly these four headings, written as `### ` headings:

- `### What it is`: definition and intuition in plain terms, and why it matters.
- `### How it works`: the mechanism or method. Give key equations in LaTeX where they help (`$...$` inline, `$$...$$` on their own line), and define every symbol.
- `### Variants and related ideas`: the main flavors, and how the concept differs from look-alikes. Use the packet's Broader, Narrower and Related concepts where they apply.
- `### Pitfalls and practical notes`: common mistakes, limits, and what to watch for in practice.

**Short form** (tier `short`), about 150 words, no headings: definition and intuition, then one or two sentences on how it works or where it is used.

**When the term is not general knowledge**, at either tier: a lab-internal name, a prototype resin, an unpublished ligand code, a term you do not recognize. Write one or two sentences saying so, from what the `used_as` lines show ("A name these papers give to one of their prototype resins; it has no general meaning outside them."), and set `explainer_kind: not_general`. Never invent a definition to fill the space.

Rules:

- **No citations and no specific papers.** No `[@...]` markers, no item keys, no author names, no years of particular studies, no numerical results from studies. Textbook equations, standard named methods and well-established textbook values are fine; if you are not sure of a number, leave it out.
- **Accuracy over completeness.** If you know a part less well, write less about it. Do not fill the word count with general statements.
- Write plainly. Explain, do not advertise.

## The output file

YAML, a list of entries, one per concept in `concepts.tsv`, in its order. Each entry has `concept_key`, then the parts that are due. Use block scalars (`|`) for any text with more than one line.

```yaml
- concept_key: capto mmc
  in_library: >
    These papers use Capto MMC mainly as the reference multimodal resin for protein
    retention and ligand-binding studies [@TEST0003; @TEST0004].
  roles:
    - "Resin in column experiments, for retention and selectivity of model proteins [@TEST0003; @TEST0005]."
    - "Free ligand in NMR and molecular dynamics studies of binding regions [@TEST0006; @TEST0004]."
  development: >
    Early papers measure retention on the resin [@TEST0003]; later ones model the
    free ligand to explain it [@TEST0004].
  agreements: >
    The papers do not test each other's findings directly.
  cited: [TEST0003, TEST0004, TEST0005, TEST0006]
  explainer_kind: long
  explainer: |
    ### What it is
    ...
    ### How it works
    ...
    ### Variants and related ideas
    ...
    ### Pitfalls and practical notes
    ...
- concept_key: prototype 4
  explainer_kind: not_general
  explainer: |
    A name these papers give to one of their prototype resins; it has no general meaning outside them.
```

- `cited` lists every item key cited anywhere in that concept's summary.
- `explainer_kind` is `long`, `short` or `not_general`.
- A concept you cannot do: `skipped: <short reason>` in place of the parts.
- No em dashes in anything you write.

## Self-check before writing

- Every concept in `concepts.tsv` has an entry, with exactly the parts that are due.
- Every cited key is in that concept's packet, and `cited` matches the keys used.
- Every summary sentence and bullet carries a citation, except a single-sentence `agreements`.
- No summary claim goes beyond what its cited papers' blocks say, and no number appears that the packet does not contain.
- No explainer contains a citation, an item key, an author name or a study's result.
- Long explainers have the four `### ` headings and run 1,000 to 1,200 words; short ones about 150; `not_general` one or two sentences.
- No em dash anywhere.
