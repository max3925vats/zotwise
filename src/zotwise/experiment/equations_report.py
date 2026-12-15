"""The report of an equations experiment: <experiment>/equations_report.md (its own name, as consolidate and
summaries have theirs, so an extraction experiment's report.md in the same folder is never overwritten).

Per arm, per equation and repeat: the check result, the status and the confidence, and with a
reference file whether the answer matches it: the same status, and for `transcribed` the same expression once
all whitespace is removed. Every differing pair is listed side by side. A string match is a convenience, not the
judgment: the reviewer reads every differing pair.

The reference is a YAML list of checked answers: item_key, position (1-based, as the corpus database), label, page,
expected_status, expected_expression.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ruamel.yaml import YAML

from ..equations.checks import OutputUnreadable, check_entry, parse_output
from ..equations.store import TRANSCRIBED
from .plan import numbered

INPUTS, DUE, MANIFEST, REPORT = "equations-inputs", "due.json", "equations_manifest.jsonl", \
    "equations_report.md"
Reference = Dict[str, Dict[str, Any]]
UNREADABLE = "Repeats unreadable: "


def squash(expr: Optional[str]) -> str:
    """The comparison form: every whitespace character removed."""
    return re.sub(r"\s+", "", expr or "")


def load_reference(path: Path) -> Reference:
    """id (`ITEMKEY#position`) -> its reference row. A row without an item key or a whole-number position names
    no equation, so it is passed over."""
    rows = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8")) or []
    out: Reference = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("item_key"):
            continue
        position = _position(r.get("position"))
        if position is not None:
            out[f"{r['item_key']}#{position}"] = r
    return out


def _position(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def compare(entry: Optional[Dict[str, Any]], ref: Dict[str, Any]) -> Tuple[bool, str]:
    """(matches, why not) of one answer against its reference row."""
    if entry is None:
        return False, "no entry"
    expected = ref.get("expected_status")
    if entry.get("status") != expected:
        return False, f"status {entry.get('status')}, expected {expected}"
    if expected == TRANSCRIBED and squash(entry.get("expression")) != squash(ref.get("expected_expression")):
        return False, "expression differs"
    return True, ""


def _cell(text: Any) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def _repeats(folder: Path) -> Tuple[Dict[int, Dict[str, Dict[str, Any]]], Dict[int, str]]:
    """(repeat -> id -> entry, the first entry for an id, a duplicate showing as a failed check; repeat -> why,
    for a repeat file that does not parse). An unreadable repeat keeps its column, every cell missing, and is
    named with its reason so the empty column is not mistaken for a run that answered nothing."""
    out: Dict[int, Dict[str, Dict[str, Any]]] = {}
    unreadable: Dict[int, str] = {}
    for n, path in numbered(folder, "equations.*.yaml"):
        try:
            entries = parse_output(path.read_text(encoding="utf-8"))
        except OutputUnreadable as exc:
            entries = []
            unreadable[n] = str(exc)
        by_id: Dict[str, Dict[str, Any]] = {}
        for e in entries:
            if isinstance(e, dict) and isinstance(e.get("id"), str):
                by_id.setdefault(e["id"].strip(), e)
        out[n] = by_id
    return out, unreadable


def _result(entry: Optional[Dict[str, Any]]) -> str:
    if entry is None:
        return "missing"
    values, why = check_entry(entry)
    if values is None:
        return f"FAIL: {_cell(why)[:60]}"
    return " ".join(x for x in (values["status"], values.get("confidence")) if x)


def arm_section(folder: Path, due: Dict[str, Any], ref: Optional[Reference]) -> List[str]:
    repeats, unreadable = _repeats(folder)
    ns = sorted(repeats)
    lines = [f"## Arm {folder.name}", ""]
    if unreadable:
        lines += [UNREADABLE + "; ".join(f"{n} ({_cell(why)})" for n, why in sorted(unreadable.items())), ""]
    lines += ["| Equation | Label | Page | " + " | ".join(f"Repeat {n}" for n in ns) + " |",
              "|---|---|---|" + "---|" * len(ns)]
    differing: List[str] = []
    matches = {n: 0 for n in ns}
    compared = 0
    for row in due["equations"]:
        eid = row["id"]
        cells = []
        for n in ns:
            entry = repeats[n].get(eid)
            cell = _result(entry)
            if ref is not None and eid in ref:
                ok, why = compare(entry, ref[eid])
                matches[n] += ok
                cell += ", match" if ok else f", DIFFERS ({why})"
                if not ok:
                    differing += _pair(eid, row["label"], n, entry, ref[eid])
            cells.append(_cell(cell))
        compared += ref is not None and eid in ref
        lines.append(f"| {eid} | {row['label']} | {row['page']} | " + " | ".join(cells) + " |")
    if ref is not None:
        lines += ["", "Matches the reference (whitespace removed): "
                  + ", ".join(f"repeat {n} {matches[n]} of {compared}" for n in ns)]
        absent = sorted(set(ref) - {r["id"] for r in due["equations"]})
        if absent:
            lines.append(f"In the reference but not run: {', '.join(absent)}")
        if differing:
            lines += ["", "### Differing pairs", "", *differing]
    return lines + [""]


def _pair(eid: str, label: str, n: int, entry: Optional[Dict[str, Any]], ref: Dict[str, Any]) -> List[str]:
    got = "no entry" if entry is None else f"{entry.get('status')}" + (
        f", {entry.get('confidence')}" if entry.get("confidence") else "")
    out = [f"#### {eid} ({label}), repeat {n}", "", f"Expected ({ref.get('expected_status')}):", ""]
    out += ["```latex", str(ref.get("expected_expression") or "(no expression)"), "```", "", f"Got ({got}):", ""]
    out += ["```latex", str((entry or {}).get("expression") or "(no expression)"), "```"]
    if entry is not None and entry.get("note"):
        out += ["", f"Note: {_cell(entry['note'])}"]
    return out + [""]


def write_report(root: Path, reference: Optional[Path] = None) -> str:
    due = json.loads((root / INPUTS / DUE).read_text(encoding="utf-8"))
    ref = load_reference(reference) if reference is not None else None
    lines = [f"# Equations experiment {root.name}", "",
             f"Items: {', '.join(due['keys'])}; equations run: {len(due['equations'])}; sessions: {due['batches']}",
             f"Reference: {reference} ({len(ref or {})} equations)" if reference is not None else "Reference: none"]
    if due.get("skipped"):
        lines.append("Left out: " + "; ".join(f"{s['id']} ({s['label']}) {s['why']}" for s in due["skipped"]))
    lines.append("")
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and numbered(p, "equations.*.yaml")):
        lines += arm_section(folder, due, ref)
    text = "\n".join(lines)
    (root / REPORT).write_text(text, encoding="utf-8")
    return text
