# Using it with Zotero and Obsidian

## Zotero stays yours

zotwise reads items, collections and attachments through Zotero's local API, and reads PDFs from copies. The one
thing it writes is new items for the papers you tick in a weekly Discovery note, into one collection of their own;
it never changes or deletes anything in Zotero
([Ticking papers into Zotero](how-it-works/discovery.md#ticking-papers-into-zotero)). Keep organizing your library as you always have: add papers, sort them into collections, tag an
item `extract` to make an otherwise ineligible type eligible. The next ingest picks up what changed.

A few things help:

- One PDF per item. An item with two PDF attachments is skipped until one is removed.
- Fix a wrong attachment in Zotero. If zotwise holds a paper as the wrong PDF and it is in fact right, run
  `zotwise ingest release KEY`.
- Zotero must be running for commands that read the library. The scheduled runs open it when it is closed.

## Reading the notes

Paper notes are in `Literature/Extractions/`, concept pages in `Literature/Connections/Concepts/`, saved answers in
`Literature/Answers/`, the weekly notes in `Literature/Runs/` and the discovery notes in `Literature/Discovery/` (all
settings). Read them as they render: each note links to its concept pages and to the library papers it cites and
is cited by, and each concept page lists its papers.

The optional CSS snippet `obsidian/extraction-notes.css` styles the notes; copy it to your vault's
`.obsidian/snippets/` folder and turn it on in Obsidian's Appearance settings.

## Where you can write

Each note is mostly machine blocks, marked with `<!-- MACHINE:BEGIN id=... -->` and `<!-- MACHINE:END id=... -->`
lines, which every render replaces. Everything outside them is yours and is carried through every render untouched.
A new paper note gets this zone at the end:

```markdown
<!-- PERSIST:BEGIN -->
## Notes

## Verification

<!-- PERSIST:END -->
```

and a concept page gets one with just `## Notes`. Write there. Do not edit inside the machine blocks or change the
marker lines: a note whose markers are broken, duplicated or out of order is not written at all, and the run reports
it, so nothing of yours is lost.

## Frontmatter and other plugins

On each render the renderer reads the note's existing YAML frontmatter and updates it in place, keeping its
comments and quoting:

- **Its own keys always win.** On paper notes these are `type`, `zotero_key`, `attachment_key`, `title`, `authors`,
  `year`, `venue`, `doi`, `pages`, `study_type`, `skill_version`, `model`, `extracted_at`, `tags` and the other
  counts and flags it writes; on concept pages `type`, `canonical`, `concept_key`, `slug`, `aliases`, `kinds`,
  `papers`, `year_first`, `year_last` and `tags`. A value you change in one of these is put back. A value that has
  not changed is left exactly as written.
- **Tags are merged.** The renderer's own tags come first (`paper/<study type>` on notes, `paper-concept/<kind>` on
  concept pages); every other tag you or a plugin added follows, in its existing order. A comma-separated tag string
  is split into separate tags.
- **Every other key is kept**, with its value, comments and quoting: fields written by Dataview, Templater, a
  reading-status plugin or by hand survive every render. They follow the renderer's keys, in their existing order.
- **A short list of retired keys** from earlier versions of the note format is removed from paper notes.
- **Aliases on concept pages belong to the renderer**: they are the names merged into the concept. Add an alias by
  merging names, not by editing the page.

If the frontmatter does not parse as YAML, the note is not written and the run says so.

## Asking questions in a Claude chat

With `zotwise mcp` added to the Claude desktop app and the `ask-library` skill installed, ask in an ordinary chat:
"What do my papers say about...", "Which of my papers measured...", "What does the library cite that I do not
have?". Every claim in the answer links to its paper note; click through to check. Ask Claude to save an answer and
it becomes a new note in `Literature/Answers/`. See [Ask](how-it-works/ask.md).
