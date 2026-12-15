"""`zotwise experiment report`: <experiment>/report.md, every arm side by side.

No judgement: numbers only, each with the count it rests on. A partial experiment (missing repeats, an arm
with fewer papers) is reported as it stands.
"""

import itertools
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO

from ..checks.rows import thresholds
from ..console import alert, say
from ..config import Config
from ..related.profile import corpus_profiles
from ..render.corpus import newest_per_key
from ..render.errors import RenderError
from ..render.zotero_meta import Snapshot, load_snapshot
from . import alternatives
from .embed import Loader, ModelResult, cached_candidate, embedding_results
from .metrics import AGREEMENT, ARRAYS, SETS, Runs, Stat, agreement_value, count, coverage, load_runs, \
    mean_pairwise, stat, value_set
from .plan import REPORT, Arm, PlanError, check_name

ALTERNATIVES = "extraction_alternatives.md"
SPOT_CHECK = "spot_check.md"


def fmt(s: Stat, digits: int = 2, unit: str = "") -> str:
    """mean (low to high) [n], or n/a."""
    if s.mean is None:
        return "n/a [0]"
    rng = "" if s.low == s.high else f" ({s.low:.{digits}f} to {s.high:.{digits}f})"
    return f"{s.mean:.{digits}f}{unit}{rng} [{s.n}]"


def _of(stats: Sequence[Stat]) -> Stat:
    """Mean over papers of the per-paper means; n is the number of papers."""
    return stat(s.mean for s in stats)


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head), *("| " + " | ".join(r) + " |" for r in rows), ""]


def _keys(runs: Runs) -> List[str]:
    return sorted({k for papers in runs.values() for k in papers})


def _arm_lines(arms: Dict[str, Arm], outcomes: Dict[str, Dict[str, int]], runs: Runs) -> List[str]:
    lines = ["## Arms", ""]
    for name in sorted(arms):
        a = arms[name]
        kept = sum(len(r) for r in runs.get(name, {}).values())
        counted = ", ".join(f"{k} {v}" for k, v in sorted(outcomes.get(name, {}).items()))
        lines.append(f"- `{name}`: model {a.model}, effort {a.effort}, skill {a.skill_version} "
                     f"({a.skill_hash[:8]}{', pinned copy' if a.pinned else ''}); latest outcome per run: {counted}. "
                     f"{kept} ok runs over {len(runs.get(name, {}))} papers are reported; any other outcome is left out.")
    return lines + [""]


def _counts(runs: Runs, arms: List[str], keys: List[str]) -> List[str]:
    """Per array field: per paper mean and range over repeats, then the mean over papers."""
    lines = ["## Array counts", "", "Summed over papers: the mean of each paper's mean count over its repeats, the "
             "range of those per-paper means, and [papers]. Each run's own count is in the per-paper tables.", ""]
    rows = []
    for label, field in ARRAYS:
        cells = [_of([stat(count(r, field) for r in runs[a][k].values()) for k in keys if k in runs.get(a, {})])
                 for a in arms]
        rows.append([label, *(fmt(c, 1) for c in cells)])
    return lines + _table(["field", *arms], rows)


def _stability(runs: Runs, arms: List[str], keys: List[str]) -> List[str]:
    lines = ["## Stability across repeats within an arm", "",
             "Mean pairwise overlap (shared over union) between repeats; pairs where both sides are empty are left "
             "out. Summed over papers [papers with at least one pair].", ""]
    rows = []
    for which in SETS:
        cells = []
        for a in arms:
            per = [mean_pairwise([value_set(r, which) for r in runs[a][k].values()]) for k in keys if k in runs.get(a, {})]
            cells.append(_of([s for s in per if s.n]))
        rows.append([which, *(fmt(c) for c in cells)])
    return lines + _table(["measure", *arms], rows)


def _coverage(runs: Runs, arms: List[str], keys: List[str]) -> List[str]:
    lines = ["## Coverage of result and parameter values", "",
             "Within: the share of the arm's union of values (over its repeats) each run captured. Across: the share "
             "of the union over all arms the arm's own union captured. Mean over papers [papers].", ""]
    rows = []
    for which in ("result values", "parameter values"):
        within: Dict[str, List[Stat]] = {a: [] for a in arms}
        across: Dict[str, List[Optional[float]]] = {a: [] for a in arms}
        for k in keys:
            by_arm = {a: [value_set(r, which) for r in runs[a][k].values()] for a in arms if k in runs.get(a, {})}
            w, x = coverage(by_arm)
            for a in by_arm:
                within[a].append(w[a])
                across[a].append(x[a])
        rows.append([f"{which}, within arm", *(fmt(_of([s for s in within[a] if s.n])) for a in arms)])
        rows.append([f"{which}, of all arms", *(fmt(stat(across[a])) for a in arms)])
    return lines + _table(["measure", *arms], rows)


def _agreement(runs: Runs, arms: List[str], keys: List[str]) -> List[str]:
    lines = ["## Agreement across repeats", "", "Papers whose repeats all give the same value, of papers with at "
             "least two repeats in the arm. Per paper values are listed further down.", ""]
    rows = []
    for field in AGREEMENT:
        cells = []
        for a in arms:
            multi = [k for k in keys if len(runs.get(a, {}).get(k, {})) >= 2]
            same = sum(len({str(agreement_value(r, field)) for r in runs[a][k].values()}) == 1 for k in multi)
            cells.append(f"{same} of {len(multi)}")
        rows.append([field, *cells])
    return lines + _table(["field", *arms], rows)


def _embeddings(results: List[ModelResult], arms: List[str]) -> List[str]:
    lines = ["## Embeddings", "", "Profiles (as related works builds them) of each run, embedded offline into the "
             "experiment's own cache. Cosine: mean over papers of the per-paper mean pairwise cosine [papers]. "
             "Top 5: each run's five nearest corpus papers (current vectors of every other extracted paper); overlap "
             "is shared over union of two runs' top 5, shared is how many of the 5 they share.", ""]
    pairs = list(itertools.combinations(arms, 2))
    for r in results:
        if r.skipped:
            lines += [f"### {r.model}", "", f"Skipped: {r.skipped}. The report downloads nothing; `zotwise related "
                      "compare` fetches it.", ""]
            continue
        lines += [f"### {r.model}", "", f"{r.embedded} profiles embedded, {r.cached} from the experiment cache.", ""]
        rows = [["cosine between repeats", *(fmt(_of([s for s in r.within.get(a, {}).values() if s.n]), 3)
                                             for a in arms)],
                ["top 5 overlap between repeats", *(fmt(_of([o for o, _ in r.top_within.get(a, {}).values() if o.n]))
                                                    for a in arms)],
                ["top 5 shared between repeats", *(fmt(_of([s for _, s in r.top_within.get(a, {}).values() if s.n]), 1)
                                                   for a in arms)]]
        lines += _table(["within arm", *arms], rows)
        if pairs:
            rows = [[f"{a} vs {b}",
                     fmt(_of(list(r.across.get((a, b), {}).values())), 3),
                     fmt(_of([o for o, _ in r.top_across.get((a, b), {}).values()])),
                     fmt(_of([s for _, s in r.top_across.get((a, b), {}).values()]), 1)] for a, b in pairs]
            lines += _table(["between arms, same paper", "cosine", "top 5 overlap", "top 5 shared"], rows)
    return lines


def _cost(manifest: List[Dict[str, Any]], arms: List[str]) -> List[str]:
    lines = ["## Time, tokens and cost per ok run", "", "Mean (range) [runs reporting it]; a field the session's "
             "result event lacked is left out, never estimated.", ""]
    rows = []
    ok = [m for m in manifest if m.get("outcome") == "ok"]
    for label, field, digits in (("seconds", "seconds", 0), ("output tokens", "output_tokens", 0),
                                 ("thinking tokens", "thinking_tokens", 0), ("cost USD", "cost_usd", 2)):
        rows.append([label, *(fmt(stat(m.get(field) for m in ok if m["arm"] == a), digits) for a in arms)])
    return lines + _table(["per run", *arms], rows)


def _tool_warnings(manifest: List[Dict[str, Any]]) -> List[str]:
    """Sessions that were offered or used a tool outside the list."""
    warned = [m for m in manifest if m.get("tool_warning")]
    if not warned:
        return []
    return ["## Tool warnings", "", *(f"- {m['item_key']} repeat {m['repeat']} ({m['arm']}): {m['tool_warning']}"
                                      for m in warned), ""]


def _per_paper(runs: Runs, arms: List[str], keys: List[str], results: List[ModelResult]) -> List[str]:
    lines = ["## Per paper", ""]
    for k in keys:
        lines += [f"### {k}", ""]
        have = [a for a in arms if k in runs.get(a, {})]
        lines.append("Runs: " + ", ".join(f"{a} {sorted(runs[a][k])}" for a in have))
        lines.append("")
        rows = [[label, *(", ".join(str(count(runs[a][k][n], field)) for n in sorted(runs[a][k])) for a in have)]
                for label, field in ARRAYS]
        rows += [[f"overlap: {w}", *(fmt(mean_pairwise([value_set(r, w) for r in runs[a][k].values()])) for a in have)]
                 for w in SETS]
        rows += [[f, *(", ".join(str(agreement_value(runs[a][k][n], f)) for n in sorted(runs[a][k])) for a in have)]
                 for f in AGREEMENT]
        for r in (r for r in results if not r.skipped):
            rows.append([f"{r.model} cosine between repeats", *(fmt(r.within.get(a, {}).get(k, stat([])), 3) for a in have)])
            rows.append([f"{r.model} top 5 per repeat", *("; ".join(",".join(r.top[(a, k, n)])
                                                                   for n in sorted(runs[a][k]) if (a, k, n) in r.top)
                                                         for a in have)])
        lines += _table(["", *have], rows)
    return lines


def render_report(name: str, runs: Runs, arms: Dict[str, Arm], outcomes: Dict[str, Dict[str, int]],
                  manifest: List[Dict[str, Any]], results: List[ModelResult]) -> str:
    names = sorted(arms)
    keys = _keys(runs)
    lines = [f"# Experiment {name}", "", f"{len(keys)} papers, {len(names)} arms. Numbers in brackets are how many "
             "runs, pairs or papers a cell rests on.", ""]
    lines += _arm_lines(arms, outcomes, runs)
    lines += _counts(runs, names, keys) + _stability(runs, names, keys) + _coverage(runs, names, keys)
    lines += _agreement(runs, names, keys) + _embeddings(results, names) + _cost(manifest, names)
    lines += _tool_warnings(manifest) + _per_paper(runs, names, keys, results)
    return "\n".join(lines).rstrip() + "\n"


def run_report(cfg: Config, name: str, out: TextIO, loader: Loader = cached_candidate) -> int:
    try:
        check_name(name)
    except PlanError as exc:
        alert(f"{exc}", out)
        return 1
    root = cfg.data_dir / "experiments" / name
    runs, arms, outcomes, manifest = load_runs(root)
    if not manifest:
        alert(f"No experiment {name!r} yet ({root} has no manifest).", out)
        return 1
    try:
        snapshot: Snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
        corpus = corpus_profiles(newest_per_key(cfg.out_dir), snapshot)
    except (RenderError, OSError, ValueError) as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    results = embedding_results(runs, corpus, snapshot, root, cfg.hf_token, loader) if runs else []
    path: Path = root / REPORT
    path.write_text(render_report(name, runs, arms, outcomes, manifest, results), encoding="utf-8")
    say(f"Wrote {path}", out)
    for r in results:
        if r.skipped:
            say(f"Embeddings: skipped {r.model} ({r.skipped})", out)
    if alternatives.wanted(arms):
        # More than one input mode, or an API arm.
        alt, spot = alternatives.render(cfg, name, runs, list(arms), manifest, snapshot, thresholds(cfg))
        for file, text in ((ALTERNATIVES, alt), (SPOT_CHECK, spot)):
            (root / file).write_text(text, encoding="utf-8")
            say(f"Wrote {root / file}", out)
    return 0
