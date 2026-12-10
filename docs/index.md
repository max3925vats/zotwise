---
hide:
  - navigation
  - toc
---

# zotwise

**Your Zotero library, read paper by paper by Claude Code, checked against the PDFs and written into Obsidian as
notes and concept pages you can ask questions of.** Each week it extracts what you added, finds new papers worth
your time, and leaves a note in your vault saying what it did.

[Get started](getting-started.md){ .md-button .md-button--primary }
[What's different](highlights.md){ .md-button }

## What it does differently

<div class="grid cards" markdown>

-   **One session per paper, pinned skills**

    ---

    Every paper gets its own Claude Code session, run by a pinned skill. Each record names the skill version and
    model that wrote it.

    [:octicons-arrow-right-24: Ingest and extraction](how-it-works/ingest.md)

-   **Every claim has a quote and a page**

    ---

    Code then checks the record against the PDF: the wrong paper attached, a quote not on its page, numbers that
    do not match.

    [:octicons-arrow-right-24: Integrity checks](how-it-works/checks.md)

-   **Concept pages across the library**

    ---

    Concept names are merged as the same, broader or related. Each page gets a summary that cites its papers.

    [:octicons-arrow-right-24: Notes and concept pages](how-it-works/notes-and-concepts.md)

-   **Ask from the Claude app**

    ---

    Answers come from your library only, with a link on every claim, tested by a 20-question evaluation.

    [:octicons-arrow-right-24: Ask](how-it-works/ask.md)

-   **Equations re-read from page images**

    ---

    Equations the PDF text layer garbled are transcribed again from an image of their page.

    [:octicons-arrow-right-24: Equations](how-it-works/equations.md)

-   **Weekly discovery**

    ---

    Journal and topic feeds, Scholar Alerts, a score learned from what you save, and model triage, delivered as a
    discovery note in your vault.

    [:octicons-arrow-right-24: Discovery](how-it-works/discovery.md)

-   **Runs on a Claude subscription**

    ---

    Usage caps and waits are built in, so scheduled runs leave room for your own use. The Batch API is optional.

    [:octicons-arrow-right-24: Automation](how-it-works/automation.md)

-   **Citation graph and related papers**

    ---

    References resolved through OpenAlex and Crossref, and "related in this library" from SPECTER2 embeddings.

    [:octicons-arrow-right-24: References and related papers](how-it-works/references.md)

-   **A control panel on your Mac**

    ---

    An app shows what runs, what waits and why, and usage, and starts every task after a confirm step. A chat can
    look and dry-run too.

    [:octicons-arrow-right-24: The zotwise app](app.md)

</div>

## End to end

```mermaid
flowchart LR
    Z[(Zotero library)] -->|local API, read only| I[Ingest:<br/>one Claude Code<br/>session per paper]
    I --> J[(JSON record<br/>per paper)]
    J --> C[Integrity checks<br/>against the PDF]
    J --> R[References and<br/>related papers]
    C --> N[Paper notes and<br/>concept pages<br/>in Obsidian]
    R --> N
    J --> K[Concept merges,<br/>summaries, equations]
    K --> N
    N --> A[Ask from the<br/>Claude app]
    D[Discovery:<br/>feeds, score, triage] -->|discovery note| V[You save the<br/>papers you want]
    V --> Z
```

Nothing in the rendering step calls a model: notes and concept pages are built by code from the stored records,
so a change to the note format is a re-render, never a new extraction.

## Built with Claude Code

zotwise was built with [Claude Code](https://claude.com/claude-code), and it runs on it: the extraction,
concept, equation and triage steps are Claude Code sessions driven by the skills in this repository. See
[Acknowledgements](acknowledgements.md) for everything else it stands on.
