# Equations

PDF text layers often turn equations into broken symbols. When the extraction cannot read an equation it leaves its
expression empty and records where it is. `zotwise equations fill` comes back for those, reading the page as an
image.

```mermaid
flowchart LR
    R[(Records)] --> D{Expression empty,<br/>page named,<br/>one PDF?}
    D -->|due| I[Render the page<br/>at 150 DPI]
    I --> S[Session: transcribe-equations<br/>page image to LaTeX]
    S --> C{LaTeX checks}
    C -->|pass| F[(equation_fills.sqlite)]
    C -->|fail| D
    F --> N[Note: the equation,<br/>with where it came from]
```

## What is due

An equation is due when its expression is empty, its location names a "PDF p. N", the item has exactly one PDF, and
there is no stored answer for the current record. Pages are rendered with `pdftoppm` (from poppler) from a temporary
copy of the PDF.

## What is stored

The pinned `transcribe-equations` skill answers each equation with a status (`transcribed`, `ambiguous`,
`not_on_page` or `unreadable`) and a confidence (high, medium, low). Code checks each LaTeX answer: balanced
braces, `\left` with `\right`, `\begin` with a matching `\end`, no `$` signs. An answer that fails stays due.

Answers are tied to the record they fill: extracting a paper again makes them stale. Only `transcribed` answers
are rendered, and only where the record's own expression is empty. The note says so:

```text
Transcribed from the page image (PDF p. 6) by a later pass, 2026-11-21.
```

with "Uncertain:" added for medium confidence and "Low confidence, check against the PDF:" for low.

```bash
zotwise equations fill -n         # what is due, and whether pdftoppm is there; writes nothing but its run log
zotwise equations status          # empty equations, stored answers by status and confidence
```

See [Findings](../findings.md#equations-fill) for how many equations a real library left empty and how many were
filled.
