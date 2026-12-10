# zotwise

Your Zotero library, read paper by paper by Claude Code, checked against the PDFs and written into Obsidian as notes
and concept pages you can ask questions of. Each week it extracts what you added, finds new papers worth your time,
and leaves a note in your vault saying what it did.

[![Tests](https://img.shields.io/github/actions/workflow/status/max3925vats/zotwise/tests.yml?style=flat-square&label=tests)](https://github.com/max3925vats/zotwise/actions/workflows/tests.yml)
[![Docs](https://img.shields.io/github/actions/workflow/status/max3925vats/zotwise/docs.yml?style=flat-square&label=docs)](https://max3925vats.github.io/zotwise/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

**Documentation: <https://max3925vats.github.io/zotwise/>**

## What's different

- **[One Claude Code session per paper](https://max3925vats.github.io/zotwise/how-it-works/ingest/)**, run by
  pinned, hash-checked skills, so each record names the skill and model that wrote it.
- **[Every claim carries a quote and a page](https://max3925vats.github.io/zotwise/how-it-works/checks/)**, and code
  checks it against the PDF: wrong paper, quote not found, numbers that do not match.
- **[Concept pages across the library](https://max3925vats.github.io/zotwise/how-it-works/notes-and-concepts/)**:
  names merged as same, broader or related; summaries that cite their papers.
- **[Ask from the Claude app](https://max3925vats.github.io/zotwise/how-it-works/ask/)**, answered from the library
  only with a link on every claim, tested by a 20-question evaluation.
- **[Equations re-read from page images](https://max3925vats.github.io/zotwise/how-it-works/equations/)** where the
  PDF text garbled them.
- **[Weekly discovery](https://max3925vats.github.io/zotwise/how-it-works/discovery/)**: journal and topic feeds,
  Scholar Alerts, a score learned from your saves and model triage, delivered as a weekly note in the vault.
- **[Runs on a Claude subscription](https://max3925vats.github.io/zotwise/how-it-works/automation/)** with usage
  caps and waits built in; the Batch API is optional.
- **[A citation graph and related papers](https://max3925vats.github.io/zotwise/how-it-works/references/)** from
  OpenAlex, Crossref and SPECTER2 embeddings.

## Quick start

Requires macOS, Zotero 7 with its local API on, an Obsidian vault, Claude Code logged in to a Claude subscription,
and [uv](https://docs.astral.sh/uv/). Install from GitHub as below: the PyPI package holds the name only and does not
run outside a clone.

```bash
git clone https://github.com/max3925vats/zotwise.git
cd zotwise
uv sync
cp config.example.toml config.toml   # set vault_root, then:
uv run zotwise doctor
uv run zotwise ingest -n            # the queue; writes nothing
uv run zotwise ingest -l 3          # extract three papers into notes
```

Read [Getting started](https://max3925vats.github.io/zotwise/getting-started/) for the full walk-through, or point a
coding agent at [Set up with an agent](https://max3925vats.github.io/zotwise/agents/setup/). Agents working in this
repository read [AGENTS.md](AGENTS.md).

## Controlling zotwise from chat

A second tool server lets a chat in the Claude app see zotwise's state and dry-run its actions: what is running,
what is waiting or held and why, usage against the caps, the latest weekly and discovery notes. A chat never starts or
stops a run; those start from the terminal (`uv run zotwise control start ACTION --yes`) or the app. Print its
block and add it to the Claude desktop app's MCP configuration beside the ask server's:

```bash
uv run zotwise mcp --print-config --control
```

In a terminal, `uv run zotwise control status` shows the same snapshot and `uv run zotwise control actions`
lists every action; `--json` gives either as one object. `uv run zotwise config set KEY VALUE` changes one setting
(`--apply` writes it). See
[Control from chat and the terminal](https://max3925vats.github.io/zotwise/control/).

The zotwise app (`app/zotwise.html`, installed from the Claude desktop app) is the control panel for all of it:
setup, checks, a dashboard and every action with a confirm step. See
[The zotwise app](https://max3925vats.github.io/zotwise/app/).

## Development

```bash
uv sync --extra dev
uv run pytest -q
uv run ruff check
uv run mypy src
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Acknowledgements

zotwise was built with [Claude Code](https://claude.com/claude-code) and runs on it. It stands on
[Zotero](https://www.zotero.org), [Obsidian](https://obsidian.md), Anthropic's Claude models,
[SPECTER2](https://huggingface.co/allenai/specter2_base) by AllenAI, [OpenAlex](https://openalex.org),
[Crossref](https://www.crossref.org), [Semantic Scholar](https://www.semanticscholar.org),
[Europe PMC](https://europepmc.org), [findpapers](https://github.com/jonatasgrosman/findpapers) and many open-source
libraries. The full list, with what each is used for:
[Acknowledgements](https://max3925vats.github.io/zotwise/acknowledgements/).

## Licence

zotwise is licensed under MIT. See [LICENSE](LICENSE) and, for the libraries it depends on,
[THIRD_PARTY.md](THIRD_PARTY.md).
