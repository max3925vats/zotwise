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

A chat then has these tools:

| Tool | What it returns |
|---|---|
| `status` | One snapshot: what is running, locks, the last weekly and discovery runs, usage against the caps, papers waiting and on hold, concepts, discovery, schedules and the latest notes |
| `actions` | The actions a chat may dry-run, each with its help and parameters |
| `dry_run` | Runs one of those actions and returns its output; a long one starts as a job |
| `jobs`, `job_log` | The control jobs, newest first, and the end of one job's log |
| `holds` | Why each held or refused paper is held, and the action that clears it |
| `report` | The latest weekly or discovery note |
| `doctor` | The install checks |

Ask it things like "what is zotwise doing right now?", "why are these papers on hold?" or "what would the next
ingest pick up?". A chat only looks and dry-runs. It never starts a run that writes, costs money or starts model
work, and it never starts Batch API work. When you ask it to run something, it tells you which action and choices to
start from the app or a terminal.

## The same from a terminal

| Command | What it does |
|---|---|
| `zotwise control status` | The same snapshot as the chat's `status` |
| `zotwise control actions` | Every action, by group, with markers; `--chat` lists only what a chat may run, `--group G` one group |
| `zotwise control help [ACTION]` | What an action does, its warning, its choices and its command's `--help`; no name lists the groups |
| `zotwise control holds` | Every hold and refusal, with the action that clears each |
| `zotwise control report weekly`, `report discovery` | The latest weekly or discovery note |
| `zotwise control jobs`, `log JOB` | The control jobs, and the last lines of one job's log (`--lines N`) |
| `zotwise control start ACTION [--param NAME=VALUE ...]` | Checks the action and prints the command it would run |
| `zotwise control start ACTION ... --yes` | Runs it; a long one starts as a job |
| `zotwise control stop JOB` | Stops a running job |

Every command takes `--json` for one JSON object. For example:

```bash
uv run zotwise control help ingest
uv run zotwise control start ingest --param limit=5          # prints what would run
uv run zotwise control start ingest --param limit=5 --yes    # runs it, as a job
uv run zotwise control jobs
```

The markers in the actions list say what each action does: `chat` (a chat may run it), `long` (it starts as a job),
`model` (it starts model sessions), `write` (it changes stores, records or notes) and `destructive` (it is hard to
take back, such as re-extractions, merges and their reverts).

## What is checked before a start

A start is refused, with one plain line saying why, when:

- a chat asks for anything other than a read-only action or a dry run;
- the action would use the Batch API or another paid service and you did not allow it (`--allow-batch` in the
  terminal; the app asks for a dollar limit). Without that permission, model work is forced onto your subscription,
  whatever the route settings say;
- a lock the action needs is held, naming what holds it;
- the usage caps of its task are reached (see [usage caps](how-it-works/automation.md#usage-caps-and-waits));
- a model action asks for more than the `[control]` limits allow: `max_papers`, `max_concepts`, `max_equations` and
  `max_candidates` (see [Configuration](configuration.md#control-limits)).

## Jobs

A long action starts as a job that runs on its own, so it keeps going when the app or the chat that started it
closes. Its output goes to `data/logs/control/<job id>.log`, and every start, refusal and stop is one line of
`data/logs/control/actions.jsonl`. A short action runs straight away (two minutes at most) and returns its output.

## Changing settings from the terminal

`zotwise config` reads and changes `config.toml`; see
[Configuration](configuration.md#changing-a-setting-from-the-terminal-or-the-app).
