# References and related papers

## The citation graph

`zotwise refs resolve` (also run inside every ingest) builds a citation graph from two layers:

- **OpenAlex reference lists.** Every library item with a DOI is looked up, 50 DOIs per request, keeping its list of
  referenced works and its retraction flag. A list is fetched again after 180 days, or when the item's DOI changes.
- **Key citations.** The extraction picks out each paper's key references with the sentence that cites them and how
  (builds on, contrasts with, uses a method from). Each string is matched to a DOI through Crossref: a printed DOI is
  looked up and checked, otherwise a bibliographic search's top hit is accepted only when the first author's surname
  and the year agree, and the volume and first page or the title agree too. Preprints and update notices are never
  accepted. An unmatched string is tried again after 90 days.

```mermaid
flowchart LR
    L[(Library items<br/>with DOIs)] --> OA[OpenAlex:<br/>reference lists]
    K[(Key citations<br/>in records)] --> CR[Crossref:<br/>string to DOI]
    OA --> G[(citations table:<br/>edges inside the library,<br/>plus DOIs outside it)]
    CR --> G
    G --> N1[Note: Cited by<br/>in this library]
    G --> N2[Note: key references<br/>linked to notes]
```

Edges join on the DOI, so an item without a DOI is never a target. The table is rebuilt from both caches on every
run. Each note's key references link to the cited paper's note when it is in the library, otherwise to Zotero or
doi.org, and each note lists the library papers that cite it, with how they cite it.

`zotwise refs status` reports coverage: items with a reference list, key citations resolved and unmatched, edges by
layer, retraction flags, and a signal line for papers whose key citations are mostly unmatched, which usually means
the bibliography was misread.

## Related in this library

Each note can end with a collapsed "Related in this library" block listing up to five papers, each with its reasons.

A paper's **profile** (title, concept names, core finding, relation to prior work, background) is embedded with
[SPECTER2](https://huggingface.co/allenai/specter2_base) and its proximity adapter, downloaded once from Hugging
Face at a pinned commit. Another library paper qualifies on either of two signals:

| Signal | Rule (defaults) |
|---|---|
| Similar content | Among the 10 most similar by cosine similarity, and at least 0.92 |
| Shared references | At least 5 shared OpenAlex references, and a coupling score (shared over the square root of both list lengths) of at least 0.1 |

Papers it cites or that cite it are left out, since the note already links those. Papers with both signals come
first, then by shared references, then by similarity. Each line says why: "shares 7 references", "similar content",
and up to three shared concepts.

`zotwise related compare` embeds every profile with SPECTER2 and with
[bge-base-en-v1.5](https://huggingface.co/BAAI/bge-base-en-v1.5) and writes the two top-five lists side by side,
which is how SPECTER2 and the thresholds were chosen.
