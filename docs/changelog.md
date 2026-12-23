# Changelog

## Unreleased

### Added

- `zotwise discovery add-ticked` names the ticked lines it leaves alone, by note and title, with the reason: no one
  stored paper matches, the hidden tag is gone, or the mark was typed by hand. The weekly run's note and the app show
  how many (`discovery.ticked_left` in the control status, an added field).
- Backlog and backfill notes have tick boxes: `zotwise discovery add-ticked` and the weekly and discovery runs add the
  papers ticked there to Zotero, as from a weekly note. `zotwise discovery backlog notes --add-boxes` (and `backfill
  notes --add-boxes`) gives the papers already listed a box, once, after copying the notes; `-n` counts them. Both are
  in the app under All tasks.
- `Backlog.md` and `Backfill.md` in the Discovery folder are an index of those notes: per concept, by area of the
  concept map, how many papers are unticked and how many are ticked and waiting to be added.
- `zotwise doctor` warns when the installed Claude Code is older than a configured model needs (Opus 5.6 needs
  2.1.354), the refusal fallback lists included, with the fix `claude update`.
- The control status counts the papers per extraction model (`corpus.papers.extracted_by_model`) and those one model
  refused and another, not the configured one, extracted (`refused_then_extracted_elsewhere`); both are added fields.
- The dashboard's Now strip names the last zotwise command that took a lock, wherever it was started:
  `Last: Consolidate 2 h ago, ok`, or the scheduled or batched run that started it (`Last: Scheduled ingest 40 min
  ago, ok`), with `stopped` in amber and `failed` in red; a click opens History. The control status gives it as
  `runs_history.last`, read from the lock history (an added field; the schema stays 2). A lock held by a command
  typed in the terminal shows that command in plain words, not `library lock held`.

- Every zotwise command ends its run log in `data/logs/runs/` with `exit: N`, its exit code, also on a signal
  (128 plus the signal) and an exception (1). History reads a command typed in the terminal from that line, so one
  that exits 1 without an exception is an error, no longer finished; older logs are read as before.

- The app's History lists every run, not only the latest weekly, discovery and auto runs: a command typed in the
  terminal shows as well as a control job (a job once). On top, `Scheduled ingest`, `Scheduled discovery` and
  `Nightly discovery collect` with their next start (`not installed` in amber). Below, one group per kind (Batched
  runs, Consolidate, Summaries and equations, Triage, Checks and map, Other), each showing its latest run with the
  rest behind `Show all N`. Every `scripts/auto_run.sh` run is a `Batched run · <command>`, and runs a runner started
  say `in Scheduled ingest` or `in Batched run · summaries`. Dry runs, read-only commands and experiments are left
  out. The control status gives the list as `runs_history` (an added section; the schema stays 2).

- A discovery run or nightly collect where some feeds fail and the others finish is partial, a good run: outcome
  `partial: <feeds>`, `feeds partial (europepmc failed)` in its outcome line, exit 0. The weekly window moves, and
  every reader of the last run (the window, the nights taken up, the learned fit's week, the backfill boundary, the
  hand-stop line) takes it. Only a run where every feed failed stays `failed` and exits 1. Old rows are not
  rewritten.
- The Scholar alert feed keeps its own collected-through day like the other dated feeds, and a failed feed with no
  day yet gets the start of the window it was asked for, so a partial run never loses a failed feed's days.
- Each feed counts its failed runs in a row (`feed_failures:<feed>`, nightly and weekly together, reset when it
  finishes); at two, one notification names the feed and its collected-through day.
- The nightly collect's line reads `collect: partial (<feed> failed): ...` for a partial night, which resets the
  failed-night count. The control status gives a partial run's failed feeds (`feeds_partial`, and a `result_why`
  such as `Europe PMC failed; asked again next run`), each dated feed's collected-through day
  (`discovery.collected_through`), and the night's `partial`, `state` and `result_why`. The app shows these in
  amber: a partial run's why in History, a partial last night and a feed over a week behind on the Schedules page.

- `zotwise discovery tidy [-n]`: the discovery store trims itself at the end of every real discovery run. It drops
  retired score versions, the rematch cache's duplicate match records and parsed alert emails after
  `alerts_raw_keep_days` (30). Below-bar papers never judged become seen records after `discovery_slim_after_days`
  (183): known, so never new again, but without their text or vector. A new weekly Scholar Alert brings one back.
  A paper whose only score rows are under a retired version is scored again under the score in use first, from
  its cached vector (no network, no model load), so the tidy never leaves a paper with no score; the summary
  line says how many were re-scored and how many kept their rows for want of a cached vector.
- `zotwise discovery compact` gives the freed space back to the disk, and the app has a Compact task with a plain
  confirm.
- `zotwise discovery alerts fetch --again --since D --until D` brings back alert emails the tidy deleted.
- `zotwise zotero inventory --if-changed` retakes the Zotero snapshot only when the library version moved. The app
  runs it before each refresh, so "waiting" no longer goes stale.
- The app's Corpus card has three rows: library, next model work, and the three discovery triage piles. Below them
  are a footer of ages, a store line under More, and new status fields (`lookback_to_triage`, `backlog_to_triage`,
  `discovery.store`, `store_file_mb`, `free_inside_mb`, `weekly_max_papers`, `inventory_version`).

- Every run in the status's last runs and every control job has a `result` (`running`, `finished`, `stopped` or
  `error`) and a short `result_why` (`weekly usage cap`, `stopped by SIGTERM`, `exit 2`), read from end lines,
  exit codes and outcome parts. They are in `zotwise control status --json`, the chat's `status` tool and the
  field meanings. The app's History dot beside each run follows them: green finished, amber stopped, red error,
  the accent colour while running, with the reason on hover.

### Changed

- Triage gives way to a weekly run in progress instead of to a fixed window (30 minutes before its start to 12 hours
  after): it can run right up to the weekly run and again as soon as that run ends, and a weekly run started by hand or
  late counts too. Backlog and backfill triage and a trial arm finish the batch under way, wait, and go on by
  themselves; the screens show them as running, `waiting for the weekly run`. Explore triage, the ask eval and the
  PaperQA bench's index use the same check.
- The lines `scripts/auto_backlog.sh` writes to `data/auto_run.log` carry its process id (`[pid 4242]`), so they are
  never taken for those of a weekly run writing there at the same time.
- The weekly run renders the notes right after consolidate applied merges, so a concept a merge made due gets its
  summary in the same run instead of a week later.
- The weekly run waits up to 30 minutes for the locks before adding the ticked papers
  (`zotwise discovery add-ticked --lock-wait MINUTES`, new); typed by hand without it, a held lock still stops the
  command at once.
- A tick on a preprint that was later merged into its published version adds the published version. A line's tag is now
  checked against its DOI link, so a number the store gave to another paper since can never add that other paper. The
  index of the backlog and backfill notes counts such a line as its published version too.
- Only zotwise's exact marks count as handled: words like "already in Zotero" in a title, or in your own note on the
  line, no longer switch a tick off.
- Claude Code's limit message is recognized whatever window it names ("You've hit your weekly limit"), also when no
  `rejected` event comes with it: the run stops and the paper stays queued, no longer counted as failed.
- A preprint and its published version, both ticked before the same run, are added to Zotero once: the second line reads
  `already in Zotero`. Before, both were added.
- An unticked paper in a backlog or backfill note is never taken as one you did not want: only a weekly note's listing
  makes an `unsaved` label, 28 days after that note. The next `discovery labels sync` deletes such labels it already
  made and says how many.
- Claude Opus 5.6 (`claude-opus-5-6`) is the default model of consolidate, summaries, equations, the concept map's
  names and the ask evaluation, and the extraction model in the config template. It costs the same as Opus 5.5 and
  needs Claude Code 2.1.354 or later. Nothing already made is redone. The Batch API price table has it.
- `ingest --refused` without `-m` starts each paper on the first of `extract_refusal_models` that has not refused it
  and goes on down the list in the same run (it sent every paper to the first listed model); a paper every listed
  model refused goes to the last one. With `-m` naming a listed model, refusals go on below it, never back up.
- The retry commands in `summaries status` and the weekly note name the first listed model that has not refused the
  concepts; the weekly note ignored `summary_refusal_models` before.
- The dashboard's `on another model` count is now `on a fallback model`: papers one model refused and another, not
  the configured one, extracted, with the papers per model on hover. Changing `model` no longer counts the whole
  library. The refused-papers list follows the same rule and shows each paper once.
- Consolidate sessions may also run `cd` before their read-only searches, which newer Claude Code versions can ask a
  rule for.
- The Now strip's Last line passes over the app's background Zotero snapshot check, so the run before it shows. That
  check now holds the library lock as `zotero inventory --if-changed`; a `zotero inventory` typed in the terminal
  keeps `zotero inventory` and still shows.
- History keeps the scheduled runs on top and puts the six kind groups behind one `More runs` fold, closed until
  opened once.
- The scheduled runs have the History names everywhere: `Scheduled ingest` (was Weekly run), `Scheduled
  discovery` (was Discovery run), `Nightly discovery collect` and `Batched run · <command>` (was Auto run), on the
  Now strip, Setup's schedules, the Control tiles and task titles, the menu bar item, the help texts, the
  notifications (`Scheduled ingest: 6 papers, 2 summaries, 1 refused`) and the weekly note's heading. Scripts,
  plists, commands and the weekly note's file name (`Weekly run YYYY-MM-DD.md`) keep their names.
- A consolidate run's Revert is on its row in History's Consolidate group, and a run taken back out reads
  `reverted`; the separate Consolidate runs card is gone. The Regroup proposal card is gone too: a waiting proposal
  shows under the corpus card's More and is accepted or rejected in the terminal, and Propose regroup moved from the
  everyday Concepts tasks to All tasks.
- The app's usage card shows bars like Claude's own usage page instead of rings: `Resets <time>`, the percentage
  with the reading's age, a tick at the weekly run's cap and a "now" marker for how far into the window you are.
  The reading is still the newest session log's last usage line; nothing new is fetched.
- The Corpus card colours its numbers by one rule (green done, accent queued, amber needs you, teal information;
  zero plain), drops the "uses your usage" tag, and splits More into Concept map, Extraction and Discovery store
  blocks. The look-back pile is called explore on screen, and its separate More line is gone (its hover moved to
  the store line's explore part). The footer is one quiet line, `Built · Rendered · Zotero read`, with any age
  over a day in amber. Its values are upright in the normal UI font, a shade darker than the italic labels.
- A weekly step that exits 1, 2 or 4 now fails the run (`end: failed (<step> exited N)`, a failed note and
  notification, result `error`) instead of reading stopped. A consolidate the session refused partway still
  reads stopped (why `consolidate refused partway`), old records included. Control jobs that hit a usage cap or a held lock read
  `stopped at a usage cap` and `stopped: another run holds the lock`.
- The app no longer scrolls sideways in a narrow window (about 420 px): hold and refusal buttons go under the
  title, Setup's columns fit the panel, and the Corpus row labels go above their counts.
- The discovery store is at schema 18 (`candidates.slimmed_at`, `alert_messages.raw_removed_at`). A read-only open
  of a store not yet upgraded reads the new columns as empty, so the status and dry runs work before the first
  write.

### Fixed

- `zotwise consolidate` no longer crashes on a proposal whose names YAML did not read as text (an unquoted
  `[1,2-diaminoethane]` reads as the number 1 and a string): the entry is dropped with the reason `a name is not
  text (an unquoted comma in a list?)`, the run report names it, and the rest are applied.

## v0.1.1 (2026-12-17)

### Added

- A concept map: areas, groups and hubs as Obsidian index notes, grouped by code, named by the `map-concepts`
  skill, kept current at every render, with your edits in `data/concept_map.yaml` and regroups as proposals. A
  hub that shares too few papers with any group gets a second pass by meaning, from the cached Related vectors
  (`map_place_min_similarity`), and the map records which hubs were placed that way.
- Discovery notes have tick boxes: `zotwise discovery add-ticked` (and the weekly and discovery runs) adds the
  ticked papers to Zotero through its local API, after `zotwise zotero authorize`. Reference collections that
  discovery ignores, a bulk-import warning, the highest-scored passed-over papers in a collapsed list, and live
  progress lines during a run.
- Explore runs (`zotwise discovery explore`): older papers around a collection or recent additions, the citers and
  similar papers of its journal articles, with an estimate first, classics' citers skipped, a note per run with
  tick boxes (`zotwise discovery explore note` rewrites it from the store), and triage that keeps clear of the
  weekly run. A nightly collect run that fetches and scores without triage.
- `zotwise discovery note` writes or refreshes the weekly note from the stored verdicts, with no network or model.
- `zotwise --version` prints the version and commit; status, `zotwise doctor` and the app's Settings show it, and
  say when a running chat server or the app is older than the code on disk.
- arXiv gets its own contact address (`arxiv_mailto`), and `zotwise doctor` warns while it is empty. Batch API runs
  poll every `api_batch_poll_minutes` (`--poll-minutes`).
- New outcomes: `page_out_of_range` in checks (pages cited, none in the PDF) and `timed_out` for a control start
  whose short run hit its time limit. The weekly note counts rows citing pages the PDF lacks, names hand runs that
  overlapped it, says when each usage reading was taken and what the Batch API spent.

### Changed

- Money and caps: a usage cap never sends work to the Batch API; only a real usage limit does, and only with a
  `*_fallback` switched on (`triage_fallback` is now off by default too). Refusal fallback sessions, triage trial
  arms and the experiment sessions check the usage caps before each session. A run started by hand stops at a cap
  (exit 3) instead of waiting; only the scheduled runs wait. The app starts the triage actions on the Batch API
  with a dollar total, warns in red when it is over the configured cap, and Settings switch the Batch API fallbacks
  and edit the refusal model lists.
- `ingest --refused` without `-m` sends every refused paper to the first of `extract_refusal_models`, held or not.
- One set of exit codes for every command: 2 for refused arguments (argparse's own included) and for a missing
  `claude` command, 3 for a usage cap, usage limit or dollar cap, 5 for a lock another run holds, and 0 for a run
  that gives way to a scheduled run.
- Every command is in `--help`, model work marked; `control actions` marks network and paid actions.
  `zotwise doctor --no-zotero` skips only the Zotero checks and shows them as skipped (`--offline` still works).
- Every dry run writes nothing and starts nothing (`ingest rerun KEY -n` and `map name -n` included), and status
  counts match what a run would do: held and open-batch items are shown on their own lines, not as due.
- Config backups go to `<data_dir>/config-backups/`. Errors and alerts go to stderr. The app uses system fonts.

### Fixed

- Stopping and restarting: a weekly, discovery, auto or backlog run stopped by a signal (a logout, an unload, a
  stop from the app, Ctrl-C) passes it on to the step under way and writes its end line, and the weekly run its
  note and notification. A lock or wait left by a run that died before the Mac last booted, or whose process id now
  names another process, reads as stopped. The schedule installs refuse with exit 5 while their run is going.
- Robustness: a record with a wrong-shaped field, or an unreadable corpus JSON, is skipped and named by ingest,
  rendering, the corpus build and the embedding step instead of stopping them. Replies the refusal fallback sent
  straight on are stored when a later run collects them, on either route.
- Discovery: backlog and backfill windows resume at the right place after a re-rank, an older zotwise no longer
  lowers the store's schema number, refusals are counted for every resumed batch, and a paper with an arXiv,
  PubMed or other ID but no DOI is no longer flagged as having no identifier.
- Many smaller fixes to counts, wording and edge cases across ingest, checks, rendering, consolidate, summaries,
  equations, ask, the scripts and the app.

## v0.1.0 (2026-12-10)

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
- The weekly and discovery scheduled runs, each at a day and time you set, usage caps and waits, two writer locks,
  an opt-in refusal fallback, `zotwise doctor` and `zotwise logs`.
