# Notes and concept pages

Rendering is code only: it reads the records and the stores and writes Markdown. No model is called, so the same
inputs always give the same bytes, and a change to the note format is a re-render, never a new extraction.

## Three passes

```mermaid
flowchart LR
    J[(Newest record<br/>per paper)] --> A[Pass A: index<br/>concept names, merges,<br/>note names]
    M[(Merges file)] --> A
    A --> B[Pass B: paper notes]
    A --> C[Pass C: concept pages]
    S[(Summaries, equation fills,<br/>checks, references,<br/>related papers)] --> B & C
```

A run renders only when something it reads changed. A fingerprint covers every record's bytes, the Zotero fields a
note shows, the reference and related-paper inputs, the merges file, the summaries, equation and check stores, the
layout settings and a format version, so any change to them re-renders, and nothing else does.

## A paper note

Each note has YAML frontmatter, then machine blocks between `<!-- MACHINE:BEGIN id=... -->` and
`<!-- MACHINE:END id=... -->` lines: the head (bibliography, core finding, methods, results with their quotes and
pages, parameters, equations, figures and tables, the `Checks:` line), the tail (limitations, open questions, key
references with links, "Cited by (in this library)") and a "Related in this library" block. Your own writing goes
in the Notes zone, which the renderer never touches. See
[Using it with Zotero and Obsidian](../zotero-obsidian.md) for exactly what is kept on each render.

## Concept pages

Every concept in every record gets a page with: its kinds, the other names it is written as, its connections
(broader, narrower, related, and "often with" for concepts sharing at least two papers), a summary and a
background explainer when it has enough papers, and a table of its papers. Concepts with fewer papers than
`summary_min_papers` go to a separate `Sparse` folder so the main folder holds the ones worth browsing; a page moves
when its concept crosses the line.

## Consolidate: which names are the same concept

Records name the same idea in different ways. `zotwise consolidate` runs one session over the whole concept
vocabulary with the pinned `consolidate` skill, which proposes three kinds of decision:

| Decision | Meaning | On the concept page |
|---|---|---|
| absorb | Same concept, different name | The absorbed name becomes an alias ("Also written as"); its papers join |
| broader | One is a kind of the other | Broader and Narrower lines under Connections |
| relate | Look alike, kept separate | A Related line on both pages |

Each proposal carries a reason, evidence and a confidence. Code drops any that use a name not in the vocabulary,
have a name that is not text (YAML reads an unquoted `[1,2-diaminoethane]` as the number 1 and a string),
contradict an earlier decision or another proposal, or would make a cycle of broader links. A dropped proposal
of any shape is still named in the run report, so one bad entry never stops the rest being applied.

```mermaid
flowchart LR
    P[Proposals] --> CK{Code checks}
    CK -->|dropped| X[Logged]
    CK -->|high confidence| AP[(concepts_merges.yaml)]
    CK -->|medium, low| RV[merges_review.yaml]
    RV -->|zotwise merges accept| AP
    RV -->|zotwise merges reject| RJ[merges_rejected.yaml]
```

Unlike the render and the corpus database, consolidate does not skip a record it cannot read: one JSON that no
longer parses (or moved away since the corpus was read) stops the run before its session, naming the file, since the
inputs would otherwise leave that paper's concepts out without saying so. `zotwise all` names the same file; fix or
remove it and run consolidate again. A run stopped at a usage cap before its session still writes its run log line.

Merges are applied again on every render, so deleting a line from the merges file and rendering undoes it, and
`zotwise merges revert RUN_ID` takes one run's decisions back out. A concept page no concept claims any more is
deleted if untouched, or moved to `_orphaned` if you wrote in it.

## Summaries: what the library says about a concept

`zotwise summaries` writes two parts for each concept with at least three papers, using the pinned
`summarize-concepts` skill:

- **A library summary**: what the library's papers say about the concept, the roles it plays, how work on it
  developed and where papers agree or conflict. It may cite only the concept's own papers, and every sentence must
  cite one (a coverage sentence is the one allowed exception).
- **A background explainer** from general knowledge, short or, from five papers, long with four fixed headings. It
  may not cite anything, and it is shown in a collapsed callout titled "Background (general knowledge, not from
  your papers)".

Code checks both before storing. A part that fails is dropped and the previous version stays. A summary is
rewritten once two more papers have joined its concept, or when a paper it cites leaves the corpus or is extracted
again; until then a stale summary is hidden.

```bash
zotwise consolidate -n            # the inputs' size; writes nothing but its run log
zotwise merges review             # pending merges with reasons and evidence
zotwise merges accept 3 4         # accept by id
zotwise summaries -n              # concepts due a summary or explainer
zotwise summaries status          # coverage and what is due
zotwise hubs -n                   # concept page changes a render would make
zotwise all                       # index, database, notes and concept pages
```
