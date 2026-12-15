# Architecture

The design notes this was built from are private; this page describes the design.

## Components

```mermaid
flowchart TB
    CLI[zotwise CLI] --> ING[ingest]
    CLI --> REF[refs]
    CLI --> REL[related]
    CLI --> DB[db]
    CLI --> REN[render]
    CLI --> CHK[checks]
    CLI --> CON[consolidate]
    CLI --> MAP[map: concept map]
    CLI --> SUM[summaries]
    CLI --> EQ[equations]
    CLI --> DIS[discovery]
    CLI --> ASK[ask: mcp server]
    CLI --> DOC[doctor, logs, experiment]
    APP[zotwise app, chat] --> CTL[control: status,<br/>actions, jobs]
    CTL --> CLI

    ING & CON & SUM & EQ & DIS & MAP --> SES[Session runner:<br/>claude -p, isolated folder,<br/>usage caps, workers]
    ING & SUM & EQ & DIS --> BAT[Batch API route]
    REF & DIS --> NET[HTTP layer:<br/>per-host rates, retries]
    ING --> ZOT[Zotero client:<br/>local API]
    DIS -->|ticked papers only:<br/>new items, local API| ZOT
```

| Package | Role |
|---|---|
| `src/zotwise/ingest/` | The ingest driver, queue, wrong-PDF gate, state database and run log |
| `src/zotwise/zotero/` | The Zotero inventory through the local API, and the one write: ticked papers as new items |
| `src/zotwise/render/` | The renderer: index, paper notes, concept pages; no model calls |
| `src/zotwise/checks/` | Integrity checks of records against their PDFs, and calibration |
| `src/zotwise/refs/` | Reference resolution and the citation graph |
| `src/zotwise/related/` | Embeddings and related papers |
| `src/zotwise/db/` | The corpus database |
| `src/zotwise/consolidate/` | Concept merges and their review |
| `src/zotwise/summaries/` | Concept summaries and explainers |
| `src/zotwise/equations/` | The equations fill pass |
| `src/zotwise/conceptmap/` | The concept map: grouping hubs, naming groups, placing new hubs, regroup proposals |
| `src/zotwise/ask/` | The MCP tool server (reads the library; writes only a saved answer and the outside-citations cache) and the ask evaluation |
| `src/zotwise/discovery/` | Feeds, candidates store, enrichment, scoring, cuts, triage, the discovery note and its ticked papers, explore runs, Scholar Alerts, backlog and backfill |
| `src/zotwise/net/` | The shared HTTP layer for references and discovery |
| `src/zotwise/experiment/` | Repeated runs for comparing skills, models, inputs and routes |
| `src/zotwise/doctor/`, `logs/` | Install checks; log sizes and transcript slimming |
| `src/zotwise/control/` | The status snapshot, the action catalogue, jobs, and the control tool server for a chat |
| `src/zotwise/config_file/` | `zotwise config`: show, change one value, start from the template |
| `app/` | The zotwise app, one HTML file published as a Claude artifact |
| `skill/` | The pinned skills |
| `scripts/` | The weekly, discovery and nightly collect runs, the usage-aware batch runner, shared preconditions |

## Data flow

```mermaid
flowchart LR
    Z[(Zotero)] -->|inventory| INV[(inventory.json)]
    INV --> Q[Queue]
    Q -->|session| J[(records)]
    J --> IDX[Index: concepts,<br/>merges, note names]
    J --> CHK[(checks)]
    J --> SUM[(summaries)]
    J --> EQF[(equation fills)]
    INV & J --> REFS[(citation graph,<br/>reference caches)]
    J --> EMB[(embeddings)]
    IDX & CHK & SUM & EQF & REFS & EMB --> CDB[(corpus.sqlite)]
    CDB --> NOTES[Notes and<br/>concept pages]
    IDX --> CMAP[(concept_map.yaml)]
    CMAP --> MAPN[Map notes]
    CDB --> MCP[zotwise mcp]
```

The records are the source of truth for what was extracted. Everything to their right can be rebuilt from them,
Zotero and the caches. Rendering is skipped when a fingerprint of all its inputs has not changed.

## Sessions and routes

A model step builds a folder of inputs, starts a Claude Code session in its own working folder in the system temp
folder (outside the repository, so no instruction file of the repository reaches it) with a copy of the pinned skill, and reads back one output file. The session gets only the tools the skill needs, no user settings,
plugins or MCP servers, and a pinned model and effort. Code validates the output before storing any of it. On the
Batch API route the same inputs go as one Message Batches request per item, with the skill as a cached system
prompt.

Before each session starts, the runner reads current subscription usage and starts nothing at a cap. With more than
one worker, sessions run on threads and only the main thread writes to the stores.

## Two locks

| Lock | Guards |
|---|---|
| `data/library.lock` | The library's stores, the records, and the vault's paper and concept folders |
| `data/discovery.lock` | The candidates store and the Discovery folder |

A run needing both takes the library lock first, so two runs can never wait on each other. Status commands and
dry runs take neither. A lock whose process has died is cleared; every take and release is logged.

## What is never written

- **Zotero**, its database and its storage folder, with one exception: the library client sends GET requests
  only, and PDFs are read from copies. The exception is papers you tick in a weekly Discovery note, which are
  created as new items (and their collection, when missing) through the local API; nothing in Zotero is ever
  changed or deleted.
- **The briefing folder** (`briefing_concepts_dir`), which belongs to other tools: only its file names are read,
  for "See also" links.
- **An existing extraction record**: a new extraction of the same paper is a new file under a new skill version or
  moves the old one aside first.
- **Your Notes zone** in any note, and any frontmatter key the renderer does not own.
- **Your mail**: Scholar Alerts are read with read-only IMAP commands; nothing is marked read, moved or deleted.
