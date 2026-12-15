# Integrity checks

A model can write a fluent, well-structured record about the wrong PDF, or misquote a number. zotwise does not
ask the model whether it got things right; it checks the record against the PDF with code.

```mermaid
flowchart LR
    R[(Record)] --> A{Right paper?<br/>DOI or title<br/>on pages 1-2}
    P[(PDF)] --> A
    A --> Q[Each result quote:<br/>on its cited page?]
    Q --> N[Its numbers in<br/>the matched span?]
    A --> K[Each parameter value:<br/>numbers in the PDF?]
    Q & N & K --> S[(checks.sqlite)]
    S --> DB[(corpus.sqlite:<br/>a check column<br/>per row)]
    S --> NL[Note: one Checks line]
```

## The checks

**Right paper.** The item's DOI is looked for on PDF pages 1 and 2 (spaces removed). If it is not there, the title
is matched with a fuzzy score. Below the title threshold the paper is `wrong_pdf`. Titles under four words, missing
titles and unreadable first pages pass without a verdict. The same check runs as a gate before extraction, so no
session is spent on a mismatched attachment; `zotwise ingest release KEY` accepts the current file when the gate
is wrong, and the paper is checked again only if the file changes.

**Quote on its page.** Each result row's quote is searched on the pages its location names, one page either side,
and across page breaks. Two-column pages and old symbol fonts get an alternative reading, and the best score
counts.

| Outcome | Meaning |
|---|---|
| `found` | Score at or above the quote threshold, and the quote's numbers are in the matched span |
| `number_mismatch` | The quote matches but one of its numbers is not there |
| `not_found` | Below the threshold on a readable page |
| `not_verifiable` | The cited pages are unreadable to code |
| `no_page` | The location cites no PDF page |
| `page_out_of_range` | Pages are cited but none of them is in the PDF. Rows checked before this outcome existed say `no_page` until their paper is checked again |

**Numbers.** A result with no quote that cites a table must have its value's numbers on that page. Each
parameter's numbers must appear somewhere in the PDF. Rows citing a figure, and values without digits, are
`not_verifiable`: read off a plot, they cannot be checked against text.

**Unreadable pages.** A page with less than 200 characters of text, or more than 5% bad characters (replacement
characters, private-use glyphs, undecoded glyph names), is unreadable to code. Rows on it are not verifiable rather
than failed.

**Duplicates.** Two items whose records share a DOI or the same PDF file are both flagged.

## Defaults, and calibrating your own

| Setting | Default | What it is |
|---|---|---|
| `check_quote_threshold` | 80 | Quote score (0 to 100) at which a quote counts as found |
| `check_title_threshold` | 85 | Title score at which the PDF counts as the right paper |
| `check_unreadable_min_chars` | 200 | Fewer characters than this: unreadable page |
| `check_unreadable_max_bad_share` | 0.05 | More bad characters than this share: unreadable page |
| `check_suspect_rows`, `check_suspect_share` | 5, 0.33 | A paper with at least 5 quotes not found, making up a third of its quotes, is a suspect |

These were calibrated on one library. `zotwise check calibrate` measures them on yours, applying no threshold:
it scores real quotes on their own pages against the same quotes on a related and a random paper's pages, quotes
with one digit changed, and titles on their own and on other papers' PDFs, and writes the distributions and pass
rates to `data/checks/calibration.md`. Changing a threshold makes every paper due for checking again.

## Where results go

Outcomes are stored in `data/checks.sqlite` and copied into a `check` column on the corpus database's results and
parameters rows, where the ask tools can filter on them. A note shows only one line under its head:

```text
Checks: 42 rows checked, 2 flagged, 3 not verifiable by code.
```

`zotwise check --suspects` runs the checks, then prints the papers worth a look (`-n --suspects` prints the stored ones without checking, with a line on stderr when they were stored under other thresholds or match rules): wrong PDF, duplicate content, or many quotes not found. Papers that have left the library drop out of the suspects and the counts, but their stored rows are kept, so a paper that returns is up to date. A plain `zotwise check -n` works before calibration and adds a line saying a real check would refuse until thresholds are set; `-n --suspects` still needs them.

```bash
zotwise check -n                  # what would be checked; writes nothing
zotwise check                     # check every paper whose record or PDF changed
zotwise check --suspects          # run the checks, then the suspect keys, one per line
zotwise check calibrate           # measure the thresholds on your library
```

See [Findings](../findings.md#integrity-checks) for the outcome counts on a real library.
