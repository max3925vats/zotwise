"""`extraction_alternatives.md`: every arm of an experiment with more
than one input mode, or an API arm, beside the production record of the same papers. No judgement.

Production is an arm here though it was never run under the experiment: its record is the paper's JSON in
`out/<pinned version>/`, its tokens and cost the result event of `logs/<pinned version>/<key>.log`, the session
that wrote that record (a rerun keeps the earlier transcript under another name).

The checks against the PDF are `zotwise check`'s own row checks (`checks.rows`), read-only, nothing written to
`checks.sqlite`. Its quote and table checks search the pages a row's `evidence_location` cites and return
`no_page` for a row that cites none; the Markdown arms cite by section, so such a row is given every page of the
PDF as its location here and is searched over the whole PDF (`checks.rows.whole_pdf`, which `checks/` applies
itself to records whose `source.input` is `md` or `mixed`).
"""

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..checks.pages import PdfText, PdfUnavailable, item_text
from ..checks.quotes import (FOUND, NO_PAGE, NOT_FOUND, NOT_VERIFIABLE, NUMBER_MISMATCH, PAGE_OUT_OF_RANGE,
                             cites_excerpt_positions, map_record_pages)
from ..checks.rows import FIELDS, PARAMETERS, RESULTS, Thresholds, check_result_row, dict_items, whole_pdf
from ..checks.numbers import check_parameter_value
from ..config import Config
from ..ingest.input_modes import MIXED, PDF
from ..ingest.queue import read_record
from ..ingest.skill import skill_version
from ..ingest.transcript import read_transcript
from .api_request import PREFIX
from .metrics import ARRAYS, Runs, count, jaccard, value_set
from .plan import Arm

PRODUCTION = "production"
API_MIXED = PREFIX[MIXED]
CHECK_OUTCOMES = (FOUND, NUMBER_MISMATCH, NOT_FOUND, NOT_VERIFIABLE)
USAGE = (("input", "input_tokens"), ("cache creation", "cache_creation_input_tokens"),
         ("cache read", "cache_read_input_tokens"), ("output", "output_tokens"), ("thinking", "thinking_tokens"),
         ("turns", "turns"), ("cost USD", "cost_usd"))
_LATEX = re.compile(r"\\[A-Za-z]+")
_PDF_PAGE = re.compile(r"\bPDF\s+pp?\.\s*\d", re.IGNORECASE)

# arm -> key -> record; the first ok repeat of each paper
Records = Dict[str, Dict[str, Dict[str, Any]]]


def wanted(arms: Dict[str, Arm]) -> bool:
    """The report is written when the manifest has more than one input mode or an API arm."""
    modes = {a.input for a in arms.values()}
    return len(modes) > 1 or any(m.startswith("api") for m in modes)


def first_repeats(runs: Runs) -> Dict[Tuple[str, str], int]:
    """(arm, key) -> the first repeat with an ok record: the run every table of the report describes."""
    return {(a, k): min(reps) for a, papers in runs.items() for k, reps in papers.items()}


def first_runs(runs: Runs) -> Records:
    return {a: {k: reps[min(reps)] for k, reps in papers.items()} for a, papers in runs.items()}


def production(cfg: Config, keys: Sequence[str]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """(records, usage rows) of production for these keys, from out/ and logs/ of the pinned version."""
    version = skill_version()
    records, usage = {}, {}
    for k in keys:
        rec = read_record(cfg.out_dir / version / f"{k}.json")
        if rec is not None:
            records[k] = rec
        log = cfg.data_dir / "logs" / version / f"{k}.log"
        if log.exists():
            u = read_transcript(log.read_text(encoding="utf-8", errors="replace")).usage
            usage[k] = {"outcome": "ok" if rec is not None else "no record", "input": PDF,
                        "turns": u.get("num_turns"), "cost_usd": u.get("total_cost_usd"),
                        **{f: u.get(f) for _, f in USAGE[:5]}}
    return records, usage


def map_excerpt_records(records: Records, rows: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
    """Map, in place, each `api-mixed` record stored with excerpt positions (see the module text)."""
    for (arm, key), row in rows.items():
        attached = row.get("pages_attached")
        rec = records.get(arm, {}).get(key)
        if row.get("input") != API_MIXED or not attached or row.get("pages_mapped") or rec is None:
            continue
        pages = [int(n) for n in attached]
        if cites_excerpt_positions(rec, pages):
            records[arm][key] = map_record_pages(rec, pages)[0]


def latest_lines(manifest: List[Dict[str, Any]],
                 picked: Dict[Tuple[str, str], int]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """(arm, key) -> the latest manifest line of the repeat `picked` names (the one whose record the tables use),
    or of repeat 1 for a paper with no ok run, so a failed repeat 1 never stands beside repeat 2's counts."""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in manifest:
        at = (row["arm"], row["item_key"])
        if int(row.get("repeat") or 1) == picked.get(at, 1):
            out[at] = row
    return out


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _cell(v: Optional[float], digits: int = 0) -> str:
    return "" if v is None else f"{v:,.{digits}f}"


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head), *("| " + " | ".join(r) + " |" for r in rows), ""]


def _total_input(row: Dict[str, Any]) -> Optional[float]:
    parts = [_num(row.get(f)) for f in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    return sum(p for p in parts if p is not None) if any(p is not None for p in parts) else None


def usage_section(arms: List[str], keys: List[str], rows: Dict[Tuple[str, str], Dict[str, Any]]) -> List[str]:
    lines = ["## 1. Outcome, time, tokens and cost", "",
             "Sessions: the result event's figures (cost is the API-equivalent Claude Code reports). API arms: the "
             "reply's usage, cost at Batch prices (list prices for `--direct`); seconds are not measured per Batch "
             "request. Input below is input plus cache creation plus cache read.", ""]
    head = ["paper", "arm", "outcome", "seconds", *(label for label, _ in USAGE)]
    body = []
    for k in keys:
        for a in arms:
            r = rows.get((a, k))
            if r is None:
                continue
            body.append([k, a, str(r.get("outcome")), _cell(_num(r.get("seconds"))),
                         *(_cell(_num(r.get(f)), 2 if f == "cost_usd" else 0) for _, f in USAGE)])
    lines += _table(head, body)
    lines += ["Summed over the papers each arm ran:", ""]
    totals = []
    base_in = base_cost = None
    base_n = 0
    for a in arms:
        got = [rows[(a, k)] for k in keys if (a, k) in rows]
        tin = sum(_total_input(r) or 0 for r in got)
        cost = sum(_num(r.get("cost_usd")) or 0 for r in got)
        out = sum(_num(r.get("output_tokens")) or 0 for r in got)
        if a == PRODUCTION:
            base_in, base_cost, base_n = tin, cost, len(got)
        totals.append((a, len(got), tin, out, cost))
    body = [[a, str(n), _cell(tin), _cell(out), _cell(cost, 2)] for a, n, tin, out, cost in totals]
    lines += _table(["arm", "papers", "input tokens", "output tokens", "cost USD"], body)
    if not (base_in and base_cost):
        lines.append("- production's transcripts report no input tokens or cost for these papers: no ratio")
    for a, n, tin, _, cost in totals:
        if a != PRODUCTION and base_in and base_cost:
            lines.append(f"- `{a}`: input {tin / base_in:.2f} x production's, cost {cost / base_cost:.2f} x "
                         f"production's (over all papers each ran; production over {base_n})")
    return lines + [""]


def counts_section(arms: List[str], keys: List[str], records: Records) -> List[str]:
    lines = ["## 2. Array counts", "", "Per paper, the count in each arm's run; the last row sums "
             "over papers.", ""]
    for label, field in ARRAYS:
        body = [[k, *(str(count(records[a][k], field)) if k in records.get(a, {}) else "" for a in arms)]
                for k in keys]
        body.append(["sum", *(str(sum(count(r, field) for r in records.get(a, {}).values())) for a in arms)])
        lines += [f"### {label}", "", *_table(["paper", *arms], body)]
    return lines


def check_record(record: Dict[str, Any], pdf: PdfText, t: Thresholds) -> Dict[str, Dict[str, int]]:
    """Outcome counts for results and parameters, plus `whole PDF` for result rows searched over every page."""
    out: Dict[str, Dict[str, int]] = {RESULTS: {}, PARAMETERS: {}}
    for row in dict_items(record, FIELDS[RESULTS]):
        location, whole = whole_pdf(row.get("evidence_location") if isinstance(row.get("evidence_location"), str)
                                     else None, len(pdf.pages))
        checked = check_result_row({**row, "evidence_location": location}, pdf, t)
        name = checked[0] if checked is not None else "no check applies"
        # Every row citing no page is given the whole PDF, so `no_page` comes only from a PDF with no pages to
        # give: nothing can be searched, which is not verifiable.
        if name == NO_PAGE:
            name = NOT_VERIFIABLE
        out[RESULTS][name] = out[RESULTS].get(name, 0) + 1
        if whole:
            out[RESULTS]["whole PDF"] = out[RESULTS].get("whole PDF", 0) + 1
    for row in dict_items(record, FIELDS[PARAMETERS]):
        value = row.get("value")
        nc = check_parameter_value(value if isinstance(value, str) else str(value) if value is not None else None,
                                   pdf, t.min_chars, t.max_bad_share)
        out[PARAMETERS][nc.outcome] = out[PARAMETERS].get(nc.outcome, 0) + 1
    return out


def checks_section(cfg: Config, snapshot_items: Dict[str, Dict[str, Any]], arms: List[str], keys: List[str],
                   records: Records, t: Optional[Thresholds]) -> List[str]:
    lines = ["## 3. Checks against the PDF", "", "The row checks of `zotwise check`, read-only, on each run's JSON. A "
             "result row whose location cites no PDF page is searched over the whole PDF (counted as `whole PDF`). "
             "A result row citing only pages the PDF lacks is counted as page_out_of_range, not searched. "
             "Share found is found over found, number_mismatch and not_found.", ""]
    if t is None:
        return lines + ["Not run: the check thresholds are not set in config.toml.", ""]
    totals: Dict[Tuple[str, str], Dict[str, int]] = {}
    body = []
    for k in keys:
        try:
            pdf = item_text(snapshot_items[k])
        except (KeyError, PdfUnavailable) as exc:
            lines.append(f"- {k}: not checked ({exc})")
            continue
        for a in arms:
            rec = records.get(a, {}).get(k)
            if rec is None:
                continue
            got = check_record(rec, pdf, t)
            for f in (RESULTS, PARAMETERS):
                agg = totals.setdefault((a, f), {})
                for name, n in got[f].items():
                    agg[name] = agg.get(name, 0) + n
            body.append([k, a, *_check_cells(got[RESULTS], True), *_check_cells(got[PARAMETERS], False)])
    head = ["paper", "arm", *(f"results {o}" for o in (*CHECK_OUTCOMES, PAGE_OUT_OF_RANGE, "share found",
                                                     "whole PDF")),
            *(f"parameters {o}" for o in (*CHECK_OUTCOMES, "share found"))]
    lines += ["", *_table(head, body), "Summed over papers:", ""]
    lines += _table(head[1:], [[a, *_check_cells(totals.get((a, RESULTS), {}), True),
                                *_check_cells(totals.get((a, PARAMETERS), {}), False)] for a in arms])
    return lines


def _check_cells(c: Dict[str, int], whole: bool) -> List[str]:
    """`whole` marks the results cells. A result row whose cited pages are all past the PDF's end (a page
    the row names that the PDF lacks; a row naming none is searched over the whole PDF instead, so `no_page`
    never arises here, and a PDF with no pages makes it not_verifiable) gets its own column and stays out of the share found; parameters are searched over the
    whole PDF, so neither applies to them."""
    judged = c.get(FOUND, 0) + c.get(NUMBER_MISMATCH, 0) + c.get(NOT_FOUND, 0)
    cells = [str(c.get(o, 0)) for o in CHECK_OUTCOMES]
    if whole:
        cells.append(str(c.get(PAGE_OUT_OF_RANGE, 0)))
    cells.append(f"{c.get(FOUND, 0) / judged:.2f}" if judged else "")
    if whole:
        cells.append(str(c.get("whole PDF", 0)))
    return cells


def agreement_section(arms: List[str], keys: List[str], records: Records) -> List[str]:
    lines = ["## 4. Agreement with production", "", "Overlap (shared over union, the value sets of report.md) of each "
             "arm's run with the paper's production JSON. Empty where both sides have no values.", ""]
    body = []
    for k in keys:
        base = records.get(PRODUCTION, {}).get(k)
        for a in arms:
            rec = records.get(a, {}).get(k)
            if a == PRODUCTION or base is None or rec is None:
                continue
            cells = [jaccard(value_set(rec, w), value_set(base, w)) for w in ("result values", "parameter values")]
            body.append([k, a, *(_cell(c, 2) for c in cells)])
    return lines + _table(["paper", "arm", "result values", "parameter values"], body)


def _mathy(expr: Any) -> bool:
    if not isinstance(expr, str):
        return False
    return bool(_LATEX.search(expr)) or any(unicodedata.category(ch) == "Sm" or "Ͱ" <= ch <= "Ͽ"
                                            for ch in expr)


def shape_section(arms: List[str], keys: List[str], records: Records, rows: Dict[Tuple[str, str], Dict[str, Any]],
                  pages: Dict[str, Optional[int]]) -> List[str]:
    lines = ["## 5 and 6. Equations, exhibits, flags", "", "Equations: count, and the share whose `expression` holds "
             "a LaTeX command or Unicode math. Exhibits: count, and the share with a `finding`. Rows citing `PDF p.`: "
             "result rows whose location carries a PDF page (the docling page-marker hook). Mixed: PDF pages read "
             "over the paper's pages.", ""]
    body = []
    for k in keys:
        for a in arms:
            rec = records.get(a, {}).get(k)
            if rec is None:
                continue
            eqs = dict_items(rec, "key_equations")
            exh = dict_items(rec, "exhibits")
            raw = rec.get("quality")
            quality: Dict[str, Any] = raw if isinstance(raw, dict) else {}
            cited = sum(1 for r in dict_items(rec, "quantitative_results")
                        if _PDF_PAGE.search(str(r.get("evidence_location") or "")))
            row = rows.get((a, k), {})
            read = row.get("pdf_pages_read") if row.get("input") == MIXED else None
            total = pages.get(k)
            share = f"{len(read) / total:.2f}" if read is not None and total else ""
            body.append([k, a, str(len(eqs)), _share(sum(_mathy(e.get("expression")) for e in eqs), len(eqs)),
                         str(len(exh)), _share(sum(e.get("finding") is not None for e in exh), len(exh)),
                         str(quality.get("flag_for_review")), str(quality.get("pages_unverified")), str(cited), share])
    return lines + _table(["paper", "arm", "equations", "with math", "exhibits", "with finding", "flag_for_review",
                           "pages_unverified", "rows citing PDF p.", "mixed pages read"], body)


def _share(n: int, d: int) -> str:
    return f"{n / d:.2f}" if d else ""


def refusals_section(arms: List[str], rows: Dict[Tuple[str, str], Dict[str, Any]]) -> List[str]:
    lines = ["## 7. Refusals", ""]
    for a in arms:
        got = [f"{k} ({r.get('reason')})" for (arm, k), r in sorted(rows.items())
               if arm == a and r.get("outcome") == "refused"]
        lines.append(f"- `{a}`: {len(got)}" + (": " + ", ".join(got) if got else ""))
    return lines + [""]


def _flat(v: Any) -> str:
    """One table cell: no line breaks, no bare pipes."""
    return " ".join(str(v).split()).replace("|", "\\|") if v is not None else "null"


def spot_check(name: str, arms: List[str], keys: List[str], records: Records) -> str:
    """Per paper, side by side per arm, every equation, result and exhibit, for the reviewer to grade against
    the PDF."""
    lines = [f"# Spot check, experiment {name}", "", "Per paper and arm: every `key_equations` expression, every "
             "`quantitative_results` value with units and evidence_location, every exhibit label with its `finding`. "
             "Grade against the PDF.", ""]
    for k in keys:
        lines += [f"## {k}", ""]
        for a in arms:
            rec = records.get(a, {}).get(k)
            if rec is None:
                continue
            lines += [f"### {a}", "", "Equations:", ""]
            lines += [f"- {_flat(e.get('label'))}: `{_flat(e.get('expression'))}`"
                      for e in dict_items(rec, "key_equations")] or ["- none"]
            lines += ["", "Results:", ""]
            lines += _table(["value", "units", "evidence_location"],
                            [[_flat(r.get("value")), _flat(r.get("units")), _flat(r.get("evidence_location"))]
                             for r in dict_items(rec, "quantitative_results")])
            lines += ["Exhibits:", ""]
            lines += [f"- {_flat(e.get('label'))}: {_flat(e.get('finding'))}"
                      for e in dict_items(rec, "exhibits")] or ["- none"]
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render(cfg: Config, name: str, runs: Runs, arm_names: Sequence[str], manifest: List[Dict[str, Any]],
           items: Dict[str, Dict[str, Any]], t: Optional[Thresholds]) -> Tuple[str, str]:
    """(extraction_alternatives.md, spot_check.md)."""
    records = first_runs(runs)
    keys = sorted({k for a in records.values() for k in a} | {r["item_key"] for r in manifest})
    prod_records, prod_usage = production(cfg, keys)
    records[PRODUCTION] = prod_records
    arms = [PRODUCTION, *sorted(arm_names)]
    rows = latest_lines(manifest, first_repeats(runs))
    rows.update({(PRODUCTION, k): u for k, u in prod_usage.items()})
    map_excerpt_records(records, rows)
    pages: Dict[str, Optional[int]] = {}
    for r in manifest:
        n = _num(r.get("pages"))
        if n:
            pages.setdefault(r["item_key"], int(n))
    lines = [f"# Extraction alternatives, experiment {name}", "",
             f"{len(keys)} papers, {len(arms)} arms. `{PRODUCTION}` is the existing record of each paper "
             f"(out/{skill_version()}/) and its session's transcript; it was not re-run. One run per arm per paper "
             "(the first repeat that ran ok, else repeat 1). No judgement here; spot_check.md is the side-by-side "
             "for grading.", "",
             "Arms: " + ", ".join(f"`{a}`" for a in arms), ""]
    lines += usage_section(arms, keys, rows) + counts_section(arms, keys, records)
    lines += checks_section(cfg, items, arms, keys, records, t) + agreement_section(arms, keys, records)
    lines += shape_section(arms, keys, records, rows, pages) + refusals_section(arms, rows)
    return "\n".join(lines).rstrip() + "\n", spot_check(name, arms, keys, records)
