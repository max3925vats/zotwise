# Changelog

## v0.1.0 (unreleased)

The first public release.

- Ingest: one Claude Code session per paper with the pinned `paper-extract` skill, a wrong-PDF gate, holds after
  repeated failures or refusals, parallel sessions and a Batch API route.
- Integrity checks of every record against its PDF, with calibration.
- Paper notes and concept pages rendered by code, concept merges with review, cited concept summaries and labelled
  explainers, equations transcribed from page images.
- A citation graph from OpenAlex and Crossref, and related papers from SPECTER2 embeddings and shared references.
- `zotwise mcp`, a read-only tool server for asking questions from the Claude app, with the `ask-library` skill
  and an evaluation.
- Weekly discovery from journal, author, topic, Europe PMC, preprint, Scholar Alerts, Semantic Scholar, citation and
  keyword feeds, a learned score, model triage and a discovery note.
- The weekly and discovery scheduled runs, each at a day and time you set, usage caps and waits, two writer locks, an opt-in refusal fallback,
  `zotwise doctor` and `zotwise logs`.
