# Set up with an agent

This page is written for a coding agent (Claude Code or similar) setting zotwise up for a person. Follow the steps
in order. Run `zotwise doctor` after each step and do not go on while it reports a fail that the step should have
fixed. Ask the person where this guide says to; do not guess their paths or collections.

## Ground rules

- **Zotero is never written.** zotwise reads it through the local API only. Do not use any other Zotero tool to
  change the library on the person's behalf.
- **Never edit `skill/`.** Those folders are pinned releases checked by hash.
- **Model sessions are the person's.** Commands that start model sessions use their Claude subscription (or API
  credits). Run them only where this guide says, on a few papers, and say first what they will do. See the list in
  [AGENTS.md](https://github.com/max3925vats/zotwise/blob/main/AGENTS.md).
- **Secrets stay put.** `hf_token`, `openalex_api_key` and `s2_api_key` go in `config.toml` only; the Anthropic key
  and mail app passwords go in the macOS Keychain only. Never print, log or commit them. Ask the person to type them
  in themselves.

## Steps

### 1. Check the requirements

Confirm macOS, Zotero 7 running with its local API on, Claude Code logged in (`claude auth status`), uv installed,
and poppler (`pdftoppm -v`). Ask the person to turn on Zotero's local API if `curl -s
http://localhost:23119/api/users/0/items?limit=1` does not answer.

### 2. Install

```bash
git clone https://github.com/max3925vats/zotwise.git
cd zotwise
uv sync
uv run zotwise doctor --no-zotero
```

Expect fails for `config.toml` only.

### 3. Configure

```bash
uv run zotwise config init        # copies config.example.toml to config.toml when there is none
```

**Ask the person:**

- the absolute path of their Obsidian vault (`vault_root`), and whether it is in iCloud (if so, ask them to keep the
  vault folder downloaded);
- which one or two Zotero collections to start with (`scope_collections`, or `--collection` on the first runs);
- whether they want to provide `crossref_mailto` (their email, sent to Crossref only) and the optional API keys.

Leave the vault folder settings (`paper_dir`, `hub_dir` and the others) at their defaults unless the person asks.
`uv run zotwise config set KEY VALUE` shows the change to one setting; show it to the person and add `--apply` with
their go-ahead. The secret keys and mail addresses cannot be set this way: ask the person to type them into
`config.toml` themselves. Then:

```bash
uv run zotwise doctor
```

### 4. A first ingest on a few papers

Show the queue, then extract three papers. Tell the person this starts three Claude Code sessions on their
subscription, a few minutes each.

```bash
uv run zotwise ingest -n -c "<collection>"
uv run zotwise ingest -l 3 -c "<collection>"
uv run zotwise doctor
```

Ask the person to open one of the new notes in Obsidian and confirm it looks right.

### 5. Integrity checks

```bash
uv run zotwise check
uv run zotwise check --suspects
```

The thresholds (quote 80, title 85, a page unreadable under 200 characters or over 5% bad characters) are defaults
calibrated on one library. Once the person has a few dozen papers extracted, run `uv run zotwise check calibrate`
and show them the proposal at the end of `data/checks/calibration.md`; change the thresholds in `config.toml` only if
they agree.

Row check results stay in the corpus database (a `check` column on results and parameters); notes show only the
`Checks:` count line. If a paper is held as the wrong PDF and the person confirms the PDF is right,
`uv run zotwise ingest release KEY` clears the hold for that exact file.

### 6. Ask from the Claude app

```bash
uv run zotwise mcp --print-config
```

Show the person the block and where it goes in the Claude desktop app's MCP settings, and point them to
`skill/ask-library` to add as a skill in the app. They restart the app themselves.

If they want a chat to be able to see what zotwise is doing (what runs, holds, usage, the latest notes), the control
server goes beside it; it only looks and dry-runs:

```bash
uv run zotwise mcp --print-config --control
```

The zotwise app is optional and the person installs it themselves from the Claude desktop app; point them to
[The zotwise app](../app.md).

### 7. Discovery lists

Discovery reads three hand-edited files in `data/discovery/`. **Ask the person** for the journals, authors and
search topics they follow, then write:

```toml
# data/discovery/watchlist.toml
[[journal]]
name = "Journal name"
issn = ["1234-567X"]
section = "close"          # or "adjacent"

# data/discovery/authors.toml
[[author]]
name = "Author name"
openalex_ids = ["A1234567890"]
confirmed_by = "<who checked the ID>"   # an author with this empty is left out

# data/discovery/queries.toml
[[query]]
name = "Topic"
section = "close"
europepmc = "<Europe PMC query>"
findpapers = "<findpapers query>"   # optional
```

Validation is strict: an unknown key or a malformed ISSN stops the run with the file and key named. Then:

```bash
uv run zotwise discovery status
uv run zotwise discovery run --plan
```

### 8. The scheduled runs

```bash
scripts/weekly_run.sh -n
scripts/discovery_run.sh -n
```

**Ask the person** which day and time suits the weekly run (`[weekly_run]`) and the discovery run
(`[discovery_run]`; left empty it starts two days before the weekly run, at 06:00), how many papers a week at most
(`max_papers`), and what share of their weekly usage the runs may take (`[usage] weekly_max`, default 60). Then
install both, with their go-ahead:

```bash
scripts/weekly_run.sh --install
scripts/discovery_run.sh --install
uv run zotwise doctor
```

The last doctor run should show both launchd agents installed.

## Done

Tell the person what was set up, where the notes are, when the next runs are, and that `zotwise ingest status` and
the weekly note in `Literature/Runs/` are where to look when something stops.
