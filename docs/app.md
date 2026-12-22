# The zotwise app

The zotwise app is a control panel that runs as its own Mac app, with a window, a Dock icon and notifications,
and a menu bar item if you turn one on. It is one HTML file in this repository, `app/zotwise.html`, which you
publish as a Claude artifact and install from the Claude desktop app.

This page says what each part of the app is for and how to install it. For step-by-step guides, what a warning
means and how to fix it, open **Help** inside the app: it is written against the version you have installed.

## What it does

A sidebar on the left holds the pages (Cmd+1 to Cmd+5; a page's shortcut shows when the pointer is on it) and, at
the bottom, when zotwise was last read, a green dot while something runs, and Settings. The sidebar works on every
page, Setup included. Every card folds from its title, and the app remembers which are folded; a list opened with
Show all stays open when the app refreshes.

The app shows little detail on purpose: names, counts and the next step. Ids, item keys, paths, durations and
reasons are on hover, and a "?" shows the first sentence of its help on hover and all of it on a click. Everything
is still in the logs and the terminal output.

- **Dashboard.** A slim Now strip at the top: grey with the next scheduled run when nothing runs, green with what
  runs in plain words ("Extracting papers"), a progress count where its log has one, and Stop (the task name and how
  long it has run are on hover). Idle, its right side reads `Last: <name> <age>, <ok|stopped|failed>` for the last
  zotwise command that took the library or the discovery lock, wherever it was started (a terminal, a batched run, a
  schedule, the app): named as History names it, so a step of a scheduled or batched run is named for that run
  (`Last: Scheduled ingest 40 min ago, ok`, the step on hover), aged from when it ended, `ok` in the strip's grey,
  `stopped` in amber and `failed` in red, with its outcome and reason on hover; a click opens History. Experiments
  count; dry runs and the app's own background Zotero snapshot check (`zotero inventory --if-changed`) do
  not, so the run before shows. A `zotero inventory` typed in the terminal still does. A lock held by a command typed in the terminal shows the command in plain words
  (`Merging concepts`, as a job of it would read) with `started in a terminal` on hover. A scheduled run waiting for the 5-hour usage window shows as
  `Waiting for usage (Scheduled ingest)` with when it goes on, never as idle, though it holds no lock while it
  waits; one waiting at its start for another run's library lock shows as `Waiting for a lock (Scheduled ingest)`,
  and a batched run waiting for a lock another run took during its usage wait as `Waiting for a lock (Batched run)`.
  The runs have the History names everywhere in the app (the Now strip, Setup's schedules, the Control tiles and
  task titles, the menu bar item and the help), and in notifications and the weekly note's heading; the scripts,
  plists and commands keep theirs, and so does the weekly note's file name. A run stopped
  during its wait, killed by a restart since the wait began, or whose process is gone (its waiting line names it),
  no longer shows as waiting. Below it the Corpus card, in three rows; hover any number for exactly what it counts.
  **Library**: papers extracted, waiting with the Zotero snapshot's age beside it (hover: the next Scheduled ingest takes
  up to `[weekly_run] max_papers` of them), and on hold. **Next model work**: summaries
  and equations due, plus `N merges to review` when there are some, which opens History. **Discovery, to triage**:
  the weekly queue, explore (the papers the old two-year look-back pulled in) and the backlog, side by side and never added up (the three piles never share a
  paper), then the papers added to Zotero from ticks. The numbers follow one colour rule, and a zero is always plain:
  green for things done (extracted, added to Zotero), the accent colour for queued work (waiting, summaries and
  equations due, the triage piles), amber for things that need you (on hold, merges to review, hubs unplaced, a
  regroup proposal, papers refused and not extracted, papers on a fallback model), and teal for counts that are just
  information (concept map groups, the store total, Reference papers, papers without an identifier). A quiet
  footer line, right-aligned, gives the ages: `Built 12 h ago · Rendered 12 h ago · Zotero read 1 h ago` (the
  database, the last render, the Zotero snapshot), labels in muted italics, values upright in the same font and a shade darker, and any age over
  a day in amber; on a narrow card it wraps between parts. More has three blocks, each with a heading in the accent
  colour and the same number colours: **Concept map** (groups in areas, hubs placed, placed by meaning, unplaced, a
  regroup proposal), **Extraction** (refused not extracted, refused then extracted, on a fallback model: refused by one model and
  extracted by another that is not the configured one, with the papers per model on hover) and
  **Discovery store** (the store line `Store N (weekly a · backlog b · explore c)`, with seen records, file size
  and space to compact on hover, and the explore part's own hover naming the explore run and how many are above the
  bar; Reference papers discovery ignores; papers without an identifier). A block with nothing in it is left out.
  Waiting keeps itself fresh: before each refresh the app runs `zotwise zotero inventory --if-changed`, which retakes
  the snapshot only when your library changed. It never opens Zotero; while Zotero is closed, waiting shows its
  age. Then holds and refusals by paper title with a one-word reason (the key and
  the full reason on hover; click a title to open the item in Zotero), and the usage
  card (it starts folded; its title line gives both readings and their age). It looks like Claude's own usage page:
  for each window (`Current session (5 hours)`, `This week`) a label with `Resets <time>` under it, a thin bar, and
  the percentage with the reading's age (`52% · read 14 h ago`). A tick across the bar marks the weekly run's cap
  for that window (90% for 5 hours and 60% for the week by default, from your config), and a "now" marker shows how
  far into the window you are (`Now: 3 hr 33 min of 5 hr`, `Now: day 2 of 7`), worked out from the reset time. The
  bar is the accent colour below 80% of the cap, amber from 80%, red at or over the cap, and grey with no reading.
  The age is grey under an hour and amber after; over 6 hours its hover says Claude's own usage page is current.
  Once the window has reset after the reading there is no marker and the bar reads `new window`, not 0. The card
  only shows a reading: it is the last usage line of the newest session log, and nothing new is fetched, which is
  why it can lag behind Claude's own page. A
  count zotwise did not return shows n/a with the reason on hover, never a 0, and is left out under More. Under the holds, the refusals at the
  current skill version that still ask for a decision: papers not extracted yet, and papers one model refused and
  another, not the configured one, extracted. A paper has one row however many models refused it; its hover names
  each with its count. A paper extracted on a model that refused it before is settled, also after you change `model`. Extract again opens a dry run in Control. Keep accepts the extraction you have and hides
  the row in this app only; zotwise's record of the refusal stays, and "Show the kept ones again" brings them back.
- **History.** Every run, wherever it was started: typed in a terminal, from the app or by a schedule. On top, the
  scheduled runs, each with its last run and its next start as small text: `Scheduled ingest` (the weekly run),
  `Scheduled discovery` (the discovery run) and `Nightly discovery collect`, for example `next Tue 6:30 pm`, or
  `not installed` in amber when the schedule is off (no weekday in the names, since the day is set per install).
  Below, one fold headed `More runs`, closed until you open it and then kept open, holds one group per kind (the
  header is the words alone; with no run in any group there is no fold), in this order: Batched runs (each `scripts/auto_run.sh` run, named for the command it
  batched, such as `Batched run · summaries`), Consolidate (consolidate runs and merge decisions), Summaries and
  equations, Triage, Checks and map, and Other. Each group has a small heading and shows its latest run; the older
  ones, newest first, sit behind the group's own `Show all N`, which stays open once opened. A group with no run is
  left out. A run a runner started says so (`in Scheduled ingest`, `in Batched run · summaries`). Dry runs, read-only
  commands (status, doctor, Zotero inventory, reports, merges review) and lab experiments (`experiment`, `ask eval`)
  are left out, and the list reads at most 50 runs per group from the last 90 days. A consolidate run whose merges
  are still in the merges file has Revert (the red confirm), which takes all of its applied merges back out at the
  next render; one taken back out reads `reverted`. A control job started from the app shows once, as the run it
  started. Each row has a dot for how it ended (green finished, amber stopped, red
  error, the accent colour while it runs; hover for the reason, such as "weekly usage cap" or "exit 2"), its outcome (a control job that hit a usage cap
  reads "stopped at a usage cap", one that met a held lock "stopped: another run holds the lock"; a short run cut off by its time limit shows as "timed out, ran partly") and Open note and Open log in the same place on
  every row (greyed out when the run has none; the task, length and who started it are on hover). A discovery run's
  outcome is given in parts, for example "feeds ok · triage stopped at 72 of 310 · no note", and Open note opens
  that run's own note, never an older one. A typed command's dot comes from the `exit: N` line every command ends
  its run log with, mapped as a job's exit code is, with its run record giving the words (a summaries run's cap, a
  consolidate run refused partway, which exits 1 but reads stopped); a log from before that line is read from its
  own end (an `interrupted` line is a stop, `run ended by an exception` an error) and the record. A weekly run with no end line is running while the process its start
  line names lives, and as "Waiting for usage (Scheduled ingest)" while it waits for the 5-hour window; once that process
  is gone, or the Mac has restarted since the run began (a restart or logout killed it), or the process with that id
  started after the run did (killed hard, its id handed on), it shows "stopped (no end line)" with the time of its last line and the
  command that runs it again, `scripts/weekly_run.sh --now`, since nothing resumes it. A run stopped by a signal (an
  unload, a logout, a stop from the app) has its end line, "stopped (SIGTERM)" or the like, and shows the same
  command. A weekly run from before the
  script named its process shows the same "stopped (no end line)" at once when it began before the Mac last
  booted; one that began after shows "running or stopped" and counts as running only while one of its steps holds the
  library lock (add ticked, ingest, consolidate, summaries, equations, the checks or the render; any other holder
  shows as the held lock) and it started less than two days ago, and "stopped (no end line)" after two days. Below
  the runs, the merges waiting for review, medium confidence first, then low, with a filter by confidence when both
  are there (accept or reject each). The separate consolidate runs card and the regroup proposal card are gone: a
  waiting regroup proposal shows as `regroup proposal waiting` under the corpus card's More and is accepted or
  rejected in the terminal (`zotwise map regroup --accept` or `--reject`); Propose regroup is under the Concepts
  group's All tasks.
- **Control.** Six group tiles (papers, concepts and hubs, discovery, checks and database, schedules, and logs) and a
  search box (Cmd+K) over every task. A group page shows its everyday tasks first and the rest under "All tasks" (there
  the one-time tick boxes for older backlog and backfill notes, with their dry run). Every
  task is a card of the same size: its name, one line (the rest on hover), a badge only when it always costs money, and
  its buttons. Dry run or Run... opens the task's choices in a dialog: a plain sentence with its one or two choices
  filled in ("Extract up to 10 papers due from Zotero, on your subscription"), everything else under More options.
  Output never shows inside a card: a running panel opens at the top of every page with the task's name, Stop, and
  its output at full width in a small monospace font, scrolling inside a capped height. When the task ends the panel
  folds to one line with Show output and Dismiss, and History keeps the last output. Run first shows what will run
  (whether it costs money or uses your subscription, and the command). Tasks that are hard to take back are in
  red: re-extractions (reruns and Release), consolidate, Revert a merge run, the alert rematch writes, slimming logs,
  and anything that spends money on the Batch API. They open a warning with what will change and, where one exists,
  what the dry run reports, and run only after you tick "I understand". Edits that are easy to undo or redo (accepting
  or rejecting a merge, installing or removing a schedule) show what will change in the plain dialog, with no tick.
  A field that takes several concept names takes them one per line, so a name with spaces or commas stays whole.
  Batch API work asks for exactly the dollar numbers its command takes, named as the command names them: an auto
  run asks for usd total, the spend across the whole run (any amount), and, for backlog and backfill triage, usd
  cap, the cap per batch, prefilled with `api_usd_cap_per_run`; a one-off run asks for its own usd total, prefilled
  the same way and held to that cap (discovery triage and explore triage too, on the Batch API route). A one-off
  backlog or backfill triage's usd cap is that run's own cap, prefilled the same way, and may go above
  `api_usd_cap_per_run`, as on the command line; the review then says so in red. The triage trial asks for its usd
  total on the Batch API route like the other one-off runs, prefilled and held the same way. A route left at "your
  subscription" is sent as `--route subscription`, and a start that cannot reach the Batch API sends no dollar
  number (a prefilled one means nothing on the subscription). A missing dollar number is asked for by the field's
  own name. A start whose fallback is the Batch API counts as a paid start
  like the Batch API route itself, with the red dialog: a backlog or backfill triage with Fallback set to the Batch
  API, and, on your subscription, an ingest (and its reruns), a summaries run or an equations fill while its step's
  fallback (`extract_fallback`, `summary_fallback`, `equations_fallback`) is `"batch_api"`, or a discovery or
  explore triage while `triage_fallback` is (so that setting takes effect from the app as on the schedule and in a
  terminal; a start without Batch API permission runs with it off). With the setting `"none"` nothing changes. The
  review reads `config.toml` again each time, so a hand edit made while the app is open counts. The red
  dialog says what the start may spend: the dollar number it was given, or `api_usd_cap_per_run` for a start that
  takes none (the weekly and discovery runs with their Batch API box ticked). The weekly run now checks
  your usage caps before it starts, and its dialog says it starts model sessions. A discovery run is not refused at the triage caps: it fetches and scores, and its
  triage stops at the cap and names it. The review before a discovery or weekly run says it first adds the papers ticked
  in Discovery notes to Zotero. Stopping a discovery run from the running panel ends it without a note
  or a notification; stopping a weekly run ends it with its note and a notification saying it was stopped. The
  stop dialog says which. On the Discovery page, Write note writes or refreshes the weekly note from the
  verdicts already stored (after a run stopped at a usage cap and you triaged later). Experiments, the ask eval and adopting
  experiment runs are not in the app: they run from the terminal only. On the Discovery page, an
  [explore run](how-it-works/explore.md) starts from its card with Estimate first (it asks OpenAlex, so it is not a
  dry run), then Run...; the runs are listed above the cards, each with its counts, Open note, and Triage... while
  papers are left (Stop in the running panel stops a triage).
- **Setup.** Finds your zotwise folder and `uv` (once found, the step is one line, "Found", with Change), creates
  `config.toml` from the template if there is none, and shows a form of its keys in columns (placeholders first,
  each saying it is still the template's example; a key's comment is on hover). A key you have not set shows
  the value the code uses in its place, such as "off (default)"; a moved key says where it moved and a retired
  one says it is ignored, and both are edited by hand. Every change shows the exact
  edit before anything is written; Save writes it and keeps a copy of the old file in `<data_dir>/config-backups/` (it holds your keys, so do not share it). Then it runs `zotwise doctor`
  and says how many things there are to fix, listing only those in groups (sign-ins and keys; Zotero, vault and
  files; schedules; software; "Show all checks" lists the rest), one line each with the rest on hover; a check about
  a setting leads to
  its field. Each warning or failure gets its fix: open Zotero and turn on its local API, Full Disk Access for a
  protected vault folder, or a terminal inside the app with the sign-in or Keychain command typed for you to run.
  Last, it sets the day and time of Scheduled ingest and of Scheduled discovery, whose inputs first offer "Follow
  Scheduled ingest" (two days before it, at 06:00), and installs or removes the two scheduled runs and Nightly
  discovery collect. Save writes only what
  changed; after a change to an installed run's time it names the runs to install again, and a run installed at
  another time than the config shows both times with an Install again button. "Done, go to the
  dashboard" works as soon as zotwise and its config are found; checks that fail stay listed, they never lock the app.
- **Help.** A support centre: one search box over everything, then Getting started, How to (short guides, each with a
  Do it button that opens the task), Troubleshooting (what you see, why, and the fix, for each check and hold
  reason; Setup's fixes link here), FAQ, and All tasks, which lists every task in folding sections by group (Discovery
  splits again into the run, Explore, Scholar Alerts and the backlog), each with its choices, command and full `--help` text.
- **Settings.** The menu bar item (off by default), notifications, the theme (system, light or dark), the zotwise
  folder and `uv` path from Setup, and a Permissions button to change what the app may do on this Mac. Below
  them, the four Batch API fallbacks (`extract_fallback`, `summary_fallback`, `equations_fallback`,
  `triage_fallback`) are switches, all off by default: turned on, a run stopped by a real usage limit sends what is
  left to the Batch API, which spends money within `api_usd_cap_per_run`; a stop at a usage cap never does. The six
  refusal-fallback model lists (ingest, summaries, equations, consolidate, concept map naming, triage) are ordered `model:effort` lists,
  picked from the models zotwise knows or typed for a newer one; empty means none. A fallback switch also governs
  the one-off starts from the app: turned on, an ingest, summaries, equations or triage start on your subscription
  counts as paid and asks for a dollar limit. Batched runs, Scheduled ingest and Scheduled discovery, started from the app
  ignore the switches: they stop at a usage limit unless you let them use the Batch API when you start them (the
  Batch API route, or their Batch API box), and with that box ticked the review names the per-run cap,
  `api_usd_cap_per_run`, each of their Batch API steps stops at. The switch line says the same. Each change is saved with `zotwise config set KEY VALUE --apply`, so a value
  that loading `config.toml` would refuse is refused here. A switch or a Save here writes `config.toml` at once,
  with no diff shown first, and keeps a copy of the old file in `<data_dir>/config-backups/`, which git ignores;
  that copy holds your keys, so do not share it. Settings ends with one muted line, "App <date> (<commit>) ·
  zotwise <commit>", the full hashes and dates on hover. When `app/zotwise.html` in the zotwise folder is not the page the
  app was published from (its hash then and now differ: the page changed since, or the folder is behind the
  checkout it was stamped in; commits that leave the page alone do not count), it says so: republish the app, or
  update the folder. In the muted warning colour, never red. It never says to restart the Claude app: the app
  reads a fresh status each time, so it cannot see a chat server running older code; the chat's own `status`
  says that, when the files under `src/` or `scripts/` changed since the server started (edits not yet committed
  included). "App not stamped" is a copy
  published without the stamp step below.

Everything refreshes every 30 seconds while the window is shown and every 5 minutes while it is hidden. If the
zotwise folder is older than the app and lacks part of what the app reads, one banner says to update it.

The app reaches zotwise only through `zotwise control`, `zotwise doctor` and `zotwise config`, run with `uv` in
your zotwise folder. Long work is started as a control job, so it keeps running if the window closes. The app never
runs git and never edits zotwise's files except through `zotwise config set --apply`. It uses system fonts and makes no font request.

## Publish your own copy

Each person publishes their own copy, because running programs on your Mac is allowed only for an artifact of your
own organization that nobody outside it has written in.

1. Stamp the build: `uv run python scripts/app_stamp.py` writes a copy of `app/zotwise.html` to
   `data/.app_publish.html` in your main checkout, with the commit it is published from, the page's own hash,
   and today's date in place of the page's unstamped build line (`--out PATH` writes it elsewhere). It refuses while `app/zotwise.html` has
   changes you have not committed. The page in the repository stays unstamped.
2. In a Claude chat (or Claude Code with the artifact tools), publish that copy as `index.html` of an artifact
   with the `desktop` capability, then delete the copy.
3. Open the artifact in the Claude desktop app and choose **Install as app**.
4. Open the app. On the first press of **Allow and start** it asks for its permissions.
5. Go through Setup once. On an install that already works it finds everything set and the dashboard opens.

The page holds no path, name or address of its own: the zotwise folder and the `uv` path are saved in
`~/Library/Application Support/zotwise-app/settings.json`, and everything else comes from zotwise's output.

## Permissions and why each

| Permission | What the app uses it for | Without it |
|---|---|---|
| Full access (files and programs) | Running `uv run zotwise ...`, reading its settings file, opening Zotero and Obsidian, the setup terminal | The app cannot work and says so |
| Menu bar | Only once you turn the item on in Settings: what is running, a run waiting for usage included (or "idle" with the weekly usage, its age and a "!" when over the ingest weekly cap) and the last runs' own notes | No menu bar item |
| Notifications | A job you started from the app ends, the weekly usage crosses the ingest cap (at the default caps; told again after a stretch with no current reading), doctor finds a failure at launch (a warning alone does not notify) | No notifications |

Quitting the app (Cmd+Q) stops its refresh, closes the setup terminal and removes the menu bar item. Jobs started
from it keep running, since they are separate from the app; while one runs, the sidebar says so, and the dashboard
shows it again when the app opens. With the menu bar item on, closing the window only hides it. Stop is only in the
window.

## Chat and the app

A chat with the control server only looks and dry-runs. Every run that writes, costs money or starts model work is
started from the app or a terminal; Batch API work is never started from a chat. The app, a chat and the terminal
share one list of actions and the same checks before a start: see
[Control from chat and the terminal](control.md).
