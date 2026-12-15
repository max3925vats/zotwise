"""The report of a summaries experiment, per arm.

Per concept and repeat: the check result of each part, the word counts, the explainer kind and
the cited keys; per concept: how far the repeats' cited keys overlap (keys every repeat cited, and the mean
Jaccard similarity of each pair of repeats), read from each repeat's raw output whether or not the part passed,
with the repeats whose summary failed marked; then the parts stored off their length target (a warning).
The reviewer reads the summaries themselves against the packets.
"""

import json
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..ingest.transcript import read_transcript
from ..ingest.tools import transcript_warning
from ..summaries.checks import (EXPLAINER_KEYS, SUMMARY_KEYS, OutputUnreadable, check_explainer, check_summary,
                                cited_keys, length_warning, parse_output, words)
from ..summaries.session import SUMMARIES_TOOLS
from .metrics import jaccard

INPUTS, DUE, MANIFEST, REPORT = "summaries-inputs", "due.json", "summaries_manifest.jsonl", "summaries_report.md"


def _repeat_of(path: Path) -> int:
    return int(path.name.split(".")[1])


def _cell(text: Any) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def _part(entry: Optional[Dict[str, Any]], keys: Tuple[str, ...], run: Any) -> Tuple[str, Optional[Dict[str, Any]]]:
    """(check result, kept values) for one part of one entry."""
    if entry is None:
        return "no entry", None
    if "skipped" in entry:
        return f"skipped: {_cell(entry['skipped'])[:60]}", None
    if not any(k in entry for k in keys):
        return "missing", None
    values, why = run(entry)
    return ("ok" if values is not None else f"FAIL: {_cell(why)[:80]}"), values


def _raw_summary(entry: Optional[Dict[str, Any]]) -> List[str]:
    """The summary's text parts as the session wrote them, checked or not."""
    if not entry or "skipped" in entry:
        return []
    roles = entry.get("roles")
    parts = [entry.get("in_library"), *(roles if isinstance(roles, list) else []), entry.get("development"),
             entry.get("agreements")]
    return [p for p in parts if isinstance(p, str)]


def cited_agreement(cited: List[Set[str]]) -> str:
    """Mean Jaccard of the cited keys over pairs of repeats, to two places; "" with no pair to judge.

    A pair where neither repeat cited anything has no overlap to measure (shared over union is 0 over 0): it is
    left out of the mean rather than counted as full agreement.
    """
    pairs = [j for a, b in combinations(cited, 2) if (j := jaccard(frozenset(a), frozenset(b))) is not None]
    return f"{sum(pairs) / len(pairs):.2f}" if pairs else ""


def arm_section(folder: Path, due: Dict[str, Any]) -> List[str]:
    corpus = set(due["corpus_keys"])
    repeats: Dict[int, Dict[str, Dict[str, Any]]] = {}
    unreadable: Dict[int, str] = {}
    for path in sorted(folder.glob("summaries.*.yaml"), key=_repeat_of):
        try:
            entries = parse_output(path.read_text(encoding="utf-8"))
        except OutputUnreadable as exc:
            unreadable[_repeat_of(path)] = str(exc)
            continue
        found: Dict[str, Dict[str, Any]] = {}
        for e in entries:
            if isinstance(e, dict) and isinstance(e.get("concept_key"), str):
                found.setdefault(e["concept_key"], e)
        repeats[_repeat_of(path)] = found
    lines = [f"## Arm {folder.name}", "", f"Repeats: {len(repeats)}" +
             (f"; unreadable: {', '.join(f'{n} ({why})' for n, why in unreadable.items())}" if unreadable else ""), "",
             "| Concept | Papers | Tier | Repeat | Summary | Words | Explainer | Kind | Words | Cited |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    overlap = ["", "### Cited keys across repeats", "",
               "| Concept | Cited by every repeat | Cited by any | Mean Jaccard | Summary failed in repeat |",
               "| --- | --- | --- | --- | --- |"]
    off_length: List[str] = []
    for c in due["concepts"]:
        papers = set(c["papers"])
        cited: List[Set[str]] = []
        failed: List[str] = []
        for n, found in sorted(repeats.items()):
            entry = found.get(c["key"])
            s_check, s_vals = _part(entry, SUMMARY_KEYS, lambda e: check_summary(e, papers))
            x_check, x_vals = _part(entry, EXPLAINER_KEYS, lambda e: check_explainer(e, c["tier"], corpus))
            raw = _raw_summary(entry)
            s_words = words(" ".join(raw)) if raw else ""
            # Agreement is about what each repeat cited, so a failed part still counts: before, a failed
            # repeat counted as citing nothing and read as total disagreement (Jaccard 0.00).
            keys = list(dict.fromkeys(k for part in raw for k in cited_keys(part)))
            cited.append(set(keys))
            if s_check != "ok":
                failed.append(str(n))
            for part, vals in (("summary", s_vals), ("explainer", x_vals)):
                warning = length_warning(part, vals) if vals else None
                if warning:
                    off_length.append(f"- {c['canonical']}, repeat {n}: {warning}")
            kind = (entry or {}).get("explainer_kind", "")
            x_words = len(str((entry or {}).get("explainer") or "").split()) if entry else ""
            lines.append(f"| {_cell(c['canonical'])} | {len(papers)} | {c['tier']} | {n} | {s_check} | {s_words} | "
                         f"{x_check} | {_cell(kind)} | {x_words} | {', '.join(keys)} |")
        every = set.intersection(*cited) if cited else set()
        anyone = set.union(*cited) if cited else set()
        mean = cited_agreement(cited)
        overlap.append(f"| {_cell(c['canonical'])} | {len(every)} | {len(anyone)} | {mean} | "
                       f"{', '.join(failed)} |")
    warnings = []
    for log in sorted(folder.glob("summaries.*.*.log")):
        w = transcript_warning(read_transcript(log.read_text(encoding="utf-8", errors="replace")), SUMMARIES_TOOLS)
        if w:
            warnings.append(f"- {log.name}: {w}")
    tail = ["", "### Stored off the length target", "", *off_length] if off_length else []
    tail += ["", "### Tool warnings", "", *warnings] if warnings else []
    return lines + overlap + tail + [""]


def write_report(root: Path) -> str:
    due = json.loads((root / INPUTS / DUE).read_text(encoding="utf-8"))
    lines = [f"# Summaries experiment {root.name}", "",
             f"{len(due['concepts'])} concepts in {due['batches']} batch(es); inputs in {root / INPUTS}.", ""]
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and any(p.glob("summaries.*.yaml"))):
        lines += arm_section(folder, due)
    text = "\n".join(lines).rstrip() + "\n"
    (root / REPORT).write_text(text, encoding="utf-8")
    return text
