# Automation

Two scheduled runs keep the library current without you: Scheduled ingest (the weekly run) extracts and refreshes,
Scheduled discovery discovers, and Nightly discovery collect gathers from the feeds between them. The app, the
notifications and the notes call them by these names; the scripts, plists and commands keep theirs
(`weekly_run.sh`, `com.zotwise.weekly`, `discovery_run.sh`), and a run of `scripts/auto_run.sh` is a
`Batched run · <command>`. Both are launchd agents on macOS, both open Zotero if it is closed, and both stay inside the usage caps
you set.

## Scheduled ingest (the weekly run)

`scripts/weekly_run.sh`, installed with `--install` for the day and time in `[weekly_run]` (the template says
Tuesday 18:30, just after a weekly usage window resets).

```mermaid
flowchart TD
    P[Preconditions:<br/>Claude Code logged in,<br/>Zotero answering,<br/>library lock free] --> T[Add ticked<br/>discovery papers]
    T --> I[Ingest<br/>up to max_papers]
    I --> C{New concept names?}
    C -->|yes| CO[Consolidate]
    C -->|no| S
    CO -->|merges applied| RM[Render the merges]
    RM --> S{Summaries due?}
    CO -->|none applied| S
    S -->|yes| SU[Summaries]
    S -->|no| E
    SU --> E{Equations due?}
    E -->|yes| EQ[Equations fill]
    E -->|no| K
    EQ --> K[Integrity checks<br/>on the new papers]
    K --> R[Render everything,<br/>placing new hubs on the map]
    R --> N[Weekly note in the vault,<br/>macOS notification]
```

A concept name is new when no merge decision names it and its first paper arrived after the last consolidate run.
A paper arrives when it was extracted (its record's stamp), so JSONs copied back from a backup do not count as new
and do not start consolidate; a Batch API reply collected by a later run than the one that sent it arrives when that
run wrote it.

A merge changes which concepts are due for a summary, and the summaries step reads that from the concept index, which
only a render brings up to date. So when consolidate applied at least one merge, a part-finished run included, the run
renders (`zotwise all`) right after it, unless no later model step can run. If that render fails, the note's
consolidate line says so and the run goes on with the older index; the render at the end always runs.

The step that adds the ticked papers waits up to 30 minutes in all for the library and discovery locks, looking every
minute (`zotwise discovery add-ticked --lock-wait 30`), since a triage batch may still be under way when the run
starts. When they stay held, the ticks wait for the next run and this one goes on to ingest.

Model work you start gives way to a weekly run in progress, whenever that run started, by schedule or by hand, and
also while it waits for usage with no lock held. Nothing is kept free by the clock:

| Command | While a weekly run is in progress |
|---|---|
| Backlog and backfill triage, a trial arm (`scripts/auto_run.sh ... triage`), on either route | Finishes the batch under way, starts no other, looks every 5 minutes and goes on by itself when that run has ended. The screens show it as running, `waiting for the weekly run`. A stop ends the wait at once |
| `zotwise discovery explore triage` | Does not start, nor start another chunk; exit 0. Start it again later |
| `zotwise ask eval` | Does not start, nor ask another question; exit 3, and it lets go of the library lock |
| `zotwise ask bench paperqa index` | Does not start; exit 1 |

A weekly run counts as in progress while the last run in `data/weekly_run.log` has no end line and its process is
alive, so one killed by a restart holds nothing up.

Each model step is skipped when its weekly cap is already reached, and a stopped model step skips the ones after
it; the render runs whatever happened before it. A step whose route key is `batch_api` reads no subscription usage:
it runs within `api_usd_cap_per_run` even when the subscription caps are reached, and runs after any earlier step
that stopped on subscription usage (the weekly cap, a 5-hour limit past `max_wait_hours`, a usage limit, or
consolidate's exit 3, also when it had applied some of its parts first); its line in the note says why the earlier step stopped. Any other stop still skips it. Adding the ticked papers never stops the run: when Zotero cannot
take them, the step is marked failed and the ticks wait for the next run. The note,
`Literature/Runs/Weekly run YYYY-MM-DD.md` (headed `# Scheduled ingest YYYY-MM-DD`; the file name stays), lists each step's status (the add-ticked step with how many ticked lines it left, when any, and how many papers it
added, how many were already in Zotero and how many it skipped for want of an identifier, read from that command's
own run log, so a quiet run gives them too; it asks Crossref once per added paper), the papers that ended ok, failed, refused or held, merges, summary and equation counts, usage before
and after (each with the time it was read), what the Batch API runs spent, open Batch API batches and the logs' size.
A line under Steps names ingest, summaries or equations runs started by hand while the week's batch ran ("N hand
runs overlapped the weekly run"; only the batches the weekly run's own steps ran count as its own, read from a copy
of their `auto_run.log` lines, so a batch started by hand between them is not taken for one); they are still
counted above, in the Batch API spend line too. The check line counts the rows that cite pages the
PDF lacks (`page_out_of_range`) beside the new suspects and flagged rows. When the check thresholds or match rules
changed since the stored results, `zotwise check --items` refuses and deletes nothing; the check step then shows as
stopped, and the note says to run a full `zotwise check`. The scripts' login check reads
`claude auth status --json` and passes only when its `loggedIn` is true; a refusal says only that Claude is not
signed in, never what claude printed (the status names the account). A discovery run that exits 0 but
left no run row is reported as `no_run_row` in the Sunday report, not as success.

The start line in `data/weekly_run.log` ends with the run's process id (`; pid 12345`), the one launchd reports.
A signal (launchd's SIGTERM when the Mac restarts or logs out or the job is unloaded, the app's Stop, a SIGHUP, or
Ctrl-C) ends the run cleanly: the log gets `end: stopped (SIGTERM)` at once, then the command under way is told to
stop and given up to 30 seconds, and the step shows as stopped "by SIGTERM (a Stop from the app, a restart or
logout, or the job was unloaded)", or "by Ctrl-C", or "by SIGHUP (its terminal was closed)"; then come the note and
one notification. Every zotwise command ends the same way on that signal: it
stops its `claude` sessions, lets go of its locks and removes its temp folders, so "stopped" means nothing of the
run is still working. No later step starts and nothing resumes it on its own: run `scripts/weekly_run.sh --now`.
The exit code is 143 (SIGTERM), 129 (SIGHUP) or 130 (Ctrl-C); `scripts/auto_run.sh` does the same, ending its log
with the batch's result and its own end line. Backlog, backfill and trial-arm triage under it
(`scripts/auto_backlog.sh`) and the alert rematch (`scripts/rematch_run.sh`) write `end: stopped (SIGTERM)` first,
then tell the command under way to stop and give it up to 30 seconds, with the same exit codes; what they did so far
stays, and running the script again carries on. Each of these scripts keeps the Mac awake with caffeinate watching
its own process, so the signal reaches the script itself. A signal during the note, once every step has its result, stops
nothing: the run counts as it stands, the note and the notification say "stopped during the note", the end line is
`end: completed; stopped during the note by SIGTERM`, and nothing suggests running it again. The agents give a run
60 seconds (`ExitTimeOut`) to do this before launchd kills it; agents installed before have launchd's 20, so
install them again. When a run still ends without its end line (a crash, a power cut), the next run's note says
so, with the time of the last line it wrote (not when it died: the steps write little to that log while they run).

The library lock is waited for up to 2 hours at the start, and again before consolidate when consolidate first
waited for the 5-hour window. A lock still held after that wait stops consolidate (the step shows as stopped, and
the run as stopped there), and the later model steps, which would meet the same lock, do not start.

`--install` and `--uninstall` (and the discovery run's four install options) ask launchd first: while that agent's
run is going they refuse with exit 5, naming its pid; wait for it to end, or pass `--force`, which unloads the agent
and so stops the run, says so, and waits up to 70 seconds for the run to end. An install unloads the agent first and
writes the new plist only after that, then loads it; when the run is still going after the 70 seconds it exits 1,
writes nothing, and leaves the old plist as it was (launchd loads it again at the next login; run the install again
once the run has ended). A load that launchd refuses exits 1 and says so. An uninstall removes the plist before it
stops the run, so the agent is gone, and does not load again at the next login, even when the run outlives the wait.

The weekly run's dry run says when the check step would be refused because the thresholds or match rules changed
since the stored results.

## Scheduled discovery (the discovery run)

`scripts/discovery_run.sh`, installed for the day and time of `[discovery_run]` in `config.toml`. Left empty, each
key follows the weekly run: two days before its day, at 06:00, which is Sunday 06:00 with the weekly run's
defaults. The note then lands a couple of days before the weekly run, so what you save from it is ingested that
week, and the two never overlap. Install it again after changing either key, or the weekly run's day while
discovery follows it; `zotwise doctor` warns when an installed agent's time differs from the config, and when
the two runs start under 12 hours apart. A run: preconditions, then `zotwise discovery run` (refresh the
Zotero inventory, add the papers ticked in Discovery notes, sync labels, fetch the feeds, score, triage, write the
note), then a notification. See
[Discovery](discovery.md). Only the run launchd starts (the agent passes `--scheduled`) waits at the 5-hour cap
and skips triage at the weekly one. `scripts/discovery_run.sh` typed in a terminal, and the app's Scheduled discovery,
now, stop at once at either cap and name it; the papers fetched are stored, and `zotwise discovery triage` then
`zotwise discovery note` finish it later. Such a stop is notified as "Scheduled discovery stopped at a usage cap" and
ends with `end: stopped`, not as a failure. An agent installed before this still counts as the scheduled run; install
it again to write the flag into its plist.

A signal stops it as it stops the weekly run (launchd, a logout or a restart, the app's Stop, a SIGHUP, or
Ctrl-C): `end: stopped (SIGTERM)` first, then `zotwise discovery run` is told to stop (its sessions end and its locks
are let go) and given up to 30 seconds; the exit code is 143, 129 or 130. A stopped discovery run writes no note and
no notification: what it stored stays, `zotwise discovery triage` then `zotwise discovery note` finish it later,
and every screen reads it as stopped. A stopped nightly collect logs `collect: stopped (SIGTERM)` and keeps the last
night's result.

## Nightly discovery collect

`scripts/discovery_run.sh --install-nightly` installs a second agent, `com.zotwise.collect`, that runs every night
at `discovery_collect_time` (default 02:30). It does what `zotwise discovery run --collect-only` does: fetch the
feeds, store and score, with no model and no note. Each dated feed (journals, authors, Scholar alerts, Europe PMC,
preprints, topics, keywords) remembers the date it was collected through, so the next night, and the weekly run,
fetch only from there (with the usual few days of overlap). A feed that fails keeps its date (or gets the start of
the window it was asked for, if it had none), so it is asked again from there next time. The weekly window does not move: the discovery run triages
everything since the last run, the nights' papers included, and its note says how many nights collected for it.
The papers a collect-only run brings are due for triage as a real run's are, so by hand `zotwise discovery run
--collect-only`, then `zotwise discovery triage`, then `zotwise discovery note` does what the weekly run does.

The nightly run takes both locks like any discovery run. When one is held (the weekly ingest, the discovery run,
explore triage), it waits for it, up to `discovery_collect_wait_hours` (default 12), then gives up for the night;
a second nightly run never starts while one is waiting. It is quiet: one line a night in
`data/logs/runs/collect_launchd.log`, the run's own log as usual, and a notification only after two failed nights
in a row. A night where some feeds fail and the others finish is partial, not a failure: its line reads
`collect: partial (europepmc failed): ...`, it exits 0 and the count of failed nights goes back to 0. Each feed
keeps its own count of failed runs in a row, nightly and weekly together, and a feed reaching two sends one
notification naming it and its collected-through day. `zotwise doctor` reports whether it is installed at the
configured time, and the app's Schedules page shows the last night's result (a partial night in amber) and each
feed's collected-through day, in amber when it is more than a week behind the newest run. Set `discovery_collect_nightly = false` to switch it off (the script then does
nothing, and refuses to install it); `--uninstall-nightly` removes the agent.

## Usage caps and waits

A Claude subscription has a 5-hour window and a weekly allowance. Before starting each session, every model step
reads your current usage from the last session's own report:

| Setting | Default | Meaning |
|---|---|---|
| `five_hour_max` | 90 | At or over this percent of the 5-hour window, start no new session |
| `weekly_max` | 60 | At or over this percent of the week, start no new session, leaving the rest for you |
| `max_wait_hours` | 6 | Scripts only: the longest they wait for a 5-hour window to reset |

Each task can have its own caps (`[usage.ingest]`, `[usage.summaries]`, `[usage.triage]` and so on). A command you
type stops at a cap with exit code 3, after the sessions already running finish. The scripts (`scripts/auto_run.sh`
and the weekly run's model steps) instead wait for the 5-hour window to reset (plus two minutes), up to
`max_wait_hours`, and stop at the weekly cap. `scripts/weekly_run.sh --now` typed in a terminal first checks the
caps of its first step, ingest, and when either is reached it starts nothing and exits 3; once started, its steps
wait as the scheduled run's do. The discovery run typed in a terminal stops at either cap (below). `-H` and `-W`
override the caps for one run.
A wait comes only between sessions, and a scheduled run holds no lock while it waits, so a command you start
meanwhile is not blocked. Before its next session it takes its locks again; if another run took one meanwhile, it
waits for it as at its start (up to 2 hours per lock), then gives up with the reason.

```mermaid
flowchart LR
    U[Read usage] --> W{Weekly at cap?}
    W -->|yes| STOP[Stop]
    W -->|no| F{5-hour at cap?}
    F -->|no| RUN[Start the next session]
    F -->|yes, typed by hand| STOP
    F -->|yes, a script| WAIT[Wait for the reset,<br/>up to max_wait_hours]
    WAIT --> U
    RUN --> U
```

`scripts/auto_run.sh` runs any model step in batches under these rules; `--check` shows the usage reading and what
it would run.

## Routes

Every model step except consolidate and the ask evaluation has two routes:

| Route | How it runs | Paid from |
|---|---|---|
| `subscription` (default) | Claude Code sessions (`claude -p`) | Your Claude subscription |
| `batch_api` | One Anthropic Message Batches request per item, polled every 5 minutes | API credits, with the key in the macOS Keychain |

A Batch API run is priced before it is sent (its dry run reads each queued PDF in place to count pages and run the attachment gate, so it writes nothing but is slower than a subscription dry run) and refused above `api_usd_cap_per_run` or a lower `--usd-total`.
Each step can also send what a usage limit leaves over to the Batch API (`extract_fallback`, `summary_fallback`,
`equations_fallback`, `triage_fallback`), only after a real usage-limit rejection (Claude Code's own signal, or its "You've hit your ... limit" message,
whatever window it names), never at a usage cap; all four
are off by default. A summaries or equations fallback batch that is still open when its run's wait ends is
collected by the next run of that step on either route: a subscription run looks at its open batches once at the
start, stores what has ended with no new request and no new cost, and says how many items they brought in; a batch
still running stays open, its items skipped meanwhile. A step moves to `batch_api` only after a
trial (`zotwise experiment ... --route batch_api`) shows the same quality as its sessions.

## Parallel sessions

`session_workers` (default 1) or `-w N` runs up to eight sessions at once for ingest, summaries, equations and
triage. More workers finish sooner but use the 5-hour window as many times faster, with no gain in what the week
allows. Usage is read before every start, and only the main process writes.

## Locks

Two lock files keep writers apart: `data/library.lock` for the library's stores, records and the vault's paper and
concept folders, and `data/discovery.lock` for the candidates store and the Discovery folder. A run that needs both
always takes the library lock first. Dry runs and status commands take none. A lock left by a process that has
died is cleared, and so is an empty lock file more than about a minute old (a process stopped before it wrote its
id), which status and the app already show as free. Every take and release is logged by month under
`data/logs/lock_history/`. `zotwise logs slim --apply` takes both locks, library first, and stops with exit 5 while
either is held. After a Ctrl-C while a Batch API run polls, the run line is appended to the run log without the
library lock (the log is append-only), and the open batches stay for the next run to collect.

## Refusal fallback (opt-in)

The model may decline some papers on safety grounds. By default nothing is sent anywhere else: the paper is listed as refused. Each step has a list of other models to try, empty by
default:

```toml
extract_refusal_models = ["claude-opus-5-5:high", "claude-opus-5:high"]   # example, off unless you set it
```

The list is tried in order, and only what a model refused goes on to the next one. Ingest starts it once a paper is
held on its own model (the third refusal); from there one refusal is enough to go on to the next listed model in the
same run. Summaries and equations start it at the first refusal; consolidate and the concept map's naming run once more
on each listed model while refused. The fallback starts a new session naming the listed model, so the record says which
model wrote it. `--no-fallback` turns it off for one run.

`zotwise ingest --refused` uses the same list for papers refused before: each starts on the first listed model that has
not refused it, and a paper every listed model has refused goes to the last one. A list may not name the step's own
model, so change the model first when a former main model moves to the list.

## Logs

Every command writes its full log to `data/logs/runs/<run id>.log`, and its default output ends with that path.
The log's last line is the command's exit code, `exit: N`, written on a signal (128 plus the signal) and on an
exception (1) too, so History reads a command typed in a terminal as exactly as a job the app started. Logs from
before that line are read from their own end and the run record.
`--quiet` (`-q`) prints only the start line, a live progress line and one result line; `--verbose` (`-v`) prints
warnings and full lists. Session transcripts are kept per paper or batch and slimmed after their run has read them
(tool results are replaced by their length); `zotwise logs status` shows sizes and what slimming would save.
