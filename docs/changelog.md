# Changelog

## v0.1.0 (unreleased)

The first public release.

- Ingest: one Claude Code session per paper with the pinned `paper-extract` skill, a wrong-PDF gate, holds after
  repeated failures or refusals, parallel sessions and a Batch API route.
- Integrity checks of every record against its PDF, with calibration.
- Paper notes and concept pages rendered by code, concept merges with review, cited concept summaries and labelled
  explainers, equations transcribed from page images.
- A concept map: areas, groups and hubs as Obsidian index notes, grouped by code, named by the `map-concepts`
  skill, kept current at every render, with your edits in `data/concept_map.yaml` and regroups as proposals.
- A citation graph from OpenAlex and Crossref, and related papers from SPECTER2 embeddings and shared references.
- `zotwise mcp`, a read-only tool server for asking questions from the Claude app, with the `ask-library` skill
  and an evaluation.
- Weekly discovery from journal, author, topic, Europe PMC, preprint, Scholar Alerts, Semantic Scholar, citation and
  keyword feeds, a learned score, read-or-not model triage and a discovery note whose tick boxes add papers to
  Zotero through its local API. Reference collections that discovery ignores, a bulk-import warning, the
  highest-scored passed-over papers in a collapsed list, and live progress lines during the run.
- The weekly and discovery scheduled runs, each at a day and time you set, usage caps and waits, two writer locks, an opt-in refusal fallback,
  `zotwise doctor` and `zotwise logs`.
- Explore runs (`zotwise discovery explore`): older papers around a collection or recent additions, the citers and
  similar papers of its journal articles, with an estimate first, classics' citers skipped, a note per run with
  tick boxes, and triage that keeps clear of the weekly run. A nightly collect run that fetches and scores without
  triage. Batch API runs poll every `api_batch_poll_minutes` (`--poll-minutes`).
- `zotwise discovery note` writes or refreshes the weekly note from the stored verdicts, with no network or model.
  A discovery run by hand stops at a usage cap (exit 3) instead of waiting; only the scheduled run waits. Every
  discovery dry run, explore and Scholar Alerts included, writes nothing. A version render needs both other
  folders, config backups go to `<data_dir>/config-backups/`, and arXiv gets its own contact address
  (`arxiv_mailto`).
- One set of exit codes for every command: 3 for a usage cap or limit everywhere (consolidate, `map`, `ask eval`
  and the experiments included) and 5 for a lock another run holds.
- `zotwise doctor --no-zotero` skips only the Zotero checks and shows them as skipped (`--offline` still works).
  Every command is in `--help`, model work marked; `control actions` marks network and paid actions. The weekly
  note says when each usage reading was taken and what the Batch API spent. `scripts/weekly_run.sh --now` typed in
  a terminal checks the usage caps before it starts, and the discovery check probes Zotero without opening it.
