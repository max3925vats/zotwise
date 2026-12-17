# Changelog

## v0.1.0 (unreleased)

The first public release.

- Ingest: one Claude Code session per paper with the pinned `paper-extract` skill, a wrong-PDF gate, holds after
  repeated failures or refusals, parallel sessions and a Batch API route.
- Integrity checks of every record against its PDF, with calibration.
- Paper notes and concept pages rendered by code, concept merges with review, cited concept summaries and labelled
  explainers, equations transcribed from page images.
- A concept map: areas, groups and hubs as Obsidian index notes, grouped by code, named by the `map-concepts`
  skill, kept current at every render, with your edits in `data/concept_map.yaml` and regroups as proposals. A
  hub that shares too few papers with any group gets a second pass by meaning, from the cached Related vectors
  (`map_place_min_similarity`), and the map records which hubs were placed that way.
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
- Money and caps: a usage cap never sends work to the Batch API (only a real usage limit does, and only with a
  `*_fallback` switched on; `triage_fallback` is now off by default too), and a Batch API step of the weekly run
  skips the subscription gates but keeps its dollar cap. Refusal fallback sessions, triage trial arms and the
  `experiment consolidate`, `summaries` and `equations` sessions check the usage caps before each session
  (the experiments take `-H` and `-W`). The app starts the triage actions on the Batch API with a dollar total and
  warns in red when it is over the configured cap; Settings switch the Batch API fallbacks and edit the refusal
  model lists. Backlog spend is priced at the model that answered, and Batch API runs say their real wait
  (`api_batch_max_wait_hours`).
- `ingest --refused` without `-m` sends every refused paper to the first of `extract_refusal_models`, held or not
  (with `--no-fallback` it runs on the configured model).
  Triage's no-identifier flag uses the no-identifier cut's own test, so a paper with an arXiv, PubMed or other ID
  but no DOI is no longer flagged (store schema 14). `zotwise discovery explore note` writes a run's note
  from the store (Write note in the app).
- Exit codes: arguments refused are 2, argparse's own included; a dollar-cap stop is 3; a run that gives way to a
  scheduled run exits 0; an unstable Zotero read is 1 in `discovery add-ticked` and `discovery run` too;
  `zotero authorize` exits 2 when Zotero does not answer; consolidate, `map name` and `ask eval` exit 2 when
  `claude` is not on the PATH. The Sunday notification reads 5 as the held lock.
- Scripts: a discovery run typed or started from the app stops at a cap instead of waiting (only the launchd run,
  `--scheduled`, waits); a scheduled wait for the 5-hour window holds no lock and waits for one taken meanwhile;
  an empty helper output no longer ends a weekly or discovery run with no note or notification.
- `zotwise doctor` warns while `arxiv_mailto` is empty. After an update, restart the app that runs `zotwise mcp`.
- Honest dry runs and counts: `ingest rerun KEY -n` and `map name -n` are true dry runs (and `map name -n` is in the
  control catalogue), summaries and equations status leave held and open-batch items out of Due and show them on their
  own lines, and a Batch API wait is shared by all open batches. An unreadable corpus JSON is skipped and named
  while the database keeps its previous rows, and `logs slim --apply` takes both locks.
- New outcomes: `page_out_of_range` in checks (pages cited, none in the PDF) and `timed_out` for a control start whose
  short run hit its time limit. The weekly note names hand runs that overlapped the weekly run and counts rows citing
  pages the PDF lacks, the Sunday report has `no_run_row`, and the login check needs `loggedIn` true. The
  discovery run check probes arXiv and PubMed, status names the bar in use, `summary_min_papers` also sets the map's
  main hubs, ask search gives papers and concepts their own share, `pdf_pages` is paged, and the app uses system
  fonts.
- Stopping runs: a weekly run stopped by a signal (a logout, an unload, a stop from the app, Ctrl-C) passes it on
  to the step under way and writes its end line, its note and a notification; an auto run passes it on and writes
  its end line. Status, the app and
  `zotwise doctor` give `scripts/weekly_run.sh --now` to run it again. The schedule installs refuse with exit 5 while
  their run is going; `--force` stops it and waits for it to end. `zotwise --version` prints the version and commit,
  Settings in the app ends with its build line (`scripts/app_stamp.py` stamps it), backlog and backfill ranks count
  the papers they could not score (only an enriching rank marks them), and a start whose config fallback is on
  counts as paid in the app.
- Restarts and stops: a lock, a lock wait or a usage wait recorded before the Mac last booted, or whose process id
  now names a later process, reads as a dead run's, and usage wait lines name the waiting process, so a wait whose
  process is gone is over at once. Status says a chat server runs older code when the files under `src/` or
  `scripts/` changed since it started, uncommitted edits included; a commit to specs or docs alone does not count.
  Backlog triage and the alert rematch end cleanly on a signal (end line first, 30 seconds for the command, exit
  143, 129 or 130). Stop reasons read "a Stop from the app, a restart or logout, or the job was unloaded" and
  "Ctrl-C". An install with `--force` unloads first and writes the plist after, so a give-up leaves the old one.
  Ctrl-C during `zotwise control start --yes` ends the command it started. The login hint is `claude auth login`
  everywhere. A hand batch during the weekly run's wait no longer counts as the weekly run's.
- Robustness: a record with a wrong-shaped field (for example `concepts` as a list) is skipped and named by ingest,
  `zotwise all`, `index`, `hubs`, the corpus build and the embedding step instead of stopping them. Summaries and
  equations store a reply the refusal fallback sent straight on when a later run collects it, on either route.
  `experiment api` waits `api_batch_max_wait_hours` in all, not per batch. A consolidate proposal with a number
  for a name is dropped and named, and every consolidate run (one stopped at a usage cap before its session
  included) writes its run log line. An ingest stopped before its extractions writes its `interrupted` line.
- Discovery: backlog and backfill windows keep their stop point as a place in the window's ranking, so a re-rank
  under a new cold version resumes the papers that rank above it whatever the new scores' scale. An older zotwise
  no longer lowers the discovery store's schema number. A triage run whose usage-limit fallback finds no
  `anthropic` package still reports what its sessions judged, and refusals are counted for every resumed batch.
  Backlog notes record each note's items as soon as it is written, so a stop between notes repeats none.
