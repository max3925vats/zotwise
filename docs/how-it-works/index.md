# How it works

zotwise is one Python package with one command, `zotwise`. It reads your Zotero library, runs model steps as
Claude Code sessions (or, if you choose, Anthropic Batch API requests), keeps everything it learns in files and
SQLite stores on your machine, and renders Markdown into your Obsidian vault with plain code.

```mermaid
flowchart TB
    subgraph Sources
        Z[(Zotero<br/>local API, read only)]
        W[Crossref, OpenAlex,<br/>Semantic Scholar, Europe PMC,<br/>arXiv, PubMed, Scholar Alerts]
    end
    subgraph Model steps
        X[Extraction]
        CO[Consolidate]
        SU[Summaries]
        EQ[Equations fill]
        TR[Discovery triage]
        MN[Map naming]
    end
    subgraph Stores in data/
        J[(JSON record<br/>per paper)]
        ST[(state.sqlite)]
        CDB[(corpus.sqlite)]
        SIDE[(checks, summaries,<br/>equation fills,<br/>caches)]
        DS[(discovery.sqlite)]
    end
    subgraph Vault
        PN[Paper notes]
        HB[Concept pages]
        MP[Concept map notes]
        DN[Discovery and<br/>weekly notes]
    end
    Z --> X --> J
    J --> CO & SU & EQ
    CO & SU & EQ --> SIDE
    W --> ST
    J & ST & SIDE --> CDB
    CDB --> PN & HB
    CDB --> MN --> CM[(concept_map.yaml)] --> MP & HB
    W --> DS
    DS --> TR --> DS --> DN
    CDB --> ASK[zotwise mcp:<br/>ask from the Claude app]
```

## The stores

| Store | What it holds | Who writes it |
|---|---|---|
| Zotero | Your papers, their metadata and PDFs | You. zotwise only reads it, through Zotero's local API, and reads PDFs from copies |
| `data/out/<skill version>/<item key>.json` | One extraction record per paper; the newest skill version wins | Extraction sessions (an existing record is never overwritten) |
| `data/state.sqlite` | The ingest queue's memory: items, extractions (model, effort, the models actually served), holds, failures, refusals, and the citation graph | Ingest and `refs resolve` |
| `data/corpus.sqlite` | Everything the notes and the ask tools read, in one database: papers, authors, concepts, results, parameters, equations, figures and tables, key citations, related papers, concept links and summaries, full-text indexes | `zotwise db build`, rebuilt from scratch each time and swapped in only when its own checks pass |
| `data/checks.sqlite`, `summaries.sqlite`, `equation_fills.sqlite` | Integrity check outcomes, concept summaries and explainers, equation transcriptions; the summaries and equations stores add a `route` column the first time a Batch API row is written (empty on subscription rows) | The matching steps |
| `data/refs/`, `data/embeddings/` | OpenAlex and Crossref caches, embedding vectors | References and related papers |
| `data/discovery/discovery.sqlite` | Candidate papers from the feeds, their scores, verdicts and labels | Discovery |
| The vault | Paper notes, concept pages, saved answers, the weekly and discovery notes | The renderer and discovery; you write inside each note's Notes zone |

The state database, the corpus database and the side stores are derived: the JSON records, Zotero and the caches
are enough to build them again.

## Two kinds of steps

**Model steps** start Claude Code sessions: extraction, consolidate, summaries, equations fill, map naming and discovery triage.
Each runs a pinned skill in its own working folder, writes a file of structured output, and code validates that
output before anything is stored.

**Code steps** never call a model: the integrity checks, reference resolution, embeddings, the corpus database,
rendering and the ask tool server. A change to how notes look is a re-render from stored data.

## The pages in this section

- [Ingest and extraction](ingest.md): from a Zotero item to a validated JSON record.
- [Integrity checks](checks.md): the record against its PDF.
- [Notes and concept pages](notes-and-concepts.md): rendering, concept merges and summaries.
- [The concept map](concept-map.md): areas, groups and hubs as index notes.
- [Equations](equations.md): empty equations transcribed from page images.
- [References and related papers](references.md): the citation graph and similar papers.
- [Ask](ask.md): the tool server and the `ask-library` skill.
- [Discovery](discovery.md): new papers each week.
- [Explore](explore.md): older papers around a collection or your recent additions, on demand.
- [Automation](automation.md): the scheduled runs, usage caps, routes, parallel sessions and locks.
