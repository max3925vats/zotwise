# Getting started

## Requirements

- **macOS.** The scheduled runs use launchd, and the optional keys live in the macOS Keychain.
- **[Zotero 7](https://www.zotero.org)** with its local API turned on (Settings, Advanced, "Allow other applications
  on this computer to communicate with Zotero"). In Zotero's Sync settings, set file downloads to "at sync time" so
  PDFs added on other devices reach local storage.
- **An [Obsidian](https://obsidian.md) vault**, kept fully downloaded if it lives in iCloud.
- **A Claude subscription with [Claude Code](https://claude.com/claude-code)** 2.1.354 or later (Opus 5.6, the default
  model, needs it; `claude update` updates it) installed and logged in
  (`claude auth status`).
- **[uv](https://docs.astral.sh/uv/)**, which installs the right Python (3.11) for you.
- **poppler** for the equations pass (`brew install poppler`).

## Install

zotwise is installed from its GitHub repository. The PyPI package holds the name only: it does not run outside a
clone, so do not `pip install zotwise`. The configuration and data folder live in the checkout, so clone it where
you want it to stay:

```bash
git clone https://github.com/max3925vats/zotwise.git
cd zotwise
uv sync
```

Run commands with `uv run zotwise ...`, or activate the environment once with `source .venv/bin/activate`.

## Configure

```bash
uv run zotwise config init     # or: cp config.example.toml config.toml
```

Set at least `vault_root` (your vault's absolute path). Every value written as `/path/to/...` or `<...>` is a
placeholder that `zotwise doctor` will fail on until you replace it or comment it out. The optional service
settings make the network steps faster: `crossref_mailto` (your email, sent to Crossref only), `openalex_api_key`,
`s2_api_key` (Semantic Scholar) and `hf_token` (Hugging Face). The three keys are secrets and `config.toml` is
ignored by git. Edit the file directly, or change one value at a time with `uv run zotwise config set KEY VALUE`
(add `--apply` to write it). See [Configuration](configuration.md) for every setting.

## Check the install

```bash
uv run zotwise doctor
```

One line per check: Python and the packages, `config.toml` and its placeholders, Claude Code (a warning when it is older than a
configured model needs) and whether it is signed in (`claude login`), each pinned skill's hash, the vault and data folders, Zotero's local API, the Reference
collections (`reference`), the collection ticked discovery papers go to (`add ticked`, which says the collection will be created when it is not found in Zotero, and says it was not checked when there is no Zotero snapshot yet: `zotwise zotero inventory` makes it checkable) and whether Zotero takes
those writes with a key in the Keychain (`zotero writes`, at the host and port of `zotero_api`), locks (a stale one, or who holds a live one), the logs'
size and unslimmed transcripts (`logs`), and on macOS the optional Keychain entries and the scheduled runs, the
nightly collect included. The `claude login` and `zotero writes` lines both say `(not tried)`: doctor checks that
you are signed in and that a key is stored, and never starts a session or sends a write. Fix anything marked fail
and run it again. A warn names what it leaves off, such as ticked
papers waiting until Zotero takes writes, or the Batch API route until its key is stored; fix it when you want that.
With Zotero closed, `uv run zotwise doctor --no-zotero` skips only the two Zotero checks, which show as
`skipped` rather than ok; the claude sign-in is still checked.

## A first ingest on a few papers

See the queue first. Nothing is written:

```bash
uv run zotwise ingest -n
```

Then extract a handful, for example from one collection:

```bash
uv run zotwise ingest -l 3 -c "My first collection"
```

Each paper takes a few minutes in its own Claude Code session. When the run ends, the notes are in
`Literature/Extractions/` in your vault and the concept pages in `Literature/Connections/Concepts/`. Then:

```bash
uv run zotwise check              # check the new records against their PDFs
uv run zotwise check calibrate    # once you have a few dozen papers: measure the thresholds on your library
uv run zotwise ingest status      # failures, refusals, holds
```

## Ask from the Claude app

```bash
uv run zotwise mcp --print-config
```

Paste the printed block into the Claude desktop app's MCP settings, add the `ask-library` skill from `skill/`, and
restart the app. See [Ask](how-it-works/ask.md).

## Keep an eye on it

```bash
uv run zotwise control status    # what runs, what waits and why, usage against the caps
```

The same snapshot is available to a chat through a second tool server (`uv run zotwise mcp --print-config
--control`), and the [zotwise app](app.md) puts it, with every action, in a Mac window. See
[Control from chat and the terminal](control.md).

## The schedules

When a few manual runs look right, install the two scheduled runs:

```bash
scripts/weekly_run.sh -n           # what each step would do; runs nothing
scripts/weekly_run.sh --install    # launchd, day and time from [weekly_run] in config.toml
scripts/discovery_run.sh -n        # preconditions, then the discovery plan
scripts/discovery_run.sh --install # launchd, day and time from [discovery_run]; empty: two days before the weekly run, 06:00
scripts/discovery_run.sh --install-nightly # launchd, every night at discovery_collect_time: fetch and score only
```

After changing either run's day or time, install it again; `zotwise doctor` warns when an installed run's time
differs from `config.toml`.

Before relying on them, set the usage caps in `[usage]` to leave the share of your week you want for yourself (see
[Automation](how-it-works/automation.md#usage-caps-and-waits)), and set up the discovery lists of journals, authors
and queries (see [Discovery](how-it-works/discovery.md)).

Prefer to have an agent do this? Point Claude Code at [Set up with an agent](agents/setup.md).
