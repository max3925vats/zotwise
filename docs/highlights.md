# What's different

Most tools that turn papers into notes either summarize a paper in one pass or index its text for search. zotwise
does something narrower and stricter: it extracts a fixed set of fields from each paper, ties every claim to a quote
and a page, checks those against the PDF with code, and only then renders notes. The sections below take each
selling point in turn: the problem, what zotwise does, and where to read more.

## One session per paper, run by pinned skills

**The problem.** A long chat over many papers mixes them up, and a prompt that changes quietly makes last month's
notes incomparable with this month's.

**What zotwise does.** Each paper gets its own Claude Code session with a fresh working folder, a copy of the PDF
and nothing else: no user settings, no plugins, no MCP servers, no shell. The session runs a skill copied from a
pinned folder in this repository; each pinned folder names the release tag and commit it came from, and
`zotwise doctor` checks that the folder's content hash still matches that release. The record the session writes
names the skill version and the model, and the run's own database also keeps the effort and the models the
service actually used, so a record written by an unexpected model is flagged.

```mermaid
flowchart LR
    Q[Queue from Zotero] --> S1[Session: paper 1]
    Q --> S2[Session: paper 2]
    Q --> S3[Session: paper N]
    S1 --> V{Valid record?<br/>right item, right PDF hash,<br/>every page read}
    S2 --> V
    S3 --> V
    V -->|yes| O[(Record kept,<br/>names skill and model)]
    V -->|no| X[Set aside, paper retried later]
```

[Ingest and extraction](how-it-works/ingest.md) · [Skills](skills.md)

## Every claim carries a quote and a page, and code checks them

**The problem.** A model can attach the right summary to the wrong PDF, paraphrase a quote, or copy a number wrong,
and a fluent note hides all three.

**What zotwise does.** Every result row in a record carries a verbatim quote and a "PDF p. N" location. Code then
reads the PDF itself:

| Check | What it asks | Outcome when it fails |
|---|---|---|
| Right paper | Is the item's DOI, or its title, on PDF pages 1 and 2? | `title_not_found`: the paper is held before any session is spent |
| Quote on its page | Is the quote on the page it cites (or a neighbour), above a fuzzy-match score? | `not_found` |
| Numbers | Are the quote's numbers inside the matched span, or a parameter's value anywhere in the PDF? | `number_mismatch` |
| Readable page | Does the page have enough real text to check at all? | `not_verifiable`, never a false failure |
| Duplicates | Do two items share a DOI or the same PDF file? | `duplicate_content` |

The thresholds were set by calibration on a real library, and `zotwise check calibrate` measures them again on
yours.

[Integrity checks](how-it-works/checks.md) · [Findings](findings.md#integrity-checks)

## Concept pages across the whole library

**The problem.** Fifty papers name the same idea six ways, and a folder of paper notes never tells you what the
library as a whole says about it.

**What zotwise does.** Each extracted concept gets a page. A separate pass decides, for the whole vocabulary at
once, which names are the same concept (merged, the others kept as aliases), which is a kind of which (broader and
narrower), and which only look alike (related). Confident decisions apply at once; the rest wait for you in
`zotwise merges review`. A concept with three or more papers then gets a summary that may cite only its own
papers, every sentence with a citation, plus a background explainer clearly labelled as general knowledge.

```mermaid
flowchart LR
    V[Concept names<br/>from every record] --> P[Consolidate pass]
    P -->|high confidence| M[(Merges file)]
    P -->|medium, low| RV[Your review]
    RV --> M
    M --> H[Concept pages:<br/>aliases, broader, narrower,<br/>related, often with]
    H --> S[Summary citing its papers<br/>+ labelled background]
```

[Notes and concept pages](how-it-works/notes-and-concepts.md)

## Ask from the Claude app, answered from the library only

**The problem.** A chat model answers from what it already knows and invents citations that look right.

**What zotwise does.** `zotwise mcp` is a tool server for the Claude desktop app: SQL over the corpus
database, full-text search, paper notes, concept pages, the citation graph and, when a note is not enough, the PDF
pages themselves. It reads the library and writes only a new note when asked to save an answer, and its cache of outside citations. Every tool hands
back a ready-made citation link, and the `ask-library` skill copies those links and never writes its own. General knowledge, when used at all, is labelled as background. A 20-question
evaluation checks every link in every answer against what the tools returned.

[Ask](how-it-works/ask.md) · [Findings](findings.md#ask-evaluation)

## Equations re-read from page images

**The problem.** PDF text layers turn equations into soup, and an extraction that cannot read one leaves it empty.

**What zotwise does.** A later pass takes each empty equation that names its page, renders that page as an image
and asks a session to transcribe it into LaTeX. Answers are checked for balanced braces and environments, stored
with a confidence, and shown on the note with a line saying they came from the page image.

[Equations](how-it-works/equations.md) · [Findings](findings.md#equations-fill)

## Weekly discovery, delivered to the vault

**The problem.** New papers arrive through a dozen channels, and most of them are not for you.

**What zotwise does.** Once a week (Sunday morning by default) it reads journal tables of contents through
Crossref, OpenAlex topics and authors, Europe PMC queries, preprint servers, your Google Scholar Alerts (read-only over IMAP), Semantic Scholar
recommendations and new papers citing your recent additions. It scores each candidate by similarity to your
library, learns a better score from what you save, and asks a model to judge the ones above the bar. The result is
one note in your vault: papers worth reading and preprints, each with a one-line reason, links to the concept
pages it bears on and a tick box that adds it to Zotero.

```mermaid
flowchart LR
    F[Feeds] --> E[Enrich through OpenAlex]
    E --> SC[Score against<br/>your library]
    SC -->|above the bar| T[Model triage:<br/>read or not]
    T --> N[Discovery note<br/>in the vault]
    N -->|you save to Zotero| L[Labels]
    L -->|learned score| SC
```

[Discovery](how-it-works/discovery.md)

## Runs on a flat subscription, with caps built in

**The problem.** Unattended model runs either burn through a usage allowance or need an API budget.

**What zotwise does.** Every model step runs as Claude Code sessions on your Claude subscription by default.
Before each session it reads your current usage; at a cap it starts nothing new. Scheduled runs wait out the
5-hour window and stop at the weekly cap you set, leaving the rest of the week for your own use. Each step can be
moved to the Anthropic Batch API instead, with a dollar cap per run, once a trial shows the same quality.

[Automation](how-it-works/automation.md)

## A citation graph and "related in this library"

**The problem.** A note about one paper rarely tells you which other papers in your own library it builds on or
resembles.

**What zotwise does.** References are resolved through OpenAlex reference lists and, for the key citations the
extraction picked out, Crossref, giving a citation graph inside your library. Each note lists the papers that cite
it. Related papers come from two signals: SPECTER2 embeddings of each paper's profile, and shared references.

[References and related papers](how-it-works/references.md)
