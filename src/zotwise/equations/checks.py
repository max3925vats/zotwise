"""Checks on equations.yaml before anything is stored.

A file that does not parse fails the session. Otherwise each entry is checked on its own; a failed entry is
dropped with its reason and its equation stays due, as does an id the file does not answer. The LaTeX checks
are plain string checks (no TeX engine): balanced braces, `\\left` with `\\right`, `\\begin` with a matching
`\\end`, no `$`, no em dash. A note has no em dash either, whatever the status, since notes reach the vault.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ruamel.yaml import YAML

from .store import CONFIDENCES, LOW, MEDIUM, STATUSES, TRANSCRIBED

EM_DASH = "\u2014"
OUTPUT = "equations.yaml"
# \left and \right as commands, not \leftarrow or \rightarrow.
_LEFT_RIGHT = re.compile(r"\\(left|right)(?![A-Za-z])")
_ENV = re.compile(r"\\(begin|end)\s*\{([^{}]*)\}")


class OutputUnreadable(Exception):
    """equations.yaml does not parse, or its top level is not a list: the session fails, nothing stored."""


@dataclass
class Checked:
    kept: Dict[str, Dict[str, Any]] = field(default_factory=dict)     # id -> the values stored
    dropped: List[Tuple[str, str]] = field(default_factory=list)      # (id or entry, why)
    missing: List[str] = field(default_factory=list)                  # ids the file does not answer


def parse_output(text: str) -> List[Any]:
    try:
        rows = YAML(typ="safe", pure=True).load(text)
    except Exception as exc:  # ruamel raises several unrelated error types
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        raise OutputUnreadable(f"{OUTPUT} does not parse: {first}") from None
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise OutputUnreadable(f"{OUTPUT}: top level must be a list")
    return rows


def _braces(expr: str) -> bool:
    depth, i = 0, 0
    while i < len(expr):
        ch = expr[i]
        if ch == "\\":
            i += 2          # an escaped character (\{, \}, \\) is not a group brace
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0


def _left_right(expr: str) -> bool:
    depth = 0
    for m in _LEFT_RIGHT.finditer(expr):
        depth += 1 if m.group(1) == "left" else -1
        if depth < 0:
            return False
    return depth == 0


def _environments(expr: str) -> bool:
    stack: List[str] = []
    for m in _ENV.finditer(expr):
        name = m.group(2).strip()
        if m.group(1) == "begin":
            stack.append(name)
        elif not stack or stack.pop() != name:
            return False
    return not stack


def latex_problem(expr: str) -> Optional[str]:
    """The first LaTeX check the expression fails, or None."""
    if not _braces(expr):
        return "unbalanced {}"
    if not _left_right(expr):
        return "\\left and \\right do not match"
    if not _environments(expr):
        return "\\begin and \\end do not match"
    if "$" in expr:
        return "contains $"
    return None


def _text(value: Any) -> Optional[str]:
    s = str(value).strip() if value is not None else ""
    return s or None


def _symbols(value: Any) -> List[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [str(x).strip() for x in items if x is not None and str(x).strip()]


def check_entry(entry: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(values to store, None) or (None, why dropped)."""
    status = entry.get("status")
    if status not in STATUSES:
        return None, f"status {status!r} is not one of {', '.join(STATUSES)}"
    note = _text(entry.get("note"))
    expr = _text(entry.get("expression"))
    if note is not None and EM_DASH in note:
        return None, "note contains an em dash"
    if status != TRANSCRIBED:
        if expr is not None:
            return None, f"status {status} with an expression"
        if note is None:
            return None, f"status {status} without a note"
        return {"status": status, "note": note}, None
    if expr is None:
        return None, "transcribed without an expression"
    if EM_DASH in expr:
        return None, "expression contains an em dash"
    problem = latex_problem(expr)
    if problem:
        return None, problem
    confidence = entry.get("confidence")
    if confidence not in CONFIDENCES:
        return None, f"confidence {confidence!r} is not one of {', '.join(CONFIDENCES)}"
    if confidence in (MEDIUM, LOW) and note is None:
        return None, f"confidence {confidence} without a note"
    return {"status": status, "expression": expr, "confidence": confidence,
            "unlisted_symbols": _symbols(entry.get("unlisted_symbols")), "note": note}, None


def check(entries: Sequence[Any], ids: Sequence[str]) -> Checked:
    """Each entry against the session's ids: one entry per id, every id answered."""
    out = Checked()
    wanted = set(ids)
    counts: Dict[str, int] = {}
    for e in entries:
        if isinstance(e, dict) and isinstance(e.get("id"), str):
            counts[e["id"].strip()] = counts.get(e["id"].strip(), 0) + 1
    for n, e in enumerate(entries, 1):
        if not isinstance(e, dict) or not isinstance(e.get("id"), str):
            out.dropped.append((f"entry {n}", "not a mapping with an id"))
            continue
        eid = e["id"].strip()
        if eid not in wanted:
            out.dropped.append((eid, "not an id of this session"))
        elif counts[eid] > 1:
            out.dropped.append((eid, f"{counts[eid]} entries for one id"))
        else:
            values, why = check_entry(e)
            if values is None:
                out.dropped.append((eid, why or "failed a check"))
            else:
                out.kept[eid] = values
    answered = set(counts)
    out.missing = [i for i in ids if i not in answered]
    return out
