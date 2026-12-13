# AGENTS.md

Guidance for coding agents working in this repository. In the private development repository, its `CLAUDE.md` wins
wherever it and this file differ.

## What zotwise is

zotwise turns a Zotero library into Obsidian paper notes and concept pages. It reads Zotero through its local API,
runs one Claude Code session per paper with a pinned extraction skill to write a JSON record, checks each record
against its PDF with code, and renders notes and concept pages with no model calls. Around that it builds a citation
graph and related papers, merges concept names, writes cited concept summaries, transcribes equations from page
images, serves the library to the Claude app as a read-only MCP tool server, and runs a weekly discovery of new
papers. How the parts fit: the [Architecture](https://max3925vats.github.io/zotwise/architecture/) page.

## Rules

- **Zotero is never written.** It is read only through its local API. Commands need Zotero running.
- **Never edit `skill/`.** Each folder there is a pinned release named in its `PINNED` file and checked by hash
  (`zotwise doctor`). Skill changes arrive as a new pinned copy.
- **Never overwrite an existing extraction record** in `data/`. `data/` is untracked: records, index files, logs,
  stores.
- **No model calls in rendering.** A note-format change is a re-render, never a re-extraction. Any change to what
  notes or concept pages contain raises `RENDER_FORMAT_VERSION` in `src/zotwise/render/format_version.py` by one,
  in the same commit.
- **Code explains itself.** Code, comments, docstrings, tests and config comments never point to an outside
  document, ticket or decision; they say why in place. `tests/test_no_doc_references.py` enforces it.
- **No em dashes** in any generated text, template, label, log line or commit message.
- **Secrets.** `hf_token`, `openalex_api_key` and `s2_api_key` in `config.toml`, and the Anthropic key and mail app
  passwords in the macOS Keychain, are never printed, logged, committed or copied, and each goes only to its own
  service. The Scholar Alerts addresses in `config.toml` are never printed or written anywhere else.
- **The briefing folder** (`briefing_concepts_dir`, default `Concepts` at the vault root) is never written; only its
  file names are read.

## Commands an agent may run

```text
zotwise zotero inventory
zotwise all
zotwise hubs --dry-run
zotwise ingest --dry-run [--workers N] [--route R]
zotwise ingest --refused --dry-run
zotwise ingest status
zotwise refs status
zotwise db build
zotwise db status
zotwise check calibrate [--sample N]
zotwise check [--items KEY ...] [--dry-run] [--suspects]
zotwise consolidate --dry-run
zotwise merges review
zotwise summaries --dry-run [--workers N] [--route R]
zotwise summaries status
zotwise equations fill --dry-run [--workers N] [--route R]
zotwise equations status
zotwise map status
zotwise map build --dry-run
zotwise map place [--dry-run]
zotwise map regroup          (writes a proposal only; --accept and --reject are the person's)
zotwise mcp --print-config
zotwise discovery status
zotwise discovery cuts
zotwise discovery run --plan
zotwise discovery labels sync
zotwise discovery feeds
zotwise logs status
zotwise logs slim            (dry run only; --apply is the person's)
zotwise doctor --offline
zotwise control status|actions|holds|jobs [--json]
zotwise control help [ACTION]
zotwise control log JOB
zotwise control report weekly|discovery
zotwise control start ACTION [--param NAME=VALUE ...]   (without --yes: it only prints what would run)
zotwise config show
zotwise config set KEY VALUE   (without --apply: it only prints the change)
scripts/weekly_run.sh --dry-run
scripts/auto_run.sh --check ...
uv run pytest -q
```

Before a commit: `uv run pytest`, `uv run ruff check`, `uv run mypy src`.

## Commands that belong to the person

These start Claude Code sessions on the person's subscription, or Batch API requests that cost money, or use the
network on their behalf. Do not run them; say what they would do and let the person run them.

- `zotwise ingest` without `--dry-run`, `zotwise ingest --refused` and `ingest rerun`: extraction batches.
- `zotwise consolidate`, `zotwise summaries`, `zotwise equations fill` without `--dry-run`.
- `zotwise map build` without `--dry-run`, `zotwise map name` (it starts a naming session), and
  `zotwise map regroup --accept` or `--reject`.
- `zotwise experiment` other than its `--dry-run` forms and `report`.
- `zotwise ask eval` without `--dry-run`.
- `zotwise ask bench paperqa index` and `zotwise ask bench paperqa run` without `--dry-run` (the run sends
  Messages API requests that cost money). The PaperQA2 benchmark is parked (2026-12-01): Opus 5.5 rejects the
  forced tool choice its agent needs, so neither runs until it is unparked.
- `zotwise discovery run` without `--dry-run` or `--plan`, `discovery triage`, `discovery backlog triage`,
  `discovery backfill triage`, and `discovery triage-trial` without `--score`.
- Anything with `--route batch_api` that is not a dry run.
- `scripts/weekly_run.sh` and `scripts/discovery_run.sh` without `--dry-run` (they are the real runs;
  `--install` and `--uninstall` change launchd), and `scripts/auto_run.sh` without `--check`.
- `zotwise logs slim --apply`: it rewrites transcripts in place.
- `zotwise control start --yes` and `zotwise control stop` (they run or stop actions), `zotwise config set --apply`
  and `zotwise config init` (they write `config.toml`).
- Network commands: `zotwise refs resolve`, `zotwise related compare`, `zotwise discovery run --dry-run`,
  `discovery score`, `discovery topics --recompute`, `discovery library-abstracts`, `discovery vectors`,
  `discovery alerts fetch`, `discovery alerts match`, `discovery alerts rematch` (without `--status`),
  `discovery backlog harvest`, `discovery backfill harvest`,
  `discovery backlog rank`, `discovery backfill rank` and `discovery fit` without `--no-enrich`, and
  `uv run pip-audit`.

## Locks

Writers take `data/library.lock` (the library's stores, `out/`, the vault's paper and concept folders) or
`data/discovery.lock` (`discovery.sqlite`, the Discovery folder), or both, always library first. Every take and
release goes to `data/logs/lock_history/<YYYY-MM>.jsonl`.

## Setting zotwise up for someone

Follow the [setup guide](https://max3925vats.github.io/zotwise/agents/setup/) (`docs/agents/setup.md`).
