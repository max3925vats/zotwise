---
name: transcribe-equations
description: Transcribe equations that a paper extraction left empty, each from an image of its PDF page, into LaTeX, as one YAML file. Use when the runner invokes /transcribe-equations with a folder of inputs.
---

# transcribe-equations

Read one batch of equations and their page images and write one file of transcriptions. Do not edit any input. Do not transcribe in chat. The output file is the entire deliverable.

## Procedure

1. The invocation gives the folder holding the inputs, and `out=<path>`, the file to write. Read `equations.tsv` in full.
2. For each line, open the page image it names in `pages/` with Read, find the equation, and transcribe it under the rules below. Open each page image once even when several equations share it, and look at every equation it carries for this batch.
3. Write the output file once, with the Write tool, to the `out` path. Do not run any command to check it; the runner validates it.
4. Reply with one line: the output path and nothing else. If an input file is missing or unreadable, write nothing and reply `FAILED: <short reason>`. A single page image that will not open is not a failure of the batch: give its equations `status: unreadable`.

Use only the Read and Write tools, only on the input folder and the `out` path. Never start a subagent.

## The inputs

- **`equations.tsv`**: one line per equation, tab separated: `id` (`ITEMKEY#position`), the label as the record gives it, such as `Eq. 7` (empty when the paper prints the equation unnumbered), the page image file name, `defines` (one clause on what the equation gives), and the record's symbols as `symbol: meaning` pairs joined by ` | `.
- **`pages/<ITEMKEY>_p<N>.png`**: the PDF page the record says the equation is on, rendered at 150 dpi.

You see the page image and what the paper's record already says about the equation. That is everything; there is no text layer and no other page.

## Finding the equation

- A numbered equation: find its number at the margin, `(7)`, `(3a)`, `(V.1)`, `(IV.13)`. The label column writes them as `Eq. 7`, `Eq. 3a`, `Eq. V.1`.
- An unnumbered equation (empty label): identify it by `defines` and the symbols. If two displays on the page fit equally, it is `ambiguous`.
- Equations also sit inside figures, figure panels and captions. Look there before you decide an equation is not on the page.
- If it is not on the page, `status: not_on_page`. Do not go looking for it on another page; you have only this one.

## Transcribing

**Transcribe what is printed, exactly.** Every token comes from the page. Never correct, complete or normalize an equation toward a form you know, even when the print looks wrong: a missing radical, a sign you would not expect, a missing factor, an index that does not match the text. Keep the printed form and say what looks wrong in `note`. A transcription that silently fixes the paper is a wrong transcription, however right the physics. Never reconstruct any part of an equation from what you know of the physics.

A `+` is a `+`. Write `\pm` only where the page prints ±.

- **All of it.** An equation printed over several lines is transcribed whole. A display that runs over lines, and a numbered pair or system under one label, is written as `\begin{aligned} ... \end{aligned}` with `\\` between the printed lines. Transcribe only the equation the line asks for, not its neighbours.
- **Grouping.** Where a fraction bar, bracket, root or integral ends decides the equation. When the image does not settle it, you may use the text printed on the same page (the sentence that introduces it, a symbol defined right after it). When doubt remains, the answer is `status: ambiguous`, with a `note` saying what is unclear. An ambiguous equation left empty is a correct answer; a guessed one is not.
- **Notation:**
  - `\mathcal{}` only for letters clearly printed calligraphic or script; `\mathbf{}` only for letters clearly printed bold; `\mathrm{}` for upright multi-letter names and operators the paper prints upright (`\mathrm{MSE}`, `\mathrm{d}` only when the d is upright).
  - Accents as printed: `\bar`, `\overline`, `\hat`, `\tilde`, `\dot`, `\ddot`.
  - Sub- and superscripts as printed, including commas inside them (`c_{p,i}`).
  - No `$` delimiters, no equation number, no `\label`, no `\tag`, no trailing punctuation from the sentence around it.
  - Plain LaTeX math that KaTeX renders: no `\newcommand`, no packages.

## Symbols

`unlisted_symbols`: every symbol in your expression that the record's symbols do not cover, as LaTeX, for example `["\\beta^\\ddagger", "K_w"]`. Empty list when the record covers them all. This is information for the reader. Never change the expression to fit the record's symbols.

## Confidence

- `high`: every token is clearly legible and the grouping is clear.
- `medium`: one or two small marks are uncertain, such as a sub- or superscript, a prime, or script versus italic. Name them in `note`.
- `low`: the structure itself is partly guessed, such as where a bracket closes on a poor scan. Name what in `note`. If the guess decides what the equation means, use `ambiguous` instead.

## Output

`equations.yaml`, a YAML list with one entry per line of `equations.tsv`, in the same order:

```yaml
- id: ABCD1234#4
  status: transcribed
  expression: |-
    \frac{\partial c}{\partial t} = D\frac{\partial^2 c}{\partial x^2} - k\,c^{n}
  confidence: high
  unlisted_symbols: []
  note: null
- id: ABCD1234#9
  status: transcribed
  expression: |-
    \sigma_{\bar{x}} = \frac{s}{n}
  confidence: high
  unlisted_symbols: []
  note: The standard error of a mean usually divides by the square root of n; the page prints n without a root.
- id: WXYZ5678#2
  status: ambiguous
  note: The fraction bar spans two printed lines and the page does not show whether the second term is inside the numerator.
```

- `status`: `transcribed`, `ambiguous`, `not_on_page` or `unreadable`.
- For `transcribed`: `expression` as a YAML block scalar (`|-`), so backslashes stay as written; `confidence`; `unlisted_symbols`; `note`, required for `medium` and `low`, otherwise null unless something on the page deserves a remark.
- For the other statuses: `note` saying why, and no `expression`.
- No em dashes anywhere, in expressions or notes.

## Before you write

- Every id in `equations.tsv` has exactly one entry.
- No expression contains a token you did not read on the page.
- No expression was adjusted toward a textbook form; every suspicion is in a `note` instead.
- Every `{` is closed, every `\left` has its `\right`, every `\begin` its `\end`.
