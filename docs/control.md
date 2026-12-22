# Control from chat and the terminal

Everything the [zotwise app](app.md) shows and starts goes through one layer, `zotwise control`. You can use the
same layer from a terminal, and a chat in the Claude app can use it through a second tool server. All three see the
same state and the same list of actions, and all three are checked the same way before anything runs.

| From | Can see the state | Can dry-run | Can start real runs |
|---|---|---|---|
| A chat in the Claude app | yes | yes | no |
| The terminal (`zotwise control`) | yes | yes | yes, with `--yes` |
| The zotwise app | yes | yes | yes, after a confirm step |

## Ask a chat what zotwise is doing

The control server is a separate tool server from the [ask server](how-it-works/ask.md). Print its block and add it
to the Claude desktop app's MCP configuration beside the ask server's, then restart the app:

```bash
uv run zotwise mcp --print-config --control
```

After you update zotwise, restart the app that runs `zotwise mcp` (the Claude desktop app, for both servers): a
running server keeps the code it started with until then.

To tell whether the chat tools and the app are current: `zotwise --version` prints the version and the commit your
zotwise folder is at. The status (the chat's `status` and `zotwise control status`) begins with a `zotwise` section:
the version, the commit the process loaded when it started and the folder's commit now. When the files under `src/`
or `scripts/` (their paths and contents) differ from those the process loaded when it started, the server runs older
code, and the text line says to restart the Claude app; edits not yet committed count, a commit that changes only
specs or docs does not. The status also gives
`app_sha256`, the hash of `app/zotwise.html` as it is in the folder now. The app's Settings ends with the commit it
was published from beside zotwise's, and says to republish the app (or update the folder) only when the folder's
page is not the one it was published from.
It never says to restart the Claude app: the app reads a fresh status each time, from a process that loaded the
folder as it is, so it cannot see a chat server's older code; ask the chat for its `status` to see that.

The status's `runs_history` section is the list the app's History page shows. `top` holds the scheduled runs
(`scheduled_ingest`, `scheduled_discovery`, `nightly_collect`), each with `installed`, `next` and its `last` run.
`groups` holds every other run in groups by kind (`batched`, `consolidate`, `summaries`, `triage`, `checks_map`,
`other`), newest first, read from each command's run log in `data/logs/runs/`, the run records in
`data/run_log.jsonl`, `data/auto_run.log` and the control jobs. Each row gives `name`, `started`, `ended`, a short
`outcome`, `result` and `result_why`, `log`, `started_by` (`typed`, `app`, `batched`, `scheduled_ingest` or
`scheduled_discovery`) with `started_in` naming the runner, and `job` for a run the app started; a consolidate row
adds `run_id` and `revert` (`applies`, `still_applied`, `applied`, `reverted`). A typed command's `result` comes from the
`exit: N` line its run log ends with; a log from before that line is read from its own end and the run record. Dry runs, read-only commands and lab
experiments are left out. `bounds` gives the caps: at most `max_runs` (50) runs per group within `max_days` (90)
days, and `left_out_by_cap`, how many runs within the days the cap left out. `last` is the most recent zotwise command that took the library
or the discovery lock, from the lock history (`logs/lock_history/`, this month's file, or last month's when this month
has no take): `name` (its History name; the scheduled or batched run that started it when one did), `command` (the
holder's words), `started`, `ended` (null while it holds the lock), `result`, `result_why`, `outcome` and `log` as
History reads its run log. Experiments and `ask eval` count; dry runs and the app's background snapshot check (holder
`zotero inventory --if-changed`; a typed `zotero inventory` still counts) do not, so the run before shows; a take with no run log keeps the
holder's words as `name` and a null `result`; with no take on file `last` is null.

A weekly run killed from outside (a restart or logout during the run) leaves no end line in `weekly_run.log`. The
status reads the process id the run's start line names: while it lives the run is running, unless the Mac booted after the run began (the
restart killed it, and another process has the id) or the process with that id started after the run did (the run was
killed hard and its id handed on); once it is gone the last weekly run reads "stopped (no end line)", with its last line's time and `scripts/weekly_run.sh --now` to run
it again, since nothing resumes it. A run from before the script wrote its process id reads the same at once when
it began before the Mac last booted; one that began after reads "running or stopped" for two days, then stopped. A run stopped by a signal (an unload, a logout, a stop from the app) writes its
end line, "stopped (SIGTERM)" or the like, and gets the same command. `zotwise doctor` warns of both the same way. Locks
and a discovery run read the same way: a lock, or a wait to take one, recorded before the Mac last booted, or whose
process id now names a process that started after it, is a dead run's, so the lock reads free and the discovery run
stopped, and the next command that takes the lock clears it.
That end line, the note and the notification need the 60-second stop grace (`ExitTimeOut`) the install writes into
the schedule; a schedule installed before it was written has launchd's 20 seconds, and doctor warns of it with the
install command (`scripts/weekly_run.sh --install`, run while no run is going).

A chat then has these tools:

| Tool | What it returns |
|---|---|
| `status` | One snapshot: what is running, locks, the last weekly and discovery runs, usage against the caps, papers waiting and on hold, concepts, discovery, schedules, the latest notes and the run history (`runs_history`) |
| `actions` | The actions a chat may dry-run, each with its help and parameters |
| `dry_run` | Runs one of those actions to its end and returns its output. It records no job and changes no store, note or setting; a dry run that does work keeps only its own run log in `data/logs/runs/`, and a read-only command keeps none |
| `jobs`, `job_log` | The control jobs, newest first, and the end of one job's log |
| `holds` | Why each held or refused paper is held, and the action that clears it |
| `report` | The last weekly or discovery run's own note, or why there is none (a run stopped before it wrote one) |
| `doctor` | The install checks, one result per check: ok, warn, fail or skipped (the Zotero checks when Zotero is left out) |

What the status lines mean, where people misread them most:

- **Last discovery run** is given in parts: the feeds, the triage and the note, for example
  `feeds ok · triage stopped at 72 of 310 (usage cap: ...) · no note`. "ok" alone is only ever the feeds. A triage
  with no record of its own says "not finished" only while the run holds its lock or waits for usage, and
  "stopped" after.
- **Result.** Every run in the last runs (weekly, discovery and auto run) and every control job has a `result`
  and a short `result_why`. `finished` includes a run that had nothing to do ("nothing extracted", "nothing due",
  triage skipped). `stopped` is a run that ended partway without anything breaking: a usage cap (exit 3), a lock
  held by another run (exit 5), a signal or a stop by hand (any exit above 128), no end line with the process gone,
  a discovery run whose triage stopped, a job with no exit code. `error` is a run that broke: exit 1, 2 or 4 (or
  another code), a weekly `end: failed (<step> exited N)`, a discovery run whose feeds all failed. `running` is a run
  still going. A discovery run (or night) where only some feeds failed is partial: its result follows its triage
  and note (a night reads `finished`), and its `result_why` names the failed feeds, for example `Europe PMC failed;
  asked again next run`; the app shows that why in amber beside a green dot. The status's
  `discovery.collected_through` gives each dated feed's collected-through day, amber in the app when it is more
  than 7 days behind the newest run. The
  result is read from end lines, exit codes and the parts of the outcome, never from words in the outcome text, and
  the app's History dots follow it. Examples of `result_why`: `weekly usage cap`, `stopped by SIGTERM`,
  `nothing extracted`, `exit 2`, `consolidate exited 1`. A weekly step whose command exits 1, 2 or 4 fails the
  run: the step is recorded `failed` with its code, the run ends `end: failed (consolidate exited 1)` and the note
  and notification say failed; a cap, a held lock or a signal still reads stopped. So does a consolidate the
  session refused partway (a safety refusal, which exits 1 as an error does): the step and the run read stopped,
  why `consolidate refused partway`, while one that applied some parts and then broke still fails. An older weekly
  record that ended `end: stopped` on a step that exited 1, 2 or 4 is read as an error too, and an older refusal
  partway reads stopped whichever way it ended. A control job's outcome words follow its
  result: exit 3 reads `stopped at a usage cap`, exit 5 `stopped: another run holds the lock`.
- **Waiting for usage (weekly run)**, or discovery run or auto run: a scheduled run waiting for the 5-hour usage
  window. It lets go of its locks while it waits, so it shows under no lock and no job; the line comes from the
  run's own log, says until when, and the run goes on by itself. A run stopped during its wait (its end line, a
  restart since the wait began, or its process gone: the waiting line names it) no longer shows. **Waiting for a lock (weekly run)** is the weekly run at its start
  waiting, up to 2 hours, for another run to let go of the library lock; **Waiting for a lock (auto run)** is an auto
  run whose lock another run took while it waited for usage, waiting up to 2 hours for it. A lock wait goes on as soon
  as the lock is free, and gives up at its until.
- **Waiting for triage** is the weekly triage queue itself, the number `zotwise discovery status` prints. Papers held
  out of weekly triage (and the explore run they belong to), explore-only papers and backlog or backfill papers have
  lines of their own. "Above the bar" always means the bar in use.
- **Usage** gives the reading's age and what wrote it (`weekly 80.0% ...; from a map log last written 8 h ago`), says
  `over the ingest weekly cap` when a reading is at or over it, and `rejected until <time>` when the service was
  refusing sessions. A window shown as "reset since the reading" started anew after the reading: there is no
  number for it yet, which is not 0. Only session logs hold readings: an experiment's reading counts only while no
  production session has logged since, for the status and every cap check alike; the ask server's log, run logs
  and the scripts' logs never end or replace a reading.
- **Extracted papers per model** counts each paper under the model its newest extraction asked for.
  `refused_then_extracted_elsewhere` counts those one model refused and another, not the configured one, extracted;
  a paper extracted by the model that refused it before is not counted, and the fallback list plays no part.
- **Last successful render** is recorded by every render of the configured vault (`all`, `render`, `hubs`, and
  the render inside ingest, summaries and the weekly run); it reads "not recorded yet" until the first one after an
  update.
- **Notes** are each run's own, from its own record; a run that wrote no note says so. A weekly run stopped at a
  step still writes its note.
- The JSON status carries `"schema": 2` since its keys were renamed; the app asks you to update zotwise when an
  older one answers schema 1.

Ask it things like "what is zotwise doing right now?", "why are these papers on hold?" or "what would the next
ingest pick up?". A chat only looks and dry-runs. It never starts a run that writes, costs money or starts model
work, and it never starts Batch API work. When you ask it to run something, it tells you which action and choices to
start from the app or a terminal.

## The same from a terminal

| Command | What it does |
|---|---|
| `zotwise control status` | The same sections as the chat's `status`, read with config.toml as it is now (the chat's tool server reads config.toml once, when it starts, and one server serves every chat: after a settings change, restart the Claude app to see it there) |
| `zotwise control actions` | Every action, by group, with markers; `--chat` lists only what a chat may run, `--group G` one group |
| `zotwise control help [ACTION]` | What an action does, its warning, its choices and its command's `--help`; no name lists the groups |
| `zotwise control holds` | Every hold and refusal, with the action that clears each |
| `zotwise control report weekly`, `report discovery` | The last weekly or discovery run's own note, or why there is none |
| `zotwise control jobs`, `log JOB` | The control jobs, and the last lines of one job's log (`--lines N`) |
| `zotwise control start ACTION [--param NAME=VALUE ...]` | Checks the action and prints the command it would run |
| `zotwise control start ACTION ... --yes` | Runs it; a long one starts as a job |
| `zotwise control stop JOB` | Stops a running job |

Every command takes `--json` for one JSON object. For example:

```bash
uv run zotwise control help ingest
uv run zotwise control start ingest --param limit=5          # prints what would run
uv run zotwise control start ingest --param limit=5 --yes    # runs it, as a job
uv run zotwise control start weekly_run.dry_run --yes --foreground   # a read or dry run, to its end, here
uv run zotwise control jobs
```

`--foreground` runs a read action or dry run to its end in the terminal and prints what it printed, never as a job;
the app's review uses it to show a long dry run (the weekly run's) before you confirm. A start that changes things
is refused with it.

A parameter that takes several values takes `--param` once per value. Keys and ids may also come in one value,
separated by spaces or commas; concept names, which hold both, are one per line and never split on a space or a
comma (`--param "concepts=protein A chromatography" --param "concepts=ion exchange"`).

The markers in the actions list say what each action does: `chat` (a chat may run it), `long` (started from the app or a terminal, it runs as a job; a chat's dry run of it runs to its end instead),
`model` (it starts model sessions), `network` (it sends requests to outside services), `paid` (it can send paid
API requests: always, on the Batch API route, or where config.toml routes it), `write` (it changes stores, records
or notes) and `destructive` (it is hard to take back, such as re-extractions, merges and their reverts).

## What is checked before a start

A start is refused, with one plain line saying why, when:

- the action is parked: the PaperQA2 benchmark (`ask.bench.index`, `ask.bench.run`) cannot be started from a chat,
  the app or the terminal while its model cannot run PaperQA2's agent; its dry runs still work;
- a chat asks for anything other than a read-only action or a dry run;
- the action would use the Batch API or another paid service and you did not allow it (`--allow-batch` in the
  terminal; the app asks for a dollar limit). Without that permission, model work is forced onto your subscription,
  whatever the route settings say;
- a lock the action needs is held, naming what holds it;
- the usage caps of its task are reached (see [usage caps](how-it-works/automation.md#usage-caps-and-waits)). The
  discovery run (`discovery.run`, `discovery_run.now`) is the exception: it is not refused at the triage caps,
  because fetching and scoring use no model; its triage stops at the cap and names it;
- a model action asks for more than the `[control]` limits allow: `max_papers`, `max_concepts`, `max_equations` and
  `max_candidates` (see [Configuration](configuration.md#control-limits)).

## Jobs

A long action started from the app or a terminal starts as a job that runs on its own, so it keeps going when the
app closes. A chat's dry run is never a job: it runs to its end and returns its output. Its output goes to `data/logs/control/<job id>.log`, and every start, refusal and stop is one line of
`data/logs/control/actions.jsonl`, except a chat's dry runs and the checks before a start (a start without
`--yes`), which leave no line. The app's review runs its dry-run twin in the foreground (`--yes --foreground`), so
that twin is logged. A short action runs straight away (two minutes at most) and returns its output; a read action
run with `--foreground` gets ten minutes. One that is cut off by its limit ends as `timed_out` ("ran partly and may
have changed things"), and the terminal start exits 1. Ctrl-C during such a run ends the command with it and logs
the start as `stopped`. A job still ending after a stop (it can take a while: the weekly run stops its step and
writes its note first) can be stopped again, which sends the same signal; to end it at once, `kill -9 -<pgid>` with
the job's `pgid` from `zotwise control jobs --json`.

## Changing settings from the terminal

`zotwise config` reads and changes `config.toml`; see
[Configuration](configuration.md#changing-a-setting-from-the-terminal-or-the-app).
