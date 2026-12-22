# Configuration

All settings live in `config.toml` at the root of your checkout, copied from `config.example.toml`, which documents
every one in place. A setting left out takes its default. This page groups them; the template has the full
comments.

## Changing a setting from the terminal or the app

You can edit `config.toml` in any text editor. `zotwise config` does the same from the terminal, one value at a
time, and the app's Setup page uses it underneath:

```bash
uv run zotwise config init                         # copy the template to config.toml when there is none
uv run zotwise config show                         # every key: its value, comment and doctor's verdict
uv run zotwise config set ingest_limit 10          # shows the change; writes nothing
uv run zotwise config set ingest_limit 10 --apply  # writes it, after keeping a copy of the old file
                                                   # in <data_dir>/config-backups/ (it holds your keys; two
                                                   # writes in one second keep two copies, the second numbered -2)
uv run zotwise config set usage.weekly_max 50      # a key inside a table: weekly_run, discovery_run, usage,
                                                   # usage.TASK or control
```

A change that would leave the file invalid is refused before anything is written, and a change to either schedule
warns when the two runs would start under 12 hours apart. The secret keys and the Scholar Alerts addresses are
never set this way, because the value would stay in your shell history: type those into `config.toml` yourself.
`config show` masks them.

For a key you have not set, `config show` prints the value zotwise actually runs with, marked `(default)`. That is
not always the template's value: the template suggests a `model`, a `zotero_api` and the related-paper cut-offs, but
left out of `config.toml` the code has none, so the line says what that means (`not set: ingest refuses`). Where an
empty value turns a feature off (the embedding model, the related-paper cut-offs, a refusal fallback list, the
discovery cuts) the line reads `off`; where empty means something else it says so (`none: the whole library` for
`scope_collections`). A value taken from elsewhere is shown resolved, such as `ask_model` from `model`. A key you set
to an empty value also shows what the code makes of it, such as `discovery_run.weekday = "" (in force: Sunday)`.

Two kinds of old keys still load. A moved key is still used, standing in for its new place until you move it:
`[weekly_run] five_hour_max` and `weekly_max` (now `[usage]`), `ask_five_hour_max` and `ask_weekly_max` (now
`[usage.ask_eval]`). A retired key is accepted and ignored: `consolidate_route`, `consolidate_fallback` and
`alert_title_rule`. `config show` marks each (`warn: moved to ...` or `warn: retired and ignored`) and counts them
in its last line; `config set` takes neither.

`config show --json` gives the same per key: `value` (as written, or null), `origin` (`config` or `default`),
`in_force` and `in_force_text` (the value the code uses, and how the line reads it), `off` (true when that value
turns the feature off), `kind` (`current`, `moved`, `retired` or `unknown`) and `moved_to`, besides the template's
value and comment, the placeholder flag, doctor's verdict and whether `config set` takes it.

## Paths

| Setting | Default | Meaning |
|---|---|---|
| `vault_root` | (required) | Absolute path of your Obsidian vault |
| `data_dir` | `"data"` | Where records, stores, caches and logs go; relative to the checkout or absolute |
| `zotero_api` | (required; the template has `http://localhost:23119/api/users/0`) | Zotero's local API; left out, ingest refuses |
| `zotero_data_dir` | (required; the template has `~/Zotero`) | Zotero's data folder; `storage/` is read and hashed, never written; left out, ingest refuses |

## Extraction

| Setting | Default | Meaning |
|---|---|---|
| `model`, `effort` | (required; the template has `claude-opus-5-6`), `high` | The pinned extraction model (a full ID, never an alias) and effort; without `model`, ingest refuses |
| `priority_collections` | `[]` | Collections extracted first, highest priority first |
| `ingest_limit` | 5 | Papers per run without `--limit` |
| `item_types`, `extract_tag` | journal and magazine articles, conference papers, preprints, reports, book sections; `extract` | Which items are eligible |
| `scope_collections` | `[]` (whole library) | Limit new extraction to these collections |

## Model steps

| Setting | Default | Meaning |
|---|---|---|
| `consolidate_model`, `consolidate_effort` | `claude-opus-5-6`, `high` | Concept merges |
| `summary_model`, `summary_effort` | `claude-opus-5-6`, `high` | Concept summaries |
| `summary_min_papers` | 3 | Papers a concept needs for a summary and a short explainer; also the main/sparse hub split and which hubs are nodes of the concept map (no separate map key) |
| `explainer_long_min_papers` | 5 | Papers a concept needs for a long explainer |
| `summary_refresh_min_added` | 2 | New papers that make a summary due again |
| `equations_model`, `equations_effort` | `claude-opus-5-6`, `high` | Equations fill |
| `map_model`, `map_effort` | `claude-opus-5-6`, `high` | Naming the [concept map](how-it-works/concept-map.md)'s groups |
| `map_place_min_share` | 0.4 | How much a new hub must share with a group (shared papers over the smaller hub's papers) to be placed in it at a render; below it the hub goes to the second pass by meaning |
| `map_place_min_similarity` | 0.3 | The cosine similarity (of mean cached Related vectors) a hub needs to its closest group in the second pass, which also needs a 0.02 lead over the next group; below it the hub waits as unplaced. Calibrated on the library: the lowest bar at which 95 percent of placed hubs, each left out once, land back in their own group. Needs `embedding_model` |
| `triage_model`, `triage_effort` | `claude-opus-5`, `medium` | Discovery triage |
| `ask_model`, `ask_effort` | empty: `model` and `effort` | The ask evaluation only |
| `ask_eval_file`, `ask_skill_dir` | `""` | The evaluation's questions file and the skill folder it tests; or `--questions-file`, `--skill-dir` |

## Runs: route, input and parallelism

| Setting | Default | Meaning |
|---|---|---|
| `extract_input` | `"pdf"` | `pdf`, `md` or `mixed`; see [Ingest](how-it-works/ingest.md#inputs-other-than-the-pdf) |
| `extract_md_skill_dir`, `extract_mixed_skill_dir` | `""` | Folders of the experimental Markdown skills |
| `extract_route`, `summary_route`, `equations_route`, `triage_mode` | `"subscription"` | Or `"batch_api"` |
| `extract_fallback`, `summary_fallback`, `equations_fallback` | `"none"` | Where a usage limit's leftovers go: `"none"` or `"batch_api"` |
| `triage_fallback` | `"none"` | The same, for discovery triage, off by default like the others. Turned on (`"batch_api"`) it can spend: `discovery triage`, the discovery run (scheduled or by hand) and explore triage on the subscription route send the rest to the Batch API after a real usage-limit rejection, never at a usage cap (there a hand run stops with exit 3 and spends nothing). Always within `api_usd_cap_per_run`. Backlog and backfill triage take their own `--fallback` |
| `session_workers` | 1 | Sessions at once (1 to 8; a higher value is refused) |
| `session_timeout_minutes` | 45 | A session running longer is stopped and its item fails |
| `api_batch_max_wait_hours` | 6 | How long a Batch API run polls, discovery triage included; one wait shared by all the run's open batches, not per batch |
| `api_batch_poll_minutes` | 5 | How often a Batch API run asks whether its batch has ended (at least 1); `--poll-minutes N` sets it for one run |
| `api_usd_cap_per_run` | 20 | The most one Batch API run may spend, in US dollars: ingest, summaries, equations, triage and the experiments. A `--usd-total` can only lower it; the `--usd-cap` of backlog, backfill and explore triage sets that run's cap in its place |
| `check_workers` | 0 | Processes for the checks; 0 is the core count minus one |
| `extract_refusal_models`, `summary_refusal_models`, `equations_refusal_models`, `consolidate_refusal_models`, `map_refusal_models` | `[]` | Opt-in [refusal fallback](how-it-works/automation.md#refusal-fallback-opt-in), as `"MODEL:EFFORT"`, tried in order; empty is off |
| `triage_refusal_models` | `["claude-sonnet-5-5:medium"]` | The one refusal fallback on by default: triage candidates the main model refuses alone go to these models, on the same route; `[]` turns it off |
| `docling_page_marker` | `""` | The page marker in Markdown attachments, a regex whose one group is the page number |

## Services

| Setting | Meaning |
|---|---|
| `crossref_mailto` | Your email, sent only to Crossref for its faster polite pool |
| `arxiv_mailto` | An email for arXiv's User-Agent, sent only to arXiv; empty sends none, and `zotwise doctor` warns, since arXiv may refuse a client that names no contact |
| `openalex_api_key` | Secret; sent only to OpenAlex, as a header. Without it OpenAlex runs slowly on a small daily budget |
| `s2_api_key` | Secret; sent only to Semantic Scholar. Without it the shared pool can throttle |
| `hf_token` | Secret; used only for the one-time embedding model download |
| `openalex_refetch_days`, `crossref_retry_days` | 180 and 90: when references are looked up again (OpenAlex also when an item's DOI changes; other Zotero edits do not refetch) |
| `unmatched_signal_share`, `unmatched_signal_min` | 0.4 and 5: the misread-bibliography signal |

The Anthropic API key (for the Batch API routes) and any Scholar Alerts app passwords are never in this file: they go
in the macOS Keychain, under the services `zotwise-anthropic-api` and `zotwise-scholar-imap`. So is the Zotero
local API key that adding ticked papers uses: `zotwise zotero authorize` stores it under `zotwise-zotero-local`.

### Crossref limits

With `crossref_mailto` set, zotwise uses Crossref's polite pool. Crossref advertises 3 title searches a second, 3
at once, for that pool, but in practice refuses (HTTP 429) far below it: a probe got 429s at one search a second
sent one at a time, DOI lookups sent alongside made searches fail almost at once, and the 429s carried no
`Retry-After`. About half a search a second holds. So zotwise sends title searches and other lists at 0.5 a
second, DOI lookups at 5 a second, and only one Crossref request at a time, so the two never overlap. After a
429 the retries wait 5, 10, 20 and 40 seconds (a `Retry-After`, when Crossref sends one, wins), that kind's rate
halves (down to a sixteenth of its start at most), and it doubles back only after 5 minutes with no 429. Without
`crossref_mailto` the slower public pool profile is used. These rates live in code, not in this file.

Two things in the run log show how Crossref is treating zotwise. The first answer of each kind (`single`, `list`)
logs one `net-limits` line with the pool and limits Crossref states for it: `x-api-pool` (`polite-array` means the
polite pool), `x-rate-limit-limit` and `x-rate-limit-interval` (requests allowed per interval),
`x-rate-limit-type` and `x-concurrency-limit` (requests allowed at once); `-` is a header Crossref did not send.
The line carries no URL, query or email. The 429 counts, `crossref 429s: list N, single N`, are how many
requests Crossref refused per kind in the run; a few are normal, a steady stream means Crossref is slowing
zotwise further.

## Related papers

| Setting | Default | Meaning |
|---|---|---|
| `embedding_model`, `embedding_revision` | none (the template has SPECTER2 at a pinned commit) | Left out or empty turns related papers off |
| `related_min_similarity` | none (the template has 0.92) | Content signal threshold; left out turns related papers off |
| `related_min_shared_refs`, `related_min_coupling` | none (the template has 5, 0.1) | Shared-reference signal thresholds; left out turns related papers off |
| `related_max`, `related_top_content` | 5, 10 | Papers listed per note; papers the content signal considers |

## Integrity checks

| Setting | Default |
|---|---|
| `check_quote_threshold` | 80 |
| `check_title_threshold` | 85 |
| `check_unreadable_min_chars` | 200 |
| `check_unreadable_max_bad_share` | 0.05 |
| `check_suspect_rows`, `check_suspect_share` | 5, 0.33 |
| `check_known_bad` | `[]`: item keys whose PDF is known to be wrong, for calibration |

See [Integrity checks](how-it-works/checks.md#defaults-and-calibrating-your-own).

## Discovery

| Setting | Default | Meaning |
|---|---|---|
| `discovery_feeds` | every feed | Which feeds a run uses |
| `discovery_overlap_days` | 7 | How far each run reaches back before the last good run |
| `scholar_imap_user` | unset (feed off) | The Gmail account your Scholar Alerts arrive in |
| `scholar_imap_backlog_users` | unset | Further accounts read only by the one-time backlog (still in development) |
| `alert_title_min_ratio`, `alert_title_min_coverage` | 0.92, 0.75 | How closely an alert's title must match a Crossref title |
| `alert_page_hosts` | a short list of publishers | Publisher sites whose article pages may be read, one request a second, to find an alert's DOI |
| `discovery_cuts` | none | Staged cuts turned on, such as `"no_identifier"` (candidates with no DOI, arXiv ID, PubMed or PMC ID or ISBN) |
| `preprint_recheck_days`, `preprint_recheck_per_run`, `preprint_recheck_years` | 30, 500, 3 | How often, how many a run, and for how long preprints are looked up again for a published version |
| `discovery_learned` | `"auto"` | `"off"` keeps the cold score whatever the fits say |
| `discovery_learned_model` | `"logistic"` | Or `"boosted"` |
| `topic_exclude` | two broad topics | OpenAlex topics never followed |
| `discovery_dir` | `Literature/Discovery` | Where the discovery notes go |
| `discovery_reference_collections` | `[]` | Zotero collections for learning only (sub-collections included): still ingested and in the library, but never a seed, a library vector, a triage example or a save label |
| `discovery_bulk_import_warn` | 50 | The weekly note warns about a day with more library items than this added outside the Reference collections; 0 is off |
| `discovery_note_top_not` | 20 | The weekly note's collapsed list of the highest-scored papers triage passed over; 0 hides it |
| `discovery_add_collection` | `"zotwise discovery"` | The Zotero collection papers ticked in a weekly note are added to, created when missing; empty turns adding off. See [Ticked papers](how-it-works/discovery.md#ticking-papers-into-zotero) |
| `discovery_collect_nightly` | `true` | Run a collect-only discovery run every night (installed with `scripts/discovery_run.sh --install-nightly`), so the weekly run mostly triages. See [Automation](how-it-works/automation.md) |
| `discovery_collect_time` | `"02:30"` | When the nightly collect starts, HH:MM |
| `discovery_collect_wait_hours` | 12 | How long the nightly collect waits for a held lock before giving up for the night |
| `explore_years` | 2 | Explore asks for citers and similar papers published in the last this many years (`--years` for one run) |
| `explore_classics_line` | 1000 | A seed with more citing papers than this in the window is a classic: its similar papers are pulled, its citers not (`--all-citers` for one run). See [Explore](how-it-works/explore.md) |
| `explore_max_papers` | 3000 | An explore estimate above this stops before pulling unless `--yes` |
| `discovery_slim_after_days` | 183 | `discovery tidy` shrinks a paper below the bar and never judged to a seen record once it was first seen this many days ago; 0 turns that off. See [Discovery](how-it-works/discovery.md#store-upkeep) |
| `alerts_raw_keep_days` | 30 | `discovery tidy` deletes a parsed Scholar Alert's cached email this many days after it was fetched (`alerts fetch --again` brings it back); 0 keeps every file |
| `anthropic_key_expires` | unset | Warns a week before the API key expires; after it, Batch API runs refuse |

The journal, author and query lists are separate files in `data/discovery/`; see
[Set up with an agent](agents/setup.md#7-discovery-lists).

## Vault folders

All relative to `vault_root`; none may sit inside another.

| Setting | Default |
|---|---|
| `paper_dir` | `Literature/Extractions` |
| `hub_dir` | `Literature/Connections/Concepts` |
| `hub_sparse_dir` | `Literature/Connections/Concepts/Sparse` |
| `answers_dir` | `Literature/Answers` (the only folder `zotwise mcp` writes) |
| `runs_dir` | `Literature/Runs` |
| `map_dir` | `Literature/Connections/Map` (the concept map's index notes) |
| `briefing_concepts_dir` | `Concepts`: another tool's folder, never written; its file names are read for "See also" links |

Changing a folder setting moves nothing: move the folder in Obsidian first, then change the setting.

## Logs, schedules and usage caps

| Setting | Default | Meaning |
|---|---|---|
| `keep_full_transcripts` | false | Keep session transcripts whole instead of slimming them |
| `logs_warn_gb` | 2 | `zotwise doctor` warns above this |
| `[weekly_run] weekday`, `time` | Tuesday, 18:30 | When the weekly run starts; install again after a change |
| `[weekly_run] max_papers` | 40 | Papers the weekly run ingests at most (its `auto_run.sh --total`); hand runs are not counted |
| `[discovery_run] weekday`, `time` | empty: two days before the weekly run, 06:00 | When the discovery run starts; install again after a change |
| `[usage] five_hour_max`, `weekly_max`, `max_wait_hours` | 90, 60, 6 | See [usage caps](how-it-works/automation.md#usage-caps-and-waits) |
| `[usage.<task>]` | inherits `[usage]` | Per-task caps: ingest, summaries, equations, consolidate, triage, ask_eval, experiment, map |

## Control limits

`[control]` sets how much one start from the app, a chat or `zotwise control start` may take. Each start of a model
action names its size and is refused over these.

| Setting | Default | Meaning |
|---|---|---|
| `max_papers` | 40 | Papers per ingest or rerun |
| `max_concepts` | 40 | Concepts per summaries run |
| `max_equations` | 80 | Equations per equations fill |
| `max_candidates` | 200 | Candidates per discovery, backlog or backfill triage |

See [Control from chat and the terminal](control.md).
