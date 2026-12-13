# Skills

Every model step in zotwise is a Claude Code skill: a folder with a `SKILL.md` and its reference files, telling the
session exactly what to read, what to write and in what format. Nine ship with zotwise.

| Skill | Version | What it does | Run by |
|---|---|---|---|
| `paper-extract` | 0.6.1 | Reads one paper's PDF and writes its structured JSON record, every result with a quote and a page | `zotwise ingest` |
| `consolidate` | 0.2.1 | Decides which concept names are the same concept, which is a kind of which, and which only look alike | `zotwise consolidate` |
| `summarize-concepts` | 0.1.1 | Writes a cited library summary and a labelled background explainer for each of a batch of concepts | `zotwise summaries` |
| `transcribe-equations` | 0.1.0 | Transcribes equations an extraction left empty from images of their PDF pages into LaTeX | `zotwise equations fill` |
| `map-concepts` | 0.1.0 | Names the groups of the concept map, describes each in a sentence and puts it in an area | `zotwise map build`, `zotwise map name` |
| `paper-triage` | 0.3.0 | Judges a batch of new papers against your library: read or not, with a reason and the concept pages it bears on | `zotwise discovery run` |
| `ask-library` | 0.1.3 | Answers questions about your library through the `zotwise mcp` tools, citing every claim | You, in the Claude app |
| `md-paper-extract` | 0.1.0, **experimental** | Extracts a paper from its Docling Markdown instead of the PDF | `zotwise ingest` with `extract_input = "md"` |
| `paper-extract-mixed` | 0.1.0, **experimental** | Extracts from the Markdown plus a PDF of only the figure and table pages | `zotwise ingest` with `extract_input = "mixed"` |

The two experimental skills work, but the [extraction input test](findings.md#extraction-input-test) found that
Markdown alone captured fewer parameters, results and equations than the PDF, so PDF input stays the default.

## Pinning

Skills are developed and tested apart from this repository and arrive here as release copies. Each lives in
`skill/<name>/` with a `PINNED` file naming the release tag and the commit it came from; `.claude/skills/<name>` is a
link to it. Nothing in `skill/` is edited in place: a change is a new release, tested first and then copied in.

```mermaid
flowchart LR
    DEV[Skill developed<br/>and tested elsewhere] -->|tag a release| T[Release tag + commit]
    T -->|copy| P[skill/name/<br/>+ PINNED file]
    P --> D{zotwise doctor:<br/>content hash matches<br/>the tag's?}
    D -->|yes| OK[ok]
    D -->|no| F[fail: folder edited<br/>after pinning]
    P -->|copied into each<br/>session's folder| S[Session]
```

## The hash check

`zotwise doctor` hashes every file in each pinned folder (path and bytes, in path order, leaving out `PINNED`
itself) and compares the result with the known hash for the tag the `PINNED` file names. A folder that differs
fails the check, so an edit made after pinning cannot slip into production unnoticed. For Markdown input it also
checks that the configured experimental skill folders are released versions.

Before every extraction run, ingest also checks that the skill link points at `skill/paper-extract` and that the
skill declares exactly one version, which is the version every record it writes carries. The skill folder is copied
into each session's own working folder, so a session never reads the repository's copy directly.

## What a record says about who wrote it

Each extraction record's `source` block carries `skill_version` and `model`, plus the PDF's SHA-256 and when it was
written. The run's own database adds the effort, the models the service actually served, and whether they matched
the one requested. So for any note you can tell which skill release and which model produced it, and
`zotwise ingest status` lists any paper written by an unexpected model.
