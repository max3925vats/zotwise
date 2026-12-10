# Contributing to zotwise

Thanks for your interest. zotwise is maintained by one person, and contributions of any size are welcome, from a
typo fix to a new discovery feed.

## How pull requests land

This repository is a one-way export of a private development repository. Pull requests are welcome and reviewed
here as usual, but they are not merged on GitHub: an accepted change is ported by hand into the private repository,
tested there, and arrives here in a later export commit. Your pull request is then closed with a link to that commit,
and the commit credits you.

## Reporting bugs

Open an issue with the **Bug report** template. It asks for the zotwise version, macOS and Zotero versions, Claude
Code's version, the command you ran, and the relevant lines of its run log. Every run writes its full log to
`data/logs/runs/<run id>.log`, and the command's output ends with that path.

Please check the log for anything private before pasting: paper titles, item keys, vault paths. Paste the twenty or
so lines around the failure, not the whole file.

## Suggesting features

Open a **Feature request** issue. Describe the need rather than a specific implementation if you can. For questions
about Zotero itself, the [Zotero Forums](https://forums.zotero.org/) are the better place.

## Security issues

Do not report security issues in public issues. Use
[GitHub's private vulnerability reporting](https://github.com/max3925vats/zotwise/security/advisories/new); see
[SECURITY.md](SECURITY.md).

## Development setup

```bash
git clone https://github.com/max3925vats/zotwise.git
cd zotwise
uv sync --extra dev
```

The test suite needs no Zotero, vault or Claude subscription: it runs on fakes.

## Checks

Before opening a pull request:

```bash
uv run pytest -q
uv run ruff check
uv run mypy src
```

## Conventions

- **Code explains itself.** Comments, docstrings, tests and config comments say why in place; they never point to
  an outside document or ticket. `tests/test_no_doc_references.py` enforces it.
- **No model calls in rendering.** A change to what notes or concept pages contain raises `RENDER_FORMAT_VERSION`
  in `src/zotwise/render/format_version.py` by one, in the same commit.
- **Never edit `skill/`.** The skills there are pinned releases checked by hash. A skill change is a separate
  discussion; open an issue.
- **Zotero is never written**, and no new network service is added without an issue first.
- **No em dashes** in generated text, labels, log lines or commit messages.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org) (`fix: ...`, `feat: ...`,
  `docs: ...`).
- One logical change per pull request. Smaller diffs are reviewed faster.

Agents working in the repository follow [AGENTS.md](AGENTS.md).

## Licence

By contributing, you agree your contributions are licensed under the [MIT licence](LICENSE), the same as the rest
of the project.

## Code of Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md).
