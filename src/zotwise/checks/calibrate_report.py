"""The calibration report: `data/checks/calibration.md` and `calibration.tsv`.

A quote case passes at a threshold when its score reaches it and its numbers are in the aligned span (what
`found` needs); a title case when its score reaches it. The proposed threshold is the lowest value, in steps of
0.5, at which no wrong-pair case passes; None when some pass even at 100. The 40 real quotes and 20 real
titles nearest below it are listed to be labelled by hand from the page images (a real error or a false flag).

Cases on pages unreadable by the `--min-chars` and `--max-bad-share` cut-offs are left out of the rates, the
proposal and the lists below it (the checks call them `not_verifiable` or `unreadable`); the distributions keep them.

The report gives the shares of real quotes that pass only on the column reading or only on the quote's symbol
reading, and every wrong pair that passes only because of one of them, to show whether a new reading lets wrong
pairs through.
"""

import csv
import re
from collections import Counter
from pathlib import Path
from statistics import quantiles
from typing import Dict, List, Optional, Sequence, Tuple

from rapidfuzz import fuzz

from .calibrate import QUOTE_SETS, TITLE_SETS, WRONG_QUOTES, WRONG_TITLES, Calibration, Case, page_cases

GRID = tuple(x / 2 for x in range(0, 201))      # 0, 0.5, ..., 100
REPORT_AT = (70, 75, 80, 85, 90, 95)
NEAREST_QUOTES, NEAREST_TITLES = 40, 20
MIN_CHARS, MAX_BAD_SHARE = 200, 0.05            # the default unreadable cut-offs for the report
MISSING_PATTERNS, PATTERN_EXAMPLES, WRONG_PAIRS_LISTED = 40, 3, 100
SPAN_CHARS = 300
TSV_COLUMNS = ("set", "item_key", "field", "position_or_page", "score", "numbers_ok", "page_length", "page_bad_share",
               "quote_numbers", "missing_numbers", "span", "title_words", "doi_found")
# A number-like token of the span: anything with a digit, its edge punctuation stripped.
_EDGE = "()[]{},;:'\"<>"
_DIGITS = re.compile(r"\d+")


def passes(case: Case, threshold: float) -> bool:
    """As the checks decide: a title passes on its DOI alone (the gate holds only when the DOI is not found
    either); a quote needs its numbers in the span too."""
    if case.field == "title" and case.doi_found:
        return True
    if case.score is None or case.score < threshold:
        return False
    return case.field == "title" or bool(case.numbers_ok)


READINGS = (("columns", "the column reading"), ("symbols", "the symbol reading"))
# The wrong pairs a new reading lets through are listed at 80 (the approved quote threshold): at the proposal
# none pass by construction, and a new reading would show only as a higher proposal.
NEW_READING_AT = 80.0


def passes_without(case: Case, threshold: float, reading: str) -> bool:
    """Whether the case passes with that new reading left out (`columns` or `symbols`)."""
    alt = case.without_columns if reading == "columns" else case.without_symbols
    if alt is None:
        return passes(case, threshold)
    score, ok = alt
    return score is not None and score >= threshold and bool(ok)


def only_on(case: Case, threshold: float) -> List[str]:
    """The new readings this case passes only because of: it passes, and fails with that reading left out."""
    if not passes(case, threshold):
        return []
    return [name for name, _ in READINGS if not passes_without(case, threshold, name)]


def _new_readings(real: List[Case]) -> List[str]:
    lines = ["## New readings", "",
             "Real quotes on readable pages that pass only on a new reading: they fail with it left out.",
             "", "| threshold | only on the column reading | only on the symbol reading |", "|---|---|---|"]
    for t in REPORT_AT:
        cells = []
        for name, _ in READINGS:
            n = sum(1 for c in real if name in only_on(c, t))
            cells.append(f"{100 * n / len(real):.1f}% ({n})" if real else "n/a")
        lines.append(f"| {t} | {cells[0]} | {cells[1]} |")
    return lines + [""]


def propose(wrong: Sequence[Case]) -> Optional[float]:
    """The lowest grid value at which no wrong-pair case passes; None when one passes even at 100."""
    for t in GRID:
        if not any(passes(c, t) for c in wrong):
            return t
    return None


def _by_set(cal: Calibration) -> Dict[str, List[Case]]:
    out: Dict[str, List[Case]] = {}
    for c in cal.cases:
        out.setdefault(c.set, []).append(c)
    return out


def _deciles(values: List[float]) -> str:
    if len(values) < 2:
        return ", ".join(f"{v:g}" for v in values) or "none"
    return ", ".join(f"{v:.1f}" for v in quantiles(values, n=10, method="inclusive"))


def _histogram(values: List[float], width: int = 40) -> List[str]:
    """Ten bins of 10 points, as text bars scaled to the largest bin."""
    bins = [0] * 10
    for v in values:
        bins[min(int(v // 10), 9)] += 1
    top = max(bins) or 1
    return [f"    {i * 10:>3}-{i * 10 + 9 if i < 9 else 100:<3} {'#' * round(n * width / top):<{width}} {n}"
            for i, n in enumerate(bins)]


def _share(cases: List[Case], t: float, flagged: bool) -> str:
    if not cases:
        return "n/a"
    n = sum(1 for c in cases if passes(c, t) != flagged)
    return f"{100 * n / len(cases):.1f}% ({n})"


def _rates(real: List[Case], wrong: List[Case], extra: Tuple[Tuple[str, List[Case]], ...] = ()) -> List[str]:
    head = "| threshold | wrong pairs passing | real cases flagged |" + "".join(f" {n} passing |" for n, _ in extra)
    lines = [head, "|" + "---|" * (3 + len(extra))]
    for t in REPORT_AT:
        lines.append(f"| {t} | {_share(wrong, t, False)} | {_share(real, t, True)} |"
                     + "".join(f" {_share(cs, t, False)} |" for _, cs in extra))
    return lines


def _nearest_below(real: List[Case], t: Optional[float], n: int) -> List[Case]:
    if t is None:
        return []
    below = [c for c in real if not passes(c, t) and c.score is not None]
    return sorted(below, key=lambda c: -(c.score or 0))[:n]


def _case_line(c: Case) -> str:
    text = c.text.replace("|", "/").replace("\n", " ")
    nums = "" if c.numbers_ok is None else f", numbers {'ok' if c.numbers_ok else 'NOT in span'}"
    return f"- [ ] {c.item_key} {c.field} {c.where}: score {c.score}{nums}; {c.location}; \"{text[:300]}\""


def render_report(cal: Calibration, min_chars: int = MIN_CHARS, max_bad_share: float = MAX_BAD_SHARE) -> str:
    sets = _by_set(cal)
    unreadable = {id(c) for c in cal.cases if c.unreadable(min_chars, max_bad_share)}

    def rated(names: Sequence[str]) -> List[Case]:
        # Titles the gate calls `title_too_short` pass unmatched: scored and shown, kept out of the rates.
        return [c for n in names for c in sets.get(n, []) if id(c) not in unreadable and not c.title_too_short]
    short = [c for s in ("title_own",) + WRONG_TITLES for c in sets.get(s, []) if c.title_too_short]
    real_q, real_t = rated(("quote_own",)), rated(("title_own",))
    wrong_q, wrong_t = rated(WRONG_QUOTES), rated(WRONG_TITLES)
    pq, pt = propose(wrong_q), propose(wrong_t)
    left_out = Counter(c.set for c in cal.cases if id(c) in unreadable)
    lines = ["# Check calibration", "",
             f"Papers: {cal.papers}. Seed: {cal.seed}. Cases: {len(cal.cases)}. Read only: no threshold applied.", "",
             f"Unreadable cut-offs: `--min-chars {min_chars}`, `--max-bad-share {max_bad_share}`. Cases on pages "
             "under them are left out of the rates, the proposal and the lists below it: "
             + (", ".join(f"{n} {k}" for k, n in sorted(left_out.items())) or "none") + ".", "",
             "## Score distributions", ""]
    for name in QUOTE_SETS + TITLE_SETS:
        values = [c.score for c in sets.get(name, []) if c.score is not None]
        lines += [f"### {name} ({len(values)})", "", f"Deciles: {_deciles(values)}", "", "```", *_histogram(values),
                  "```", ""]
        if name.startswith("quote"):
            ok = sum(1 for c in sets.get(name, []) if c.numbers_ok)
            lines += [f"Numbers in the aligned span: {ok} of {len(values)}", ""]
    lines += ["## Pass and flag rates", "", "Quotes (pass: score at or above, numbers in span):", "",
              *_rates(real_q, wrong_q, (("altered quotes", sets.get("quote_altered", [])),)), "",
              "Titles (pass: DOI on pages 1 and 2, or score at or above). "
              f"Left out as `title_too_short` (under 4 words, no DOI found): {len(short)} cases, "
              f"{sum(1 for c in short if c.set == 'title_own')} of them on their own PDF.", "",
              *_rates(real_t, wrong_t), "",
              *_new_readings(real_q),
              "## Proposed thresholds", "",
              f"- `check_quote_threshold`: {pq if pq is not None else 'none (a wrong pair passes even at 100)'}",
              f"- `check_title_threshold`: {pt if pt is not None else 'none (a wrong pair passes even at 100)'}",
              "", "The lowest value at which no wrong-pair case (a related or a random paper's page) passes.", "",
              "## Known-bad cases", "",
              "Titles on the file each was extracted from, where storage still has it (not counted as wrong pairs).",
              "", *(f"- {c.item_key} on {c.where}: title score {c.score}"
                    + (f", {'passes' if passes(c, pt) else 'held'} at {pt}" if pt is not None else "")
                    for c in sets.get("title_known_bad", [])), ""]
    lines += [f"## The {NEAREST_QUOTES} real quotes nearest below the proposal", "",
              *map(_case_line, _nearest_below(real_q, pq, NEAREST_QUOTES)), "",
              f"## The {NEAREST_TITLES} real titles nearest below the proposal", "",
              *map(_case_line, _nearest_below(real_t, pt, NEAREST_TITLES)), ""]
    lines += _missing_numbers([c for c in sets.get("quote_own", []) if id(c) not in unreadable])
    lines += _wrong_pairs(cal, wrong_q + wrong_t, pq, pt)
    lines += _page_stats(cal, pq)
    if cal.skipped:
        lines += ["## Skipped", "", *(f"- {s}" for s in cal.skipped), ""]
    return "\n".join(lines)


def _shape(token: str) -> str:
    """Digit runs as N: 41.5 and 7.25 are one shape, .5 and 0.5 two."""
    return _DIGITS.sub("N", token)


def _nearest(number: str, span: str) -> str:
    """The span's number-like token most like the quote's number, or `(none)` when the span has no digit."""
    tokens = [t.strip(_EDGE) for t in span.split() if any(ch.isdigit() for ch in t)]
    return max(tokens, key=lambda t: fuzz.ratio(number, t), default="(none)")


def _missing_numbers(real: List[Case]) -> List[str]:
    """Each number of a real quote that is not in its aligned span, beside the nearest number-like token there,
    grouped by the shapes of the two."""
    missed = [c for c in real if c.missing_numbers]
    groups: Dict[Tuple[str, str], List[str]] = {}
    for c in missed:
        for n in c.missing_numbers:
            near = _nearest(n, c.span)
            groups.setdefault((_shape(n), _shape(near)), []).append(f"`{n}` / `{near}` ({c.item_key} {c.where})")
    high = sum(1 for c in missed if (c.score or 0) >= 95)
    lines = [f"## Missing numbers ({len(missed)} of {len(real)} real quotes on readable pages, {high} of them at "
             "score 95 or more)", "",
             f"The {MISSING_PATTERNS} most common patterns: the quote's number beside the nearest number-like token "
             "in the aligned span, as shapes (digit runs as N), with examples.", "",
             "| quote number | nearest in span | count | examples |", "|---|---|---|---|"]
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:MISSING_PATTERNS]
    lines += [f"| `{q}` | `{s}` | {len(ex)} | {'; '.join(ex[:PATTERN_EXAMPLES])} |".replace("\n", " ")
              for (q, s), ex in ranked]
    return lines + [""]


def _wrong_pairs(cal: Calibration, wrong: List[Case], pq: Optional[float], pt: Optional[float]) -> List[str]:
    """Wrong-pair cases that pass at the proposal (95 without one), by pair: one PDF holding another item's
    article shows as one pair with many passing quotes."""
    tq = pq if pq is not None else REPORT_AT[-1]
    tt = pt if pt is not None else REPORT_AT[-1]
    pairs: Dict[Tuple[str, str], List[Case]] = {}
    for c in wrong:
        if passes(c, tt if c.field == "title" else tq):
            pairs.setdefault((c.item_key, c.owner), []).append(c)
    ranked = sorted(pairs.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    lines = [f"## Wrong pairs that pass ({len(ranked)} pairs)", "",
             f"Quotes at {tq}, titles at {tt}, on readable pages. Mark a pair that shares the same text.", ""]
    for (key, owner), cs in ranked[:WRONG_PAIRS_LISTED]:
        quotes = sum(1 for c in cs if c.field == "results")
        title = "title passes" + (" (DOI found)" if any(c.doi_found for c in cs) else "") \
            if any(c.field == "title" for c in cs) else "title not passing"
        best = max(c.score or 0 for c in cs)
        lines.append(f"- [ ] {key} \"{cal.titles.get(key, '')[:120]}\" on {owner} \"{cal.titles.get(owner, '')[:120]}\": "
                     f"{quotes} quotes, {title}, top score {best}")
    if len(ranked) > WRONG_PAIRS_LISTED:
        lines.append(f"- and {len(ranked) - WRONG_PAIRS_LISTED} more pairs (calibration.tsv has every case)")
    new = [(c, only_on(c, NEW_READING_AT)) for c in wrong if c.field == "results"]
    new = [(c, names) for c, names in new if names]
    lines += ["", f"Wrong-pair quotes that pass at {NEW_READING_AT:g} only because of a new reading: {len(new)}.", ""]
    lines += [f"- [ ] {c.item_key} row {c.where} on {c.owner}: score {c.score}, only on "
              + " and ".join(label for name, label in READINGS if name in names)
              + f"; \"{c.text.replace(chr(10), ' ')[:200]}\"" for c, names in new]
    return lines + [""]


def _page_stats(cal: Calibration, t: Optional[float]) -> List[str]:
    """Length and glyph-share deciles of the cited pages, split by whether the quote passed there."""
    cases = [c for c in page_cases(cal) if c.page_length is not None]
    cut = t if t is not None else 90.0
    lines = ["## Page stats for the unreadable rule", "",
             f"Cited pages of real quotes, split at quote score {cut} with numbers in span.", ""]
    for label, group in (("passing", [c for c in cases if passes(c, cut)]),
                         ("not passing", [c for c in cases if not passes(c, cut)])):
        lengths = [float(c.page_length or 0) for c in group]
        shares = [float(c.page_bad_share or 0) for c in group]
        lines += [f"- {label} ({len(group)}): length deciles {_deciles(lengths)}; "
                  f"U+FFFD and private-use share deciles {_deciles(shares)}"]
    short = sorted(cases, key=lambda c: c.page_length or 0)[:20]
    lines += ["", "Shortest cited pages:", "",
              *(f"- {c.item_key} {c.location}: length {c.page_length}, bad share {c.page_bad_share}, "
                f"score {c.score}" for c in short), ""]
    return lines


def _flat(text: str) -> str:
    return re.sub(r"[\t\r\n]", " ", text)[:SPAN_CHARS]


def _opt(value: Optional[object]) -> object:
    if value is None:
        return ""
    return int(value) if isinstance(value, bool) else value


def write_outputs(cal: Calibration, folder: Path, min_chars: int = MIN_CHARS,
                  max_bad_share: float = MAX_BAD_SHARE) -> Tuple[Path, Path]:
    """The report and the TSV, the only two files calibration writes."""
    folder.mkdir(parents=True, exist_ok=True)
    md, tsv = folder / "calibration.md", folder / "calibration.tsv"
    md.write_text(render_report(cal, min_chars, max_bad_share), encoding="utf-8")
    with tsv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(TSV_COLUMNS)
        for c in cal.cases:
            quote = c.field == "results"
            w.writerow((c.set, c.item_key, c.field, c.where, _opt(c.score), _opt(c.numbers_ok), _opt(c.page_length),
                        _opt(c.page_bad_share), " ".join(c.quote_numbers) if quote else "",
                        " ".join(c.missing_numbers) if quote else "", _flat(c.span), _opt(c.title_words),
                        _opt(c.doi_found)))
    return md, tsv
