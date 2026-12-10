# Security Policy

## Supported versions

Only the latest release is supported. Please update before reporting.

## Reporting a vulnerability

**Please do not open a public issue for a security report.** Use
[GitHub's private vulnerability reporting](https://github.com/max3925vats/zotwise/security/advisories/new) to send
it privately; the details stay off the public timeline until a fix is available.

Include a description of the issue, steps to reproduce (zotwise, macOS, Zotero and Claude Code versions), the
impact you observed, and any mitigation you found.

zotwise is maintained by one person on a best-effort basis: expect an acknowledgement within about a week and an
assessment within about two. Reporters are credited in the release notes unless they prefer otherwise.

## What zotwise holds

- **Secrets.** Optional API keys for OpenAlex, Semantic Scholar and Hugging Face live in `config.toml`, which git
  ignores. The Anthropic API key and any mail app passwords live in the macOS Keychain. Each is sent only to its own
  service and never printed or logged.
- **Your library.** Records, caches and logs in `data/` contain what your papers say and your Zotero metadata. They
  stay on your machine; nothing is uploaded except the requests listed below.
- **Outgoing requests.** Crossref, OpenAlex, Semantic Scholar, Europe PMC, arXiv and PubMed (for references and
  discovery), DataCite, bioRxiv and a short list of publisher article pages (to find the DOI of a Scholar Alert
  item, one request a second per site), Hugging Face (the one-time model download), the Anthropic API (only on the optional Batch API routes)
  and your own mail server over read-only IMAP (only if you set up Scholar Alerts). Model sessions go through Claude
  Code.

## In scope

- Writing outside the configured vault folders or `data/`, or writing to Zotero.
- A secret reaching a log, an output line, a file other than its own, or a service other than its own.
- The MCP tool server running anything but read-only SQL, reading outside the vault, or writing anything but a new
  saved-answer note.
- IMAP access doing anything but read-only commands.
- The control tool server starting anything but read-only actions and dry runs, or any caller of `zotwise control`
  reaching the Batch API without being allowed to.
- The zotwise app writing anything other than through `zotwise config set --apply`, or starting an action without
  its confirm step.
- Content from a PDF, a feed or an alert email that makes a model session act outside its task.

## Out of scope

- Bugs in Zotero, Obsidian, Claude Code or the services above: report them to their maintainers.
- Attacks that need access to your user account or your `data/` folder already.
