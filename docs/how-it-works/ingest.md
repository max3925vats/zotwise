# Ingest and extraction

`zotwise ingest` turns the Zotero items that are due into extraction records, one Claude Code session per paper,
then resolves references, updates embeddings and renders the notes.

```mermaid
flowchart TD
    A[Take the library lock] --> B{Zotero answers?}
    B -->|no| B2[Stop, exit 2]
    B -->|yes| C[Refresh the inventory<br/>from the local API]
    C --> D[Queue: eligible items<br/>not yet extracted]
    D --> E[Wrong-PDF gate:<br/>DOI or title on pages 1-2]
    E -->|held| H[Held, no session spent]
    E -->|passes| F[One session per paper]
    F --> G{Record valid?}
    G -->|yes| O[(data/out/version/key.json)]
    G -->|no| I[_invalid/, failure counted]
    O --> R[References, embeddings]
    R --> N[Render notes and concept pages]
```

## What is eligible

An item enters the queue when all of these hold, checked in this order:

1. Its type is a journal article, conference paper, preprint, report, magazine article or book section, or it
   carries the tag `extract` (both lists are settings).
2. It has exactly one PDF file attachment, and the file exists in Zotero storage.
3. Its PDF is not shared with another item.
4. It has no valid record yet, is not held after repeated failures or refusals, and is not held as the wrong PDF.

The queue runs in the order you give with `--items`; otherwise by your `priority_collections`, then newest added
first. `scope_collections` or `--collection` limits which items are extracted; notes, concept pages and the
database still cover every paper already extracted.

## One session per paper

Each paper runs in its own working folder in the system temp folder, with a copy of the PDF and a copy of the
pinned `paper-extract` skill. The folder is outside the repository on purpose: Claude Code reads the instruction
files of every folder above its working folder, and a skill run should read none of zotwise's own. The session is
started with:

- the pinned model and effort (`model`, `effort`), never Claude Code's defaults;
- only the tools the skill needs: reading files and writing the record, no shell;
- no user settings, plugins, hooks or MCP servers (`--setting-sources project --strict-mcp-config`).

The skill reads every page of the PDF and writes one JSON record: bibliographic fields, the core finding,
background and novelty, methods, conditions, results with a verbatim quote and a "PDF p. N" location each,
parameters, equations, figures and tables, materials, assumptions, limitations, open questions, concepts and key
citations. Its `source` block names the skill version, the model, the PDF's SHA-256, the item key and when it was
written.

## When a record is kept

Code keeps the record only when it parses, carries the right item key, passes the schema check, carries the exact
PDF hash it was given, and comes from a session whose reads covered every page. A record from a session where the
service served a model other than the one requested is kept but flagged as a model mismatch.

| Outcome | What happens |
|---|---|
| ok | The record moves to `data/out/<skill version>/` |
| model mismatch | Kept, listed by `zotwise ingest status` |
| failed | Moved aside; the paper is held after its second failure |
| refused | The model declined on safety grounds; held after the third refusal on that model. See [refusal fallback](automation.md#refusal-fallback-opt-in) |
| usage limit | Nothing stored; the paper stays queued for the next run |

A run stops after three failures in a row.

An unreadable corpus JSON never stops the render: its note is left as it is, the file is named in the log and the
summary, and the render line says how many such records there were and that their concepts were "kept from the
database". Until the file is fixed the corpus database keeps that paper's previous rows and the index and hubs keep
its concepts and hub rows from them, so no hub it carried is deleted or parked. A paper gone from Zotero is the
exception: it leaves the corpus database, index and hubs like any gone paper, whatever its JSON says.
A JSON that parses but has a field of the wrong shape (a hand edit that left `concepts` a list, say) is treated the
same way by the whole render, `zotwise all`, `index` and `hubs` included: the file is named with "a field has the wrong
shape", its note is left as it is, the paper keeps its previous database rows and its concepts and hub rows from
them, and one such record never fails the render or the build.
A paper the corpus database never had (a first extraction that will not parse) is left out of the database, the
index and the hubs; the database build then stores no corpus fingerprint, so the next build tries it again (every ingest builds the
database again while its last build skipped a record, even with nothing else changed), and
the weekly run note says `corpus database incomplete`. Every build that skips records, and the first complete build
after one, writes a `corpus-db` line to `data/run_log.jsonl` with the skipped keys (none once it is complete),
whichever command built it: ingest, `zotwise all` or a hand `zotwise db build`. The weekly note reads its records
from those lines. `zotwise db status` names the records the last build skipped until the next build, so a JSON fixed
since still shows there until then.
`zotwise render <path to one JSON>` on a record that will not parse, or has the wrong shape, renders nothing and
exits 1. A Batch API run waits at most `api_batch_max_wait_hours` in all for its open batches, not per batch; if the key
is rejected while polling, the run stops with the reason and the next run collects the open batches. In the summary,
the changed-PDF papers said to be queued again are only those in this run's queue.

## Useful commands

```bash
zotwise ingest -n                 # the queue and the holds; writes nothing
zotwise ingest -l 5               # extract up to five papers, then render
zotwise ingest -k KEY1 KEY2       # these items only, in this order
zotwise ingest status             # skill versions, failures, refusals, holds, mismatches
zotwise ingest release KEY        # clear a false wrong-PDF hold for the paper's current PDF
zotwise ingest --refused -n       # refused papers that could be tried again
```

## Inputs other than the PDF

`extract_input` can give sessions the item's [Docling](https://github.com/docling-project/docling) Markdown
instead of the PDF (`md`), or the Markdown plus a PDF of only its figure and table pages (`mixed`). The Markdown
must be a Zotero attachment of the item whose frontmatter carries its `zotero_key`, as
[zotero-docling](https://github.com/max3925vats/zotero-docling) writes. An item without one, or a `mixed` item
whose figure and table pages are most of the paper, is extracted from the PDF. These modes use two experimental
skills (see [Skills](../skills.md)). PDF input is the default and the recommended one: the
[extraction input test](../findings.md#extraction-input-test) found Markdown alone captured fewer parameters,
results and equations.

## Routes

Every extraction runs as a subscription session by default (`extract_route = "subscription"`). The `batch_api`
route sends one Message Batches request per paper instead, paid from API credits, priced before it is sent and
capped per run. See [Automation](automation.md#routes).

A dry run of the `batch_api` route reads, in place, each queued PDF whose page count is not known yet to count its
pages (one already counted is only sized), and runs the attachment gate on every queued PDF that is not MIME-wrapped
(nothing is copied or changed on disk), so it takes a moment on a long queue. A MIME-wrapped file is sized by the
repaired bytes the run would send and priced rather than gated, and a paper whose request would be over the Batch
API's size limit is listed as not sent.
