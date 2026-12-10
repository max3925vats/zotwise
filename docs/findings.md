# Findings

Measurements from running zotwise on one real research library of a little over a thousand papers. Each table
says what was measured, when, on how many papers or questions, and how. Only aggregates are shown.

## Ask evaluation

**What:** the `ask-library` skill answering 20 questions through the `zotwise mcp` tools, headless, on a Claude
subscription. **When:** 2026-11-30, skill version 0.1.2, Claude Opus 5.5 at high effort, with the opt-in
[refusal fallback](how-it-works/automation.md#refusal-fallback-opt-in) to Claude Opus 5 on. **How:** each question has
an answer key; code checks every link, required citation and trace line, then each answer is graded by reading it
against its key. See [Ask](how-it-works/ask.md#the-evaluation).

| Measure | Result |
|---|---|
| Questions answered and passing | 20 of 20 |
| Hard failures | 0 |
| Links to paper notes | 356 |
| Links invented (not returned by a tool) | 0 |
| Required citations present | 29 of 29 |
| Answers traceable to their tool calls | 20 of 20 |
| Links to papers outside the library | 21, all traced to the library's own reference lists |

## Extraction input test

**What:** the same papers extracted from different inputs, against the PDF sessions zotwise uses in production.
**When:** 2026-11-29. **On:** 14 papers, one run per paper per arm, Claude Opus 5.5 at high effort. **How:** counts of
extracted rows and the [integrity checks](how-it-works/checks.md) on every record. Each comparison is over the papers
where both that arm and production produced a record. Cost is the API-equivalent cost Claude Code reports for a
session, and Batch API prices for a request, relative to production on the same papers. Row counts are a share of
production's on the same papers.

| Input | Route | Papers compared | Relative cost | Parameters | Results | Equations | Key citations | Result quotes found on their page |
|---|---|---|---|---|---|---|---|---|
| PDF (production) | Claude Code session | 14 | 1.00 | 100% | 100% | 100% | 100% | 83% |
| Markdown only | Claude Code session | 13 | 0.89 | 71% | 79% | 87% | 90% | 84% (production 82%) |
| Markdown plus figure and table pages | Claude Code session | 11 | 1.25 | 102% | 97% | 102% | 103% | 81% (production 80%) |
| Markdown only | Batch API | 12 | 0.23 | 65% | 73% | 73% | 85% | 83% (production 81%) |
| Markdown plus figure and table pages | Batch API | 5 | 0.26 | 84% | 78% | 45% | 87% | 92% (production 78%) |
| PDF | Batch API | 3 | 0.28 | 98% | 104% | 69% | 104% | 86% (production 87%) |

What Markdown alone lost: about 29% of the parameters and 21% of the results, fewer equations, and symbol errors
from the PDF-to-Markdown conversion copied into the record (the share of equations with real math notation fell
from 88% to 76%). Adding the figure and table pages recovered the counts but cost more than the PDF. The Batch API
routes cost about a quarter as much but captured less on the papers tested. PDF sessions stay the default.

## Equations fill

**What:** equations the extraction left empty because the PDF text was unreadable, and the later pass that
transcribes them from page images. **When:** 2026-11-30, from `zotwise equations status` and the corpus database.

| Measure | Result |
|---|---|
| Equations extracted across the library | 9,938 |
| Left empty by the extraction | 322 (3.2%), in 174 papers |
| Transcribed from the page image | 317: high confidence 207, medium 107, low 3 |
| Ambiguous on the page | 1 |
| Not on the cited page | 3 |
| No page named | 1 |

## Integrity checks

**What:** every extracted paper checked against its PDF with the default thresholds (quote 80, title 85, unreadable
under 200 characters or over 5% bad characters). **When:** checks run 2026-11-28; calibration 2026-11-30. **On:** 1,045
papers. See [Integrity checks](how-it-works/checks.md).

Right paper attached:

| Outcome | Papers |
|---|---|
| DOI found on pages 1 and 2 | 622 |
| Title found | 357 |
| Title too short to judge | 49 |
| First pages unreadable to code | 7 |
| Title not found (wrong PDF suspected) | 10 |
| Sharing a DOI or PDF with another item | 3 |

Rows checked:

| Rows | Found | Number mismatch | Not found | Not verifiable | No such page |
|---|---|---|---|---|---|
| Results with a quote (16,710) | 14,560 (87.1%) | 675 (4.0%) | 513 (3.1%) | 926 (5.5%) | 36 (0.2%) |
| Parameters (30,901) | 29,968 (97.0%) | | 631 (2.0%) | 302 (1.0%) | |

Calibration (`zotwise check calibrate`, 34,775 cases): at the quote threshold of 80, 0.3% of quotes placed on the
wrong paper's page passed and 8.7% of real quotes were flagged; at the title threshold of 85, 0.7% of wrong
paper and title pairs passed and 1.0% of real ones were flagged.

## Library scale

**When:** 2026-11-30, from `zotwise db status`, `ingest status`, `refs status`, `summaries status` and
`hubs --dry-run`.

| Measure | Count |
|---|---|
| Items in the Zotero library | 1,174 |
| Papers extracted (in the corpus) | 1,045 |
| Concept pages | 8,201 |
| Concepts with a library summary (3 or more papers) | 857 |
| Results extracted | 16,873 |
| Parameters extracted | 30,901 |
| Key citations | 17,732 |
| Key citations resolved to a DOI | 14,509 (82%) |
| Citation links between library papers | 5,398 |
| Library items with an OpenAlex reference list | 1,019 |
| Related-paper pairs | 5,028 |

These numbers are kept on this page only and refreshed by hand when the library is measured again.
