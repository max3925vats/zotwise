"""Quote checks for `quantitative_results` rows.

The pages searched are every `PDF p. N` and `PDF pp. N-M` the row's `evidence_location` names, then one page
either side, with two neighbouring pages joined for a quote over a page break. Scoring and the outcome are
kept apart: calibration wants the score and the numbers result with no threshold applied.

A two-column page has a second reading, in column order (`pages.Page.columns`). The quote is scored
on both readings of each window and the better counts; the score, the span and the number check all come from
the one reading, and `QuoteScore.reading` names it for the calibration report. The quote has a second reading
too, as old symbol fonts set it (`match.old_symbol_reading`): up to four scores, the best counting, its numbers
those of the same quote reading in the same span (`QuoteScore.symbols`). Nothing new is stored, and the stored
quote and the note are unchanged.
"""

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .match import numbers_in, old_symbol_reading, quote_score
from .pages import PdfText

FOUND, NUMBER_MISMATCH, NOT_FOUND, NOT_VERIFIABLE, NO_PAGE = (
    "found", "number_mismatch", "not_found", "not_verifiable", "no_page")
# Pages were cited but none of them is in the PDF: apart from `no_page`, which says the location cites none.
PAGE_OUT_OF_RANGE = "page_out_of_range"
OUTCOMES = (FOUND, NUMBER_MISMATCH, NOT_FOUND, NOT_VERIFIABLE, NO_PAGE, PAGE_OUT_OF_RANGE)
AS_WRITTEN, COLUMNS = "as_written", "columns"

# The outcomes that mark a row for review.
FLAGGED = (NOT_FOUND, NUMBER_MISMATCH)

# "PDF p. 6", "PDF pp. 6-7" (a hyphen or an en dash), as the skill writes them next to the printed page.
_PDF_PAGES = re.compile(r"\bPDF\s+pp?\.\s*(\d+)(?:\s*[-–]\s*(\d+))?", re.IGNORECASE)
MAX_RANGE = 20       # a longer range is a typo, not a citation; its first page is kept


def cited_pages(location: Optional[str]) -> List[int]:
    """The PDF page numbers a location cites, in order, each once."""
    pages: List[int] = []
    for m in _PDF_PAGES.finditer(location or ""):
        first = int(m.group(1))
        last = int(m.group(2)) if m.group(2) else first
        if last < first or last - first > MAX_RANGE:
            last = first
        pages += [p for p in range(first, last + 1) if p not in pages]
    return pages


def _page_runs(pages: Sequence[int]) -> str:
    """Paper pages as citations, consecutive pages joined: `PDF p. 5`, `PDF pp. 6-8, PDF p. 12`."""
    runs: List[List[int]] = []
    for n in pages:
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return ", ".join(f"PDF p. {r[0]}" if len(r) == 1 else f"PDF pp. {r[0]}-{r[-1]}" for r in runs)


def map_excerpt_pages(location: str, attached: Sequence[int]) -> Tuple[str, List[int]]:
    """A location written against an excerpt PDF: its `PDF p. N` is the N-th page of the excerpt,
    and `attached` lists the paper pages the excerpt holds, in order. Each citation is rewritten as paper pages.
    A position outside the list cannot be mapped: it becomes `excerpt p. N`, which cites no PDF page, so a check
    searches the whole PDF for that row. Returns (location, the positions outside the list)."""
    outside: List[int] = []

    def one(m: "re.Match[str]") -> str:
        first = int(m.group(1))
        last = int(m.group(2)) if m.group(2) else first
        if last < first or last - first > MAX_RANGE:
            last = first
        positions = range(first, last + 1)
        mapped = [attached[n - 1] for n in positions if 1 <= n <= len(attached)]
        missed = [n for n in positions if not 1 <= n <= len(attached)]
        outside.extend(n for n in missed if n not in outside)
        if mapped:
            return _page_runs(sorted(set(mapped)))
        return f"excerpt p. {first}" if first == last else f"excerpt pp. {first}-{last}"

    return _PDF_PAGES.sub(one, location), outside


def _record_strings(value: Any, top: bool = True) -> Iterable[str]:
    """Every string of the record outside `source`."""
    if isinstance(value, dict):
        for k, v in value.items():
            if not (top and k == "source"):
                yield from _record_strings(v, False)
    elif isinstance(value, list):
        for v in value:
            yield from _record_strings(v, False)
    elif isinstance(value, str):
        yield value


def cites_excerpt_positions(record: Dict[str, Any], attached: Sequence[int]) -> bool:
    """Whether the record's `PDF p.` citations read as excerpt positions. In one trial the model did so
    for one paper of five and cited paper pages for the rest, so it is decided per record: positions when every
    cited page is within 1..len(attached) and at least one is not an attached paper page (no paper-page reading
    explains that one). A record that cites nothing, cites past the excerpt, or cites only attached pages is
    left as written."""
    cited = {n for s in _record_strings(record) for n in cited_pages(s)}
    return bool(cited) and max(cited) <= len(attached) and not cited <= set(attached)


def map_record_pages(record: Dict[str, Any], attached: Sequence[int]) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    """Every string of the record outside `source` with `map_excerpt_pages` applied (the skill cites pages in
    evidence locations, exhibits and the parameters' evidence alike). Returns a new record and the changes, each
    {field, from, to}, for the transcript; the input is not changed."""
    changes: List[Dict[str, str]] = []

    def walk(value: Any, path: str) -> Any:
        if isinstance(value, dict):
            return {k: (v if path == "" and k == "source" else walk(v, f"{path}.{k}" if path else k))
                    for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, f"{path}[{i}]") for i, v in enumerate(value)]
        if isinstance(value, str) and _PDF_PAGES.search(value):
            new, _ = map_excerpt_pages(value, attached)
            if new != value:
                changes.append({"field": path, "from": value, "to": new})
            return new
        return value

    return walk(record, ""), changes


def windows(cited: Sequence[int], count: int) -> List[Tuple[int, ...]]:
    """The page windows searched: each cited page, its neighbours, and each pair across a page break."""
    out: List[Tuple[int, ...]] = []
    for n in cited:
        for w in ((n,), (n - 1,), (n + 1,), (n - 1, n), (n, n + 1)):
            if all(1 <= p <= count for p in w) and w not in out:
                out.append(w)
    return out


@dataclass(frozen=True)
class QuoteScore:
    """A quote scored on its pages: the best score, whether its numbers are in the aligned span there, and the
    pages searched. `status` is `scored`, `no_page` (no page cited), `page_out_of_range` (pages cited, none in
    the PDF) or `unreadable` (every cited page unreadable to code)."""

    status: str
    score: Optional[float]
    numbers_ok: Optional[bool]
    pages: Tuple[int, ...]
    span: str = ""        # the aligned span of the best window, for calibration's missing-number report
    reading: str = AS_WRITTEN     # the page reading the best score came from: as_written or columns
    symbols: bool = False         # the best score came from the quote's old symbol-font reading


def _page_readings(pdf: PdfText, window: Tuple[int, ...], columns: bool) -> List[Tuple[str, str]]:
    out = [(AS_WRITTEN, pdf.joined(window))]
    if columns and pdf.has_columns(window):
        out.append((COLUMNS, pdf.joined(window, columns=True)))
    return out


def score_quote(quote: str, location: Optional[str], pdf: PdfText, min_chars: Optional[int] = None,
                max_bad_share: Optional[float] = None, threshold: Optional[float] = None,
                columns: bool = True, symbols: bool = True) -> QuoteScore:
    """Best window and reading by score. With a threshold, a candidate at or above it whose span holds the
    quote's numbers is preferred over a higher-scoring one whose span does not (the quote found where its numbers
    are). `columns=False` leaves out the column reading and `symbols=False` the quote's symbol reading
(calibration's comparison)."""
    named = cited_pages(location)
    cited = [p for p in named if 1 <= p <= len(pdf.pages)]
    if not cited:
        return QuoteScore(PAGE_OUT_OF_RANGE if named else NO_PAGE, None, None, ())
    searched = tuple(sorted({p for w in windows(cited, len(pdf.pages)) for p in w}))
    if all(pdf.pages[p - 1].unreadable(min_chars, max_bad_share) for p in cited):
        return QuoteScore("unreadable", None, None, searched)
    mapped = old_symbol_reading(quote) if symbols else None
    quotes = [(False, quote)] + ([(True, mapped)] if mapped is not None else [])
    best: Optional[Tuple[float, bool]] = None
    span, reading, mapped_won = "", AS_WRITTEN, False
    for w in windows(cited, len(pdf.pages)):
        # As written first: a tie keeps it, so a new reading is named only when it scores better.
        for name, text in _page_readings(pdf, w, columns):
            for is_mapped, q in quotes:
                m = quote_score(q, text)
                candidate = (m.score, numbers_in(q, m.span))
                if best is None or _better(candidate, best, threshold):
                    best, span, reading, mapped_won = candidate, m.span, name, is_mapped
    assert best is not None
    return QuoteScore("scored", best[0], best[1], searched, span, reading, mapped_won)


def _better(new: Tuple[float, bool], old: Tuple[float, bool], threshold: Optional[float]) -> bool:
    if threshold is not None:
        new_pass, old_pass = new[0] >= threshold and new[1], old[0] >= threshold and old[1]
        if new_pass != old_pass:
            return new_pass
    return new[0] > old[0]


def quote_outcome(qs: QuoteScore, threshold: float) -> str:
    """`found` at or above the threshold with the numbers present; `number_mismatch` at or above it
    with a number absent, however high the word score; `not_found` below it on readable pages."""
    if qs.status in (NO_PAGE, PAGE_OUT_OF_RANGE):
        return qs.status
    if qs.status == "unreadable" or qs.score is None:
        return NOT_VERIFIABLE
    if qs.score < threshold:
        return NOT_FOUND
    return FOUND if qs.numbers_ok else NUMBER_MISMATCH


def pages_text(pages: Iterable[int]) -> str:
    """`6,7` for the pages_searched column."""
    return ",".join(str(p) for p in pages)
