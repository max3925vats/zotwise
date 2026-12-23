# Commands

`zotwise --help` lists the commands and `zotwise COMMAND --help` explains each, with examples. Run them as
`uv run zotwise ...` from the checkout, or plain `zotwise` with the environment active.

Commands marked **model** start Claude Code sessions on your subscription (or, on the `batch_api` route, API
requests that cost money); **paid** ones send Anthropic API requests that cost money. Almost every one of them has
a dry run (`-n`) that shows what it would do and starts nothing. On the subscription, `experiment summaries -n` and
`experiment equations -n` list the inputs and the sessions a run would start, and `experiment consolidate -n`
prints one Batch API request's size and the sessions a run would start. `map name -n` lists the groups a naming run would send and starts no model (its
`--try N` is a smaller real run: model sessions that name the first N groups into a check file and change nothing
else), and `ingest rerun KEY -n` lists what would be rerun, with the cost line on the `batch_api` route, and writes
nothing.

## Every command

| Flag | Meaning |
|---|---|
| `-v`, `--verbose` | Warnings and full lists |
| `-q`, `--quiet` | Only the start line of model work, a live progress line and one result line; a status or report command keeps the last line of its listing |
| `-h`, `--help` | The command's help, with examples |

Every run that does work writes its full log to `data/logs/runs/<run id>.log` whatever the verbosity, and the default
output ends with that path. The log's last line is `exit: N`, the command's exit code (on a signal or an exception too). The commands that only read or report keep none: `check calibrate` (it writes only its two
report files), `doctor`, `control`, `config`, `mcp`, the status commands (`ingest status`, `summaries status`,
`equations status`, `discovery backlog status`, `discovery backfill status`, `discovery alerts status`,
`discovery status`, `discovery alerts rematch --status`), `discovery alerts fixture`, `sample-score` and
`review-sheet`, plain `discovery topics` (without `--recompute`), `discovery cuts`, `discovery feeds`,
`discovery run --dry-run` and `--plan`, `discovery explore migrate --dry-run`, `discovery triage-trial --left`,
`merges review`, `--version`, and the explore `list` and `show`.

Errors and alerts go to stderr, under `--quiet` too, so a caller that pipes or captures stdout still sees them
(capture `2>&1` to keep both). The command's own lines and its result line stay on stdout.

## Short flags

One meaning everywhere, in `zotwise` and the scripts:

| Short | Long | Short | Long |
|---|---|---|---|
| `-n` | `--dry-run` | `-k` | `--items` (and `--keys`) |
| `-N` | `--name` | `-c` | `--collection` |
| `-m` | `--model` | `-s` | `--skill-dir` |
| `-e` | `--effort` | `-i` | `--input` |
| `-r` | `--route` | `-H` | `--five-hour-max` |
| `-w` | `--workers` (1 to 8) | `-W` | `--weekly-max` |
| `-l` | `--limit` | `-U` | `--usd-total` |

## Library

| Command | What it does | |
|---|---|---|
| `zotwise ingest` | Extract the papers due, then references, embeddings and render | **model** |
| `zotwise ingest -n` | The queue and the holds | |
| `zotwise ingest status` | Skill versions, failures, refusals, holds, model and metadata mismatches, and papers whose last rerun ended in a model mismatch | |
| `zotwise ingest release KEY` | Clear a false wrong-PDF hold for the paper's current PDF | |
| `zotwise ingest --refused` | Try refused papers again: on the model `-m` names, else each paper on the first of `extract_refusal_models` that has not refused it (the last one when all have), going on down the list in the same run if refused again; with an empty list or `--no-fallback`, the configured model | **model** |
| `zotwise ingest rerun` | Extract papers again, for example `--extracted-with MODEL`; `rerun KEY -n` lists what would be rerun and writes nothing; every form names and refuses a listed key that was never extracted (use `ingest --items` for those); `--older-only` and `--extracted-with` skip a paper whose last rerun ended in a model mismatch (its earlier JSON stays the newest, the mismatch goes to `_invalid/`), while `rerun KEY` still runs it | **model** |
| `zotwise all` | Index, embeddings (downloads the model once), corpus database, notes, concept pages and the concept map from the newest record per paper | |
| `zotwise index`, `render`, `hubs` | One rendering pass alone, under the library lock; `hubs -n` shows what would change and takes no lock | |
| `zotwise all VERSION --vault DIR --index-dir DIR` | A comparison render of one extraction version; with a version, `all`, `render` and `hubs` are refused unless both folders are given and differ from the configured vault and index; `index VERSION` needs `--index-dir` other than the configured index | |
| `zotwise zotero inventory` | Read the library and refresh its snapshot (the copy every command reads), then report it; takes the library lock (exit 5 while another run holds it); Zotero itself is never written | |
| `zotwise zotero inventory --if-changed` | Ask Zotero for its library version (one small request) and retake the snapshot only when it changed; quiet, exit 0 and no run log when Zotero does not answer, nothing changed or the library lock is held; never opens Zotero. The app runs it before each refresh | |
| `zotwise migrate-keys VERSION` | One-time: rename one version's extraction files from title stems to Zotero item keys (`-n` lists the changes) | |
| `zotwise zotero authorize` | Ask Zotero for a local API key (choose Always Allow in its dialog) and keep it in the Keychain, so ticked papers can be added | |
| `zotwise check` | Integrity checks of changed records against their PDFs; `--suspects` runs the checks, then prints only the suspect keys; with `-n` it prints those the last check stored | |
| `zotwise check calibrate` | Measure the check thresholds on your library; writes data/checks/calibration.md and .tsv | |
| `zotwise refs resolve` | Resolve references through OpenAlex and Crossref (network) | |
| `zotwise refs status` | Reference coverage and the citation graph | |
| `zotwise db build`, `db status` | Build the corpus database, or see its state | |
| `zotwise related compare` | Compare the embedding models side by side | |

## Concepts and equations

| Command | What it does | |
|---|---|---|
| `zotwise consolidate` | Decide which concept names are the same, broader or related | **model** |
| `zotwise merges review` | The pending merges, with reasons and evidence | |
| `zotwise merges accept ID ...`, `reject ID ...` | Decide pending merges | |
| `zotwise merges revert RUN_ID` | Take one run's merges back out | |
| `zotwise summaries` | Concept summaries and explainers that are due | **model** |
| `zotwise summaries status` | Coverage and what is due: the same concepts a run would send, with those marked refused and those in an open Batch API batch on lines of their own, with a retry command on the first `summary_refusal_models` model that has not refused them (the last one when all have) | |
| `zotwise equations fill` | Transcribe empty equations from page images | **model** |
| `zotwise equations status` | Empty equations and stored answers; what is due counts the equations a run would send straight to a refusal model, and leaves out equations in an open Batch API batch, which have a line of their own | |
| `zotwise map build` | Group the hubs into the [concept map](how-it-works/concept-map.md), name the groups, write the notes (`--no-name`; `--dry-run` writes nothing and takes no lock) | **model** |
| `zotwise map name` | Name the unnamed groups (`--machine`: every machine group; `--try N`: a check file only; `-n` lists the groups it would send and starts no model) | **model** |
| `zotwise map place` | Place new hubs, by shared papers then by meaning, and write the map notes (`--dry-run` writes nothing, takes no lock and lists each placement by meaning) | |
| `zotwise map regroup` | Propose a regroup; `--accept` or `--reject` it | |
| `zotwise map status` | The map's counts | |

## Ask

| Command | What it does | |
|---|---|---|
| `zotwise mcp` | The ask tool server, started by the Claude app | |
| `zotwise mcp --print-config` | The block to paste into the Claude app's MCP settings | |
| `zotwise ask eval -N NAME` | Ask the evaluation questions headless | **model** |
| `zotwise ask eval report -N NAME` | The code checks of a finished evaluation | |
| `zotwise ask bench paperqa ...` | PaperQA2 beside `ask-library` on the same questions: `index`, `run` (Messages API requests that cost money), `report`, `blind`; parked for now | **paid** |

## Discovery

| Command | What it does | |
|---|---|---|
| `zotwise discovery status` | Library vectors, candidates, the score in use (its heading names the bar in use, cold or learned); the weekly queue ("Due for weekly triage"), the last run's outcome in parts, and on lines of their own the papers held out of weekly triage (with the explore run they now belong to), explore-only papers and backlog or backfill papers | |
| `zotwise discovery run` | The discovery run: first adds the ticked papers to Zotero (into `discovery_add_collection`; one Crossref request each), then feeds, score, triage, note. Its last line gives the outcome in parts, for example `feeds ok · triage stopped at 72 of 310 (5-hour cap) · no note`. By hand it stops at a usage cap with exit 3 and no note (the fetched papers are stored); only the scheduled run (`--scheduled`, which the launchd agent's `scripts/discovery_run.sh --scheduled` passes) waits | **model** |
| `zotwise discovery run --plan` | The requests a run would make; sends none | |
| `zotwise discovery run -n` | Check that a run would work: config, keys, locks, the store, Zotero, one small request per service, to arXiv and PubMed too when the keyword or s2_similar feed is on (a failed arXiv or PubMed request is a warning, not a failed check); writes nothing | |
| `zotwise discovery run --collect-only` | Fetch, store and score; triage nothing, write no note, leave the window where it is (what the nightly collect runs). The papers it brings are due for `discovery triage` as a real run's are | |
| `zotwise discovery triage` | Triage the due candidates; `--route`, `--usd-total` (Batch API: at most this much this run, on its route or a fallback, held to `api_usd_cap_per_run`) | **model** |
| `zotwise discovery note` | Write or refresh the weekly note from the verdicts already in the store: the read papers no earlier weekly note listed. Rewrites today's note in place, keeping your ticks and marks; its footer ("These papers") describes the papers it lists, and it is recorded as the last discovery run's note; no network, no model; with no discovery store yet it writes nothing and creates none; `-n` lists what it would write | |
| `zotwise discovery cuts` | What each staged cut removes; `-v` adds the no-identifier report per feed | |
| `zotwise discovery add-ticked` | Add the papers ticked in weekly, explore, backlog and backfill notes to Zotero (opens Zotero when closed); a paper the store knows by no DOI, arXiv ID, PMID, PMC ID or ISBN is skipped and its line marked `no identifier, not added`; the ticked lines it leaves are named, with the reason; `-n` lists all of these and writes nothing; a held lock stops it at once (exit 5), and `--lock-wait MINUTES` waits that long in all for the two locks instead, looking every minute (the weekly run passes 30) | |
| `zotwise discovery add-ticked --list NAME` | Add the ticked papers of an imported reading list; says how many it would add and how many are in Zotero already ("Ticked papers: N to add, M already in Zotero"), then asks (`--yes` does not ask); says "Nothing to add" and asks nothing when every ticked paper is already in Zotero | |
| `zotwise discovery explore (--collection NAME \| --recent DAYS)` | An [explore run](how-it-works/explore.md): the estimate, then the pull, score and note (network); `--estimate` stops after the estimate (it still asks OpenAlex and stores the seeds' OpenAlex IDs; `-n` writes nothing), `--yes` goes past `explore_max_papers`; `--name`, `--years`, `--all-citers`, `--no-citers` | |
| `zotwise discovery explore list` / `show NAME` | The explore runs; one run seed by seed | |
| `zotwise discovery explore triage NAME` | Triage an explore run's papers above the bar, highest first; `--limit`, `--route`, `--usd-cap` (this run's Batch API cap, over `api_usd_cap_per_run`), `--usd-total` (lowers it) | **model** |
| `zotwise discovery explore note NAME` | Write the run's note again from the store, keeping your ticks and text outside its markers (no network, no model); `-n` counts the papers it would list and writes nothing | |
| `zotwise discovery explore migrate` | The held look-back papers become the run "Look-back, Nov to Dec 2026" (network: an OpenAlex count per seed); `-n` counts from the store and sends nothing | |
| `zotwise discovery labels sync` | Labels from your saves and calibration ticks | |
| `zotwise discovery fit` | A manual learned fit and its report; with `--no-enrich` or below 100 and 100 labels, a preview that writes nothing | |
| `zotwise discovery feeds` | Yield per feed and pruning proposals | |
| `zotwise discovery topics` | The topic list and its counts | |
| `zotwise discovery alerts ...` | Scholar Alerts: fetch, parse, match, rematch, confidence, status (network for fetch, match, rematch and mailboxes) | |
| `zotwise discovery alerts fetch --again --since D --until D` | Fetch again the alert messages in that range whose cached file the tidy deleted, from whichever account holds them, and parse them (network; read-only IMAP); `--account weekly\|backlog\|all`, `-n` | |
| `zotwise discovery tidy` | Store upkeep under both locks: retired score versions (a paper whose only score rows are retired is first scored again under the score in use from its cached vector, locally, so it is never left with no score; one with no cached vector keeps its rows), the rematch cache's duplicate match records, parsed raw alerts older than `alerts_raw_keep_days`, and below-bar papers never judged that were first seen more than `discovery_slim_after_days` ago, shrunk to seen records with their vectors dropped. Prints what each part removed and the space freed; a real `discovery run` ends with it. `-n` takes no lock, writes nothing and refuses while a run holds one | |
| `zotwise discovery compact` | Give the space the tidy freed back to the disk (SQLite `VACUUM` on the store, then the embedding cache); both locks, refused while either is held or when free disk is less than the larger file; prints sizes before and after | |
| `zotwise discovery preprints published` | One-time catch-up: stored preprints looked up for a published version (network) | |
| `zotwise discovery backlog ...` | One-time catch-up on old Scholar Alerts (still in development) | |
| `zotwise discovery backlog notes` | Write the backlog's read papers into their notes by concept, and the index `Backlog.md`; `backfill notes` does the same for `Backfill/` | |
| `zotwise discovery backlog notes --add-boxes` | Give the papers already listed a tick box, once; copies the notes to `data/discovery/note-backups/` first; `-n` gives the counts per note and writes nothing (it goes with `--add-boxes` only). `backfill notes --add-boxes` for those | |
| `zotwise discovery backfill ...` | Past months of the feeds: harvest, rank, triage (**model**), notes, status | |

## Control and settings

| Command | What it does | |
|---|---|---|
| `zotwise mcp --control` | The control tool server for a chat: status, holds, jobs and dry runs; never starts a run | |
| `zotwise mcp --print-config --control` | Its block for the Claude app's MCP settings | |
| `zotwise control status`, `holds`, `jobs`, `log JOB` | What is running, waiting and held, and the control jobs | |
| `zotwise control actions`, `help [ACTION]` | Every action the app can start, and what each does | |
| `zotwise control report weekly`, `report discovery` | The latest weekly or discovery note | |
| `zotwise control start ACTION` | What an action would run; `--yes` runs it, as a job when it is long | |
| `zotwise control stop JOB` | Stop a running job | |
| `zotwise config show` | Every setting, with its comment and doctor's verdict | |
| `zotwise config set KEY VALUE` | The change to one setting; `--apply` writes it, keeping the old file in `<data_dir>/config-backups/` (it holds your keys: do not share it) | |
| `zotwise config init` | Start `config.toml` from the template | |

See [Control from chat and the terminal](control.md).

## Housekeeping

| Command | What it does | |
|---|---|---|
| `zotwise --version` | The version and the commit this checkout is at; it comes before any command (after one it is refused, exit 2) | |
| `zotwise doctor` | Is this install ready: one line per check | |
| `zotwise doctor --no-zotero` | The same without the Zotero checks, which show as `skipped`; the claude sign-in is still checked (`--offline` still works) | |
| `zotwise logs status` | Log sizes, and what slimming transcripts would save | |
| `zotwise logs slim` | What slimming would do; `--apply` rewrites transcripts in place, takes the library and discovery locks and stops with exit 5 while either is held | |
| `zotwise experiment ...` | Repeated runs apart from the library, to compare skills, models, inputs and routes | **model** |

## Scripts

| Script | What it does |
|---|---|
| `scripts/weekly_run.sh` | The weekly run; `-n` dry run, `--now` once now (typed in a terminal it first checks ingest's usage caps and stops with exit 3 at one, starting nothing, as the app does; the scheduled run lets each step check its own), `--install` and `--uninstall` the schedule (while the scheduled run is going they refuse with exit 5; `--force` stops it, waits for it to end, then goes on; an install unloads the agent first and writes the plist after, so a `--force` that gives up, or a load launchd refuses, exits 1 and leaves the old plist). A run stopped by a signal writes its note and exits 143 (SIGTERM), 129 (SIGHUP) or 130 (SIGINT) |
| `scripts/discovery_run.sh` | The discovery run; `-n` a check that probes Zotero (opens nothing), sends one small request to each service (arXiv and PubMed too when their feeds are on; a failure there is a warning) and writes nothing, reports a failed Claude login check and goes on with the dry run, `--collect-only` fetch and score now, `--install` and `--uninstall` the schedule, `--install-nightly` and `--uninstall-nightly` the nightly collect (each install option refuses with exit 5 while that agent's run is going; `--force` stops it and waits for it to end; an install unloads first and writes the plist after, and exits 1 leaving the old plist when `--force` gives up or the load is refused); typed or started from the app it stops at once at a usage cap, and only `--scheduled` (the agent's start) waits |
| `scripts/auto_run.sh` | Any model step in batches within the usage caps; `--check` shows the reading and the plan. A signal is passed on to the running batch, whose result is logged, and the run exits 143, 129 or 130 |
| `scripts/auto_backlog.sh`, `scripts/rematch_run.sh` | Backlog or backfill triage batch by batch (started through `auto_run.sh`; while a weekly run is in progress it starts no batch and goes on by itself once that run has ended), and the alert rematch pass by pass. A signal writes the end line first, is passed on to the command under way (up to 30 seconds to end) and the script exits 143, 129 or 130; what was done stays, and running the script again carries on |

## Exit codes

Every command uses the same numbers, so the scheduled scripts and the app can act on them:

| Code | Meaning |
|---|---|
| 0 | Finished, or nothing to do; also a run that gave way to a scheduled run (it says so, and the same command resumes) |
| 1 | Any other stop, or an error (an unstable Zotero read included, in `zotero inventory`, ingest, `discovery add-ticked` and `discovery run`: Zotero answered); also an experiment run in which any paper or unit failed or was refused, in every arm (`experiment run`, `experiment api`, the `summaries` and `equations` arms on either route, and `consolidate`), a refused-only run included |
| 2 | Zotero or Claude Code unreachable (the `claude` command not on the PATH included), or not signed in (in `experiment api`, the experiment arms on the Batch API and the PaperQA bench, the Anthropic API key missing, expired or rejected); also arguments refused, Python's own argument errors included |
| 3 | A usage cap or a usage limit, in every command that starts model work (`ask eval` giving way to a weekly run in progress included); also a dollar cap that stops a run before its work is done (the PaperQA bench, an explore triage run at its whole-run cap). A per-run cap that leaves the rest queued for the next run (backlog and backfill triage, the Batch API routes) is a normal finish, 0, with the reason in the run's lines |
| 4 | The integrity-check thresholds are not set |
| 5 | Another zotwise run holds a lock this command needs |
| 143, 129, 130 | Stopped by SIGTERM (a script, the app's Stop, launchd), SIGHUP (a closed terminal) or Ctrl-C. Every command ends the same way: its `claude` sessions are stopped, its locks released and its temp folders removed, its run log ends with an `interrupted` line, and one stop line on stderr says so (naming a Batch API batch already submitted, which the next run collects) |
