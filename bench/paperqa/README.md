# PaperQA2 benchmark environment

PaperQA2 (paper-qa 2026.8.12) answering the ask evaluation questions over the same extracted papers that
ask-library reads, so the two tools can be compared side by side.

**Parked (2026-12-01).** Opus 5.5 rejects forced tool choice (`tool_choice` `any` or `tool`) with a 400, and
PaperQA2's default agent forces a tool on every step, so each question would stop at its first agent call. The
pilot was not run and the index was not built. The code and environment stay as they are; the benchmark needs an
agent that works without forced tool choice before it can run on Opus 5.5.

This folder is its own uv project with its own `uv.lock`. PaperQA2 brings LiteLLM and its own pydantic pins, so it
never shares an environment with zotwise. zotwise starts it as a subprocess, one job at a time:

```bash
uv run --project bench/paperqa python -m pqa_bench <job.json>
```

You never run that by hand. Use the zotwise commands:

```bash
uv run zotwise ask bench paperqa index
uv run zotwise ask bench paperqa run --name pqa-1 --only 2,8,13
uv run zotwise ask bench paperqa report --name pqa-1
uv run zotwise ask bench paperqa blind --name pqa-1 --pick 2,6,9,12,14
```

Each takes `--dry-run` where it would start something. Set up the environment once with
`uv sync --project bench/paperqa`.

## What the runner does

- `index`: builds PaperQA2's index over `data/ask_eval/paperqa/papers/` from the manifest zotwise writes. Text
  only, no metadata lookups, embeddings from the local bge-base model. It makes no model call and reaches no host.
- `ask`: answers one question with PaperQA2's default agent. Every model call goes through a meter that refuses
  a request that could pass the attempt's dollar limit and prices each reply at zotwise's list prices. Only
  `api.anthropic.com` can be reached.
- `probe`: shows the request body LiteLLM would send for each role, built offline. Nothing is sent.

## Settings that are not PaperQA2's defaults

- No `temperature` is sent. Opus 5.5 rejects it, and LiteLLM's `drop_params` does not remove it.
- Opus 5.5 and Opus 5 are registered with LiteLLM as adaptive-thinking models, so effort goes out as
  `thinking: adaptive` plus `output_config.effort`. The agent's calls force a tool, which the API does not allow
  together with thinking, so they carry `output_config.effort` alone.
- `fhlmi` is pinned to 0.46.2. Later releases dropped `LiteLLMModel.get_router`, which PaperQA2's default agent
  calls.
- `pypdf` 6.21.4 with fontTools, as zotwise reads PDFs, so both tools see the same page text.

## The API key

The run needs the Anthropic API key from the macOS Keychain (service `zotwise-anthropic-api`). zotwise reads it
and passes it to the runner in its environment only. It never goes into a job file, a log or an output. PaperQA2
cannot use the Claude subscription, so every question costs money. Each run keeps within the per-run cap, and a
ledger tracks the total against the benchmark's target.

## Outputs are private

Everything the runner writes stays under `data/` (untracked): the index and the PDF links in
`data/ask_eval/paperqa/`, and each run's answers, sessions and report in `data/ask_eval/<name>/`. Sessions hold
passages of paper text, so they never leave `data/`.
